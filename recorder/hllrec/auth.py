"""Accounts and sessions for the website.

Accounts live in data/users.json (never committed). Passwords are stored as
PBKDF2-SHA256 hashes with a random salt; the password itself is never saved.
Sessions are random tokens kept in data/sessions.json, so a restart of the
website does not log everybody out. Only the hash of each token is stored.

Roles: "admin" (everything, including the admin panel) and "member" (the site).
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

ITERATIONS = 600_000
SESSION_DAYS = 14
ROLES = ("admin", "member")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
MIN_PASSWORD = 10


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)   # only the owner can read it (no effect on Windows)
    except OSError:
        pass


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iters))
        return algo == "pbkdf2_sha256" and hmac.compare_digest(dk.hex(), digest)
    except (ValueError, TypeError):
        return False


def password_problem(password: str) -> str | None:
    """None if the password is acceptable, else the reason in plain words."""
    if len(password) < MIN_PASSWORD:
        return f"The password must have at least {MIN_PASSWORD} characters."
    if password.lower() == password or password.upper() == password or not re.search(r"\d", password):
        return "The password needs upper case and lower case letters and at least one digit."
    return None


class AuthError(Exception):
    pass


class Auth:
    def __init__(self, data_root: Path):
        self.users_file = data_root / "users.json"
        self.sessions_file = data_root / "sessions.json"
        self.lock = threading.Lock()
        self.users = self._load(self.users_file, {})
        self.sessions = self._load(self.sessions_file, {})   # sha256(token) -> {user, expires}
        self.failures = {}   # ip -> [timestamps of failed logins]
        self._dummy = hash_password(secrets.token_hex(8))   # same cost when the user does not exist

    @staticmethod
    def _load(path: Path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _save_users(self):
        _write_json(self.users_file, self.users)

    def _save_sessions(self):
        now = time.time()
        self.sessions = {k: v for k, v in self.sessions.items() if v["expires"] > now}
        _write_json(self.sessions_file, self.sessions)

    # ---- accounts -----------------------------------------------------------------
    def has_users(self) -> bool:
        return bool(self.users)

    def public(self, name: str) -> dict:
        u = self.users[name]
        return {"username": name, "role": u["role"], "disabled": u.get("disabled", False),
                "created": u.get("created"), "last_login": u.get("last_login"), "created_by": u.get("created_by")}

    def list_users(self) -> list:
        return [self.public(n) for n in sorted(self.users, key=str.lower)]

    def create(self, username: str, password: str, role: str, by: str | None = None) -> None:
        with self.lock:
            if not USERNAME_RE.match(username or ""):
                raise AuthError("The login must be 3 to 32 characters: letters, digits, dot, dash or underscore.")
            if username.lower() in (n.lower() for n in self.users):
                raise AuthError("This login already exists.")
            if role not in ROLES:
                raise AuthError("Unknown role.")
            problem = password_problem(password)
            if problem:
                raise AuthError(problem)
            self.users[username] = {"pw": hash_password(password), "role": role, "created": int(time.time()),
                                    "created_by": by, "disabled": False}
            self._save_users()

    def _keep_one_admin(self, username: str, new_role: str | None = None, disable: bool = False, delete: bool = False):
        admins = [n for n, u in self.users.items() if u["role"] == "admin" and not u.get("disabled")]
        if admins == [username] and (delete or disable or (new_role and new_role != "admin")):
            raise AuthError("There must always be at least one active admin.")

    def update(self, username: str, role: str | None = None, disabled: bool | None = None, password: str | None = None) -> None:
        with self.lock:
            if username not in self.users:
                raise AuthError("Unknown account.")
            u = self.users[username]
            if role is not None:
                if role not in ROLES:
                    raise AuthError("Unknown role.")
                self._keep_one_admin(username, new_role=role)
                u["role"] = role
            if disabled is not None:
                if disabled:
                    self._keep_one_admin(username, disable=True)
                u["disabled"] = bool(disabled)
                if disabled:
                    self._drop_sessions(username)
            if password is not None:
                problem = password_problem(password)
                if problem:
                    raise AuthError(problem)
                u["pw"] = hash_password(password)
                self._drop_sessions(username)
            self._save_users()

    def delete(self, username: str) -> None:
        with self.lock:
            if username not in self.users:
                raise AuthError("Unknown account.")
            self._keep_one_admin(username, delete=True)
            del self.users[username]
            self._drop_sessions(username)
            self._save_users()

    def _drop_sessions(self, username: str) -> None:
        self.sessions = {k: v for k, v in self.sessions.items() if v["user"] != username}
        self._save_sessions()

    # ---- logging in -------------------------------------------------------------
    def too_many_failures(self, ip: str) -> bool:
        now = time.time()
        recent = [t for t in self.failures.get(ip, []) if now - t < 900]
        self.failures[ip] = recent
        return len(recent) >= 8   # 8 wrong passwords in 15 minutes: wait

    def login(self, username: str, password: str, ip: str) -> str:
        """Returns a session token, or raises AuthError."""
        if self.too_many_failures(ip):
            raise AuthError("Too many failed attempts. Wait 15 minutes and try again.")
        u = self.users.get(username or "")
        ok = check_password(password or "", u["pw"] if u else self._dummy)
        if not u or not ok or u.get("disabled"):
            self.failures.setdefault(ip, []).append(time.time())
            raise AuthError("Wrong login or password." if not (u and ok) else "This account is disabled.")
        self.failures.pop(ip, None)
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions[hashlib.sha256(token.encode()).hexdigest()] = {"user": username, "expires": time.time() + SESSION_DAYS * 86400}
            u["last_login"] = int(time.time())
            self._save_sessions()
            self._save_users()
        return token

    def user_for(self, token: str | None) -> dict | None:
        if not token:
            return None
        s = self.sessions.get(hashlib.sha256(token.encode()).hexdigest())
        if not s or s["expires"] < time.time():
            return None
        u = self.users.get(s["user"])
        if not u or u.get("disabled"):
            return None
        return {"username": s["user"], "role": u["role"]}

    def logout(self, token: str | None) -> None:
        if token:
            with self.lock:
                self.sessions.pop(hashlib.sha256(token.encode()).hexdigest(), None)
                self._save_sessions()
