"""Small website to browse and watch the recorded matches.

Usage, from the project folder:
  python recorder/serve.py            then open http://localhost:8080

Pages:
  /                         home: the servers, then each server's matches
  /replay/<server>/<match>  the replay (add ?download=1 to save it as one .html file)
  /s/<link>                 a shared replay: read-only, no login, one match only (made with the 🔗 button)
  /maps                     Maps: pick a game, then /maps/hllv (Vietnam tactical map) or /maps/ww2 (WW2 tactical map)
  /hof                      Servers Hall of fame: stats over every recorded match
  /api/mymaps               the maps each user saved from Maps (data/usermaps/<login>.json)

It only reads the files in data/; it never talks to CRCON or the game servers.
Every page needs a login. Accounts are made in the admin panel (/admin); the first
admin is created in the terminal:  python recorder/manage_users.py create-admin <login>
By default the website only answers this computer (127.0.0.1).

Settings (.env, all optional):
  WEB_HOST=127.0.0.1   WEB_PORT=8080
  SERVER_NAME_VN1=7Cav Vietnam #1     (display name of each server)
  WEB_SECURE_COOKIES=1                (set it once the site is served over https)
  WEB_TRUST_PROXY=1                   (behind Cloudflare: read the visitor's address from CF-Connecting-IP)
  PUBLIC_MAPS_PORT=8081               (optional second address: the maps page alone, for everyone,
                                       no login, no saving, PNG export only; e.g. maps.pointstats.com)
"""

import json
import logging
import os
import re
import secrets
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tools"))

from hllrec.config import _read_env_file  # noqa: E402
from hllrec.auth import Auth, AuthError, ROLES, check_password  # noqa: E402
import build_replay  # noqa: E402
import build_tacmap  # noqa: E402
import hof  # noqa: E402
import killzones  # noqa: E402

log = logging.getLogger("web")
ENV = _read_env_file()
DATA = Path(ENV.get("DATA_DIR", str(ROOT / "data" / "matches")))
DATA = DATA if DATA.is_absolute() else ROOT / DATA
CACHE = ROOT / "data" / "replays"
INDEX = ROOT / "web" / "index.html"
HOF_PAGE = ROOT / "web" / "hof.html"
WEB = ROOT / "web"
AUTH = Auth(ROOT / "data")
COOKIE = "hll_session"
SECURE = ENV.get("WEB_SECURE_COOKIES") == "1"
TRUST_PROXY = ENV.get("WEB_TRUST_PROXY") == "1"
PUBLIC = {("favicon.ico",), ("login",), ("auth.js",)}
USERMAPS = ROOT / "data" / "usermaps"
MAX_SAVED_MAPS = 200
SHARES = ROOT / "data" / "shares.json"
SHARE_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_lock = threading.Lock()
NOT_YET = ("<!doctype html><meta charset='utf-8'><title>Not finished yet</title>"
           "<body style='background:#0f1210;color:#e6e8e3;font:15px system-ui;display:grid;place-items:center;height:90vh;margin:0'>"
           "<div style='text-align:center'><h2>This match is still being recorded</h2><p style='color:#9aa39b'>Its replay will be available as soon as the match ends.</p>"
           "<p><a href='/' style='color:#d9b44a'>← 7Cav Match Replays</a></p></div>").encode()
FAVICON = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6" fill="#d9b44a"/></svg>'


def server_list(admin: bool = True) -> list:
    """Servers named in .env (SERVERS=...) plus any folder already in data/matches.
    Members (non-admins) only see finished matches: the match being recorded is shown as
    "recording now" (map name only), its replay opens once it has ended."""
    keys = [k.strip() for k in ENV.get("SERVERS", "").split(",") if k.strip()]
    if DATA.exists():
        keys += sorted(d.name for d in DATA.iterdir() if d.is_dir() and d.name not in keys)
    out = []
    for key in keys:
        matches = list_matches(key)
        live = next((m for m in matches if m["status"] == "recording"), None)
        if not admin:
            matches = [m for m in matches if m["status"] != "recording"]
            live = {"map_name": live["map_name"], "locked": True} if live else None
        out.append({
            "key": key,
            "name": ENV.get(f"SERVER_NAME_{key}", key),
            "game": ENV.get(f"GAME_{key}", "hllv"),
            "matches": len(matches),
            "recording": live,
            "last": matches[0] if matches else None,
        })
    return out


def storage_report() -> dict:
    """Disk space used by the recordings (per match and per server), the caches, and what is left."""
    import shutil
    def size(path: Path) -> int:
        if path.is_file():
            return path.stat().st_size
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.exists() else 0
    matches, servers = [], {}
    if DATA.exists():
        for meta_path in DATA.glob("*/*/meta.json"):
            d = meta_path.parent
            try:
                m = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                m = {}
            files = {f.name: f.stat().st_size for f in d.iterdir() if f.is_file()}
            part = lambda key: sum(v for k, v in files.items() if k.startswith(key))
            row = {"server": d.parent.name, "id": d.name, "map": m.get("map_name"), "mode": m.get("game_mode"),
                   "start": m.get("start_utc"), "duration": m.get("duration_s") or 0, "players": m.get("players") or 0,
                   "status": m.get("status"), "bytes": sum(files.values()), "positions": part("frames"),
                   "events": part("events"), "scoreboard": part("stats") + part("teams"), "other": part("meta") + part("players")}
            matches.append(row)
            sv = servers.setdefault(row["server"], {"server": row["server"], "name": ENV.get(f"SERVER_NAME_{row['server']}", row["server"]),
                                                    "matches": 0, "bytes": 0, "hours": 0.0, "first": row["start"], "last": row["start"]})
            sv["matches"] += 1
            sv["bytes"] += row["bytes"]
            sv["hours"] += row["duration"] / 3600
            sv["first"] = min(filter(None, [sv["first"], row["start"]]), default=None)
            sv["last"] = max(filter(None, [sv["last"], row["start"]]), default=None)
    data_root = DATA.parent
    disk = shutil.disk_usage(data_root if data_root.exists() else ROOT)
    return {
        "matches": sorted(matches, key=lambda r: (r["start"] or ""), reverse=True),
        "servers": sorted(servers.values(), key=lambda v: v["server"]),
        "recordings": sum(r["bytes"] for r in matches),
        "caches": {"Replay pages (rebuilt when needed)": size(CACHE), "Hall of fame summaries": size(data_root / "summaries"),
                   "Maps pages": size(data_root / "tacmap.html") + size(data_root / "tacmap_ww2.html")},
        "saved_maps": size(USERMAPS),
        "disk": {"total": disk.total, "free": disk.free},
        "keep": 0,  # every match is kept
    }


def match_dir(server: str, match: str) -> Path | None:
    """The folder of one match, only if it really is one inside data/matches."""
    d = (DATA / server / match).resolve()
    if d.parent.parent != DATA.resolve() or not (d / "meta.json").exists():
        return None
    return d


def list_matches(server: str) -> list:
    base = DATA / server
    if not base.is_dir() or base.resolve().parent != DATA.resolve():
        return []
    out = []
    for meta_path in base.glob("*/meta.json"):
        try:
            m = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({
            "id": meta_path.parent.name,
            "map_id": m.get("map_id"),
            "map_name": m.get("map_name"),
            "game_mode": m.get("game_mode"),
            "start_utc": m.get("start_utc"),
            "end_utc": m.get("end_utc"),
            "duration_s": m.get("duration_s") or 0,
            "score": m.get("score"),
            "status": m.get("status"),
            "players": m.get("players") or 0,
            "size": (m.get("bytes_frames") or 0) + (m.get("bytes_events") or 0),
        })
    out.sort(key=lambda m: m["id"], reverse=True)
    return out


def replay_html(folder: Path) -> bytes:
    """Built once per match and kept in data/replays; a match still being
    recorded is rebuilt every time so it shows the latest positions."""
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    cached = CACHE / f"{folder.parent.name}_{folder.name}.html"
    # rebuild when the match, the page, the builder code or the map files changed
    tools = ROOT / "recorder" / "tools"
    deps = [build_replay.TEMPLATE, tools / "build_replay.py", tools / "mapdata.py"]
    deps += [p for p in (ROOT / "maps").rglob("*") if p.is_file() and "screens" not in p.parts]
    newest = max([p.stat().st_mtime for p in folder.iterdir()] + [p.stat().st_mtime for p in deps if p.exists()])
    if meta.get("status") != "recording" and cached.exists() and cached.stat().st_mtime >= newest:
        return cached.read_bytes()
    with _lock:
        reload_builders()
        html = build_replay.render(folder).encode("utf-8")
        if meta.get("status") != "recording":
            CACHE.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(html)
    return html


_loaded = {}


def reload_builders() -> None:
    """Pick up changes to the builder code without restarting the website."""
    global build_replay, build_tacmap, hof, killzones
    import importlib
    import mapdata
    for mod in (mapdata, build_replay, build_tacmap, hof, killzones):
        f = Path(mod.__file__)
        if _loaded.get(f.name, f.stat().st_mtime) != f.stat().st_mtime:
            importlib.reload(mapdata)
            build_replay = importlib.reload(build_replay)
            build_tacmap = importlib.reload(build_tacmap)
            hof = importlib.reload(hof)
            killzones = importlib.reload(killzones)
            break
    for mod in (mapdata, build_replay, build_tacmap, hof, killzones):
        f = Path(mod.__file__)
        _loaded[f.name] = f.stat().st_mtime


def tacmap_html(game: str = "hllv") -> bytes:
    """The maps page of one game, rebuilt when the page template or the map data changed."""
    out = build_tacmap.OUTS[game]
    d = ROOT / "maps" if game == "hllv" else ROOT / "maps" / game
    sources = [build_tacmap.TEMPLATE, d / "maps.json", d / "strongpoints.json"]
    sources += list((d / "ingame").glob("*")) + list((ROOT / "maps" / "icons").glob("*"))
    sources += [ROOT / "recorder" / "tools" / "build_tacmap.py", ROOT / "recorder" / "tools" / "mapdata.py"]
    newest = max(p.stat().st_mtime for p in sources if p.exists())
    if not out.exists() or out.stat().st_mtime < newest:
        with _lock:
            reload_builders()
            build_tacmap.main(game)
    return out.read_bytes()


_public_cache = {}


def page_bytes(name: str, public: bool) -> bytes:
    """A small page of web/, in its private or public version."""
    html = (WEB / name).read_bytes()
    return html.replace(b"/*__PUBLIC__*/false", b"true", 1) if public else html


def public_tacmap_html(game: str = "hllv") -> bytes:
    """The same maps page for the public address: no login, no saving, no links to the private pages."""
    html = tacmap_html(game)
    key = (len(html), build_tacmap.OUTS[game].stat().st_mtime)
    c = _public_cache.setdefault(game, {})
    if c.get("key") != key:
        c["html"] = html.replace(b"/*__PUBLIC__*/false", b"true", 1)
        c["key"] = key
    return c["html"]


# ---- shared replay links (/s/<link>) -------------------------------------------
# One link per match, made by any logged-in user, removed by its maker or an admin.
# The link opens that one replay, read-only, without a login: no list, no other match, no download button.
_shares_lock = threading.Lock()


def load_shares() -> dict:
    try:
        return json.loads(SHARES.read_text(encoding="utf-8")).get("links", {})
    except (OSError, ValueError):
        return {}


def store_shares(links: dict) -> None:
    SHARES.parent.mkdir(parents=True, exist_ok=True)
    tmp = SHARES.with_suffix(".tmp")
    tmp.write_text(json.dumps({"links": links}, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, SHARES)


def shares_by_match() -> dict:
    """(server, match) -> link, for the match lists."""
    with _shares_lock:
        return {(v["server"], v["match"]): k for k, v in load_shares().items()}


def merged_into(server: str, match: str) -> Path | None:
    """A match folder joined into another one (restart during the match): where it is now."""
    base = DATA / server
    if not base.is_dir() or base.resolve().parent != DATA.resolve():
        return None
    for meta_path in base.glob("*/meta.json"):
        try:
            if match in (json.loads(meta_path.read_text(encoding="utf-8")).get("merged_from") or []):
                return meta_path.parent
        except (OSError, ValueError):
            continue
    return None


def is_recording(folder: Path) -> bool:
    return json.loads((folder / "meta.json").read_text(encoding="utf-8")).get("status") == "recording"


# ---- maps saved by the users (Maps) ------------------------------------------
_maps_lock = threading.Lock()
MAP_ID_RE = re.compile(r"^[a-z0-9_-]{1,24}$")


def usermaps_file(username: str) -> Path:
    # logins are 3-32 letters, digits, dot, dash or underscore (checked when the account is made)
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,32}", username) or username.startswith("."):
        raise ValueError("bad login")
    return USERMAPS / f"{username.lower()}.json"


def load_usermaps(username: str) -> list:
    f = usermaps_file(username)
    try:
        return json.loads(f.read_text(encoding="utf-8")).get("maps", [])
    except (OSError, ValueError):
        return []


def store_usermaps(username: str, maps: list) -> None:
    f = usermaps_file(username)
    USERMAPS.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"maps": maps}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, f)


def clean_saved_map(data: dict) -> dict:
    """Keep only the expected fields, with sane sizes."""
    name = str(data.get("name") or "").strip()[:80]
    if not name:
        raise AuthError("Give the map a name.")
    map_id = str(data.get("map") or "")
    if not MAP_ID_RE.match(map_id):
        raise AuthError("Unknown map.")
    active = data.get("active") or []
    owner = data.get("owner") or []
    shapes = data.get("shapes") or []
    if not (isinstance(active, list) and isinstance(owner, list) and isinstance(shapes, list)):
        raise AuthError("Bad map data.")
    if len(active) > 12 or len(owner) > 12 or len(shapes) > 5000:
        raise AuthError("Too many drawings to save.")
    # each sector: a list of active strongpoints (older saves: one number, -1 = none)
    active = [sorted({int(j) for j in a if 0 <= int(j) < 10}) if isinstance(a, list) else ([] if int(a) < 0 else [int(a)]) for a in active]
    owner = [o if o in ("U", "A", "N") else "N" for o in owner]
    return {"name": name, "map": map_id, "active": active, "owner": owner, "shapes": shapes}


def saved_summary(m: dict) -> dict:
    return {k: m.get(k) for k in ("id", "name", "map", "created", "updated")} | {"items": len(m.get("shapes") or [])}


class PublicHandler(BaseHTTPRequestHandler):
    """Second address: only the maps page, for everyone."""
    server_version = "hll-maps"

    def log_message(self, fmt, *args):
        ip = self.headers.get("CF-Connecting-IP") if TRUST_PROXY and self.headers.get("CF-Connecting-IP") else self.client_address[0]
        log.info("[public] %s %s", ip, fmt % args)

    def send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self.send(200, page_bytes("maps_home.html", True), "text/html; charset=utf-8")
            if path == "/hllv":
                return self.send(200, public_tacmap_html(), "text/html; charset=utf-8")
            if path == "/ww2":
                return self.send(200, public_tacmap_html("ww2"), "text/html; charset=utf-8")
            if path == "/maps":
                self.send_response(301)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/favicon.ico":
                return self.send(200, FAVICON, "image/svg+xml")
            return self.send(404, b"Not found", "text/plain; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("Error on public %s", self.path)
            self.send(500, b"Server error", "text/plain; charset=utf-8")

    def do_POST(self):
        self.send(405, b"Not allowed", "text/plain; charset=utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "hll-match-recorder"

    def log_message(self, fmt, *args):
        log.info("%s %s", self.ip(), fmt % args)

    def ip(self) -> str:
        if TRUST_PROXY and self.headers.get("CF-Connecting-IP"):
            return self.headers["CF-Connecting-IP"]
        return self.client_address[0]

    def send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, data, code=200, extra=None):
        self.send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", extra)

    def not_found(self):
        self.send(404, b"Not found", "text/plain; charset=utf-8")

    def page(self, name: str):
        return self.send(200, (WEB / name).read_bytes(), "text/html; charset=utf-8")

    # ---- sessions ---------------------------------------------------------------
    def token(self) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return None

    def user(self):
        return AUTH.user_for(self.token())

    def cookie(self, token: str, max_age: int) -> str:
        return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}" + ("; Secure" if SECURE else "")

    def same_origin(self) -> bool:
        """POST requests must come from this site's own pages (no cross-site forms)."""
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        host = self.headers.get("Host") or ""
        return bool(host) and urlparse(origin).netloc == host

    def body(self, limit: int = 20000) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("too big")
        return self.rfile.read(n)

    def need_login(self, parts):
        if parts and parts[0] == "api":
            return self.json({"error": "Log in first."}, 401)
        nxt = quote(self.path, safe="/?=&")
        return self.send(302, b"", "text/plain", {"Location": "/login?next=" + nxt})

    # ---- GET ---------------------------------------------------------------------
    def do_GET(self):
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        try:
            if len(parts) == 2 and parts[0] == "s":   # shared replay link: no login
                return self.shared_replay(parts[1])
            if tuple(parts) not in PUBLIC:
                me = self.user()
                if not me:
                    return self.need_login(parts)
            else:
                me = self.user()
            if parts == ["favicon.ico"]:
                return self.send(200, FAVICON, "image/svg+xml")
            if parts == ["auth.js"]:
                return self.send(200, (WEB / "auth.js").read_bytes(), "text/javascript; charset=utf-8")
            if parts == ["login"]:
                if me:
                    return self.send(302, b"", "text/plain", {"Location": "/"})
                html = (WEB / "login.html").read_text(encoding="utf-8")
                html = html.replace("/*__NOUSERS__*/false", "false" if AUTH.has_users() else "true")
                return self.send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            if parts == ["api", "me"]:
                return self.json(me)
            if parts == ["account"]:
                return self.page("account.html")
            if parts == ["admin"]:
                if me["role"] != "admin":
                    return self.send(403, b"Admins only", "text/plain; charset=utf-8")
                return self.page("admin.html")
            if parts == ["api", "admin", "storage"]:
                if me["role"] != "admin":
                    return self.json({"error": "Admins only."}, 403)
                return self.json(storage_report())
            if parts == ["api", "admin", "users"]:
                if me["role"] != "admin":
                    return self.json({"error": "Admins only."}, 403)
                return self.json({"users": AUTH.list_users(), "roles": ROLES})
            if not parts:
                return self.send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            admin = me["role"] == "admin"
            if parts == ["api", "servers"]:
                return self.json(server_list(admin))
            if len(parts) == 3 and parts[:2] == ["api", "matches"]:
                ms = list_matches(parts[2])
                links = shares_by_match()
                for m in ms:
                    m["share"] = links.get((parts[2], m["id"]))
                return self.json(ms if admin else [m for m in ms if m["status"] != "recording"])
            if len(parts) == 3 and parts[0] == "replay":
                folder = match_dir(parts[1], parts[2])
                if not folder:
                    return self.not_found()
                extra = {}
                recording = is_recording(folder)
                # a match still being recorded: admins only (live view), never as a download
                if recording and (not admin or "download" in parse_qs(url.query)):
                    return self.send(403, NOT_YET, "text/html; charset=utf-8")
                if "download" in parse_qs(url.query):
                    name = f"{parts[1]}_{parts[2]}.html"
                    extra["Content-Disposition"] = f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}"
                return self.send(200, replay_html(folder), "text/html; charset=utf-8", extra)
            if parts == ["hof"]:
                return self.send(200, HOF_PAGE.read_bytes(), "text/html; charset=utf-8")
            if parts == ["api", "hof"]:
                srv = (parse_qs(url.query).get("server") or [None])[0]
                game = (parse_qs(url.query).get("game") or [None])[0]
                # training servers (their name says "training") are left out of the Hall of fame
                training = lambda k: "training" in ENV.get(f"SERVER_NAME_{k}", k).lower()
                dirs = [d.name for d in DATA.iterdir() if d.is_dir() and not training(d.name)] if DATA.exists() else []
                if srv and srv not in dirs:
                    return self.not_found()
                # Vietnam and WW2 are never added up together: "all servers" means all the servers of one game
                kind = lambda k: "ww2" if ENV.get(f"GAME_{k}", "hllv").lower() in ("hll", "ww2", "hllww2") else "hllv"
                if not srv and game not in ("hllv", "ww2"):
                    game = "hllv"
                only = None if srv else [k for k in dirs if kind(k) == game]
                names = {k[len("SERVER_NAME_"):]: v for k, v in ENV.items() if k.startswith("SERVER_NAME_")}
                with _lock:
                    reload_builders()
                    data = hof.hall_of_fame(DATA, names, srv, only)
                data["servers"] = sorted(dirs)
                data["server_games"] = {k: kind(k) for k in dirs}
                data["game"] = kind(srv) if srv else game
                return self.json(data)
            if parts == ["api", "mymaps"]:
                with _maps_lock:
                    maps = load_usermaps(me["username"])
                return self.json({"maps": [saved_summary(m) for m in sorted(maps, key=lambda m: m.get("updated") or "", reverse=True)]})
            if len(parts) == 3 and parts[:2] == ["api", "mymaps"]:
                with _maps_lock:
                    m = next((m for m in load_usermaps(me["username"]) if m.get("id") == parts[2]), None)
                return self.json(m) if m else self.json({"error": "Not found."}, 404)
            if parts == ["api", "killzones"]:
                map_id = (parse_qs(url.query).get("map") or [""])[0]
                game = (parse_qs(url.query).get("game") or ["hllv"])[0]
                if not MAP_ID_RE.match(map_id) or game not in ("hllv", "ww2"):
                    return self.not_found()
                with _lock:
                    reload_builders()
                    data = killzones.kill_zones(DATA, map_id, game)
                return self.json(data)
            if parts == ["tacmap"]:
                return self.send(301, b"", "text/plain", {"Location": "/maps"})
            if parts == ["maps"]:
                return self.send(200, page_bytes("maps_home.html", False), "text/html; charset=utf-8")
            if parts == ["maps", "hllv"]:
                return self.send(200, tacmap_html(), "text/html; charset=utf-8")
            if parts == ["maps", "ww2"]:
                return self.send(200, tacmap_html("ww2"), "text/html; charset=utf-8")
            return self.not_found()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # keep serving; show the error in the terminal
            log.exception("Error on %s", self.path)
            self.send(500, b"Server error, see the terminal", "text/plain; charset=utf-8")

    def shared_replay(self, link: str):
        """/s/<link>: one replay, read-only, for anyone who has the link."""
        gone = ("<!doctype html><meta charset='utf-8'><title>Link not available</title>"
                "<body style='background:#0f1210;color:#e6e8e3;font:15px system-ui;display:grid;place-items:center;height:90vh;margin:0'>"
                "<div style='text-align:center'><h2>This replay link is not available</h2>"
                "<p style='color:#9aa39b'>It was removed, or the address is incomplete.</p></div>").encode()
        info = None
        if SHARE_RE.match(link):
            with _shares_lock:
                info = load_shares().get(link)
        folder = match_dir(info["server"], info["match"]) if info else None
        if info and not folder:
            folder = merged_into(info["server"], info["match"])
        if not folder or is_recording(folder):
            return self.send(404, gone, "text/html; charset=utf-8", {"X-Robots-Tag": "noindex, nofollow"})
        return self.send(200, replay_html(folder), "text/html; charset=utf-8", {"X-Robots-Tag": "noindex, nofollow"})

    # ---- POST: login, logout, own password, admin panel ----------------------------
    def do_POST(self):
        parts = [unquote(p) for p in urlparse(self.path).path.strip("/").split("/") if p]
        try:
            if not self.same_origin():
                return self.json({"error": "Refused (request from another site)."}, 403)
            raw = self.body(3_000_000 if parts[:2] == ["api", "mymaps"] else 20000)
            if parts == ["login"]:
                form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
                nxt = form.get("next") or "/"
                if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
                    nxt = "/"
                try:
                    token = AUTH.login(form.get("username", "").strip(), form.get("password", ""), self.ip())
                except AuthError as e:
                    log.warning("Failed login for '%s' from %s", form.get("username", "")[:40], self.ip())
                    return self.send(303, b"", "text/plain", {"Location": "/login?error=" + quote(str(e)) + "&next=" + quote(nxt)})
                log.info("Login: %s from %s", form.get("username"), self.ip())
                return self.send(303, b"", "text/plain", {"Location": nxt, "Set-Cookie": self.cookie(token, 14 * 86400)})
            me = self.user()
            if not me:
                return self.json({"error": "Log in first."}, 401)
            if parts == ["logout"]:
                AUTH.logout(self.token())
                return self.json({"ok": True}, extra={"Set-Cookie": self.cookie("", 0)})
            data = json.loads(raw or b"{}")
            if parts == ["api", "account", "password"]:
                if not check_password(data.get("current", ""), AUTH.users[me["username"]]["pw"]):
                    return self.json({"error": "Your current password is wrong."}, 400)
                AUTH.update(me["username"], password=data.get("new", ""))
                token = AUTH.login(me["username"], data.get("new", ""), self.ip())   # stay logged in on this browser
                return self.json({"ok": True}, extra={"Set-Cookie": self.cookie(token, 14 * 86400)})
            if parts == ["api", "share"]:
                folder = match_dir(str(data.get("server") or ""), str(data.get("match") or ""))
                if not folder:
                    return self.json({"error": "Unknown match."}, 404)
                if is_recording(folder):
                    return self.json({"error": "This match is still being recorded: share it once it has ended."}, 400)
                key = (folder.parent.name, folder.name)
                with _shares_lock:
                    links = load_shares()
                    link = next((k for k, v in links.items() if (v["server"], v["match"]) == key), None)
                    if not link:
                        link = secrets.token_urlsafe(18)
                        links[link] = {"server": key[0], "match": key[1], "by": me["username"],
                                       "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                        store_shares(links)
                        log.info("%s shared the replay %s/%s", me["username"], *key)
                    info = links[link]
                return self.json({"link": link, "url": "/s/" + link, "by": info["by"], "created": info["created"],
                                  "can_remove": me["role"] == "admin" or info["by"] == me["username"]})
            if len(parts) == 4 and parts[:2] == ["api", "share"] and parts[3] == "delete":
                with _shares_lock:
                    links = load_shares()
                    info = links.get(parts[2])
                    if not info:
                        return self.json({"ok": True})
                    if me["role"] != "admin" and info["by"] != me["username"]:
                        return self.json({"error": f"Only {info['by']} or an admin can remove this link."}, 403)
                    del links[parts[2]]
                    store_shares(links)
                log.info("%s removed the shared link of %s/%s", me["username"], info["server"], info["match"])
                return self.json({"ok": True})
            if parts[:2] == ["api", "mymaps"]:
                now = datetime.now(timezone.utc).isoformat(timespec="seconds")
                with _maps_lock:
                    maps = load_usermaps(me["username"])
                    if len(parts) == 4 and parts[3] == "delete":
                        maps = [m for m in maps if m.get("id") != parts[2]]
                        store_usermaps(me["username"], maps)
                        return self.json({"ok": True})
                    if len(parts) != 2:
                        return self.not_found()
                    clean = clean_saved_map(data)
                    old = next((m for m in maps if data.get("id") and m.get("id") == data.get("id")), None)
                    if old:
                        old.update(clean, updated=now)
                        saved = old
                    else:
                        if len(maps) >= MAX_SAVED_MAPS:
                            return self.json({"error": f"You already have {MAX_SAVED_MAPS} saved maps: delete some first."}, 400)
                        saved = {"id": secrets.token_hex(6), **clean, "created": now, "updated": now}
                        maps.append(saved)
                    store_usermaps(me["username"], maps)
                log.info("%s saved the map '%s'", me["username"], saved["name"])
                return self.json(saved_summary(saved))
            if parts[:3] == ["api", "admin", "users"]:
                if me["role"] != "admin":
                    return self.json({"error": "Admins only."}, 403)
                if len(parts) == 3:
                    AUTH.create(data.get("username", "").strip(), data.get("password", ""), data.get("role", "member"), by=me["username"])
                    log.info("Admin %s created account %s (%s)", me["username"], data.get("username"), data.get("role"))
                    return self.json({"ok": True})
                name = parts[3]
                if len(parts) == 5 and parts[4] == "delete":
                    if name == me["username"]:
                        return self.json({"error": "You cannot delete your own account."}, 400)
                    AUTH.delete(name)
                    log.info("Admin %s deleted account %s", me["username"], name)
                    return self.json({"ok": True})
                if name == me["username"] and (data.get("disabled") or data.get("role") not in (None, "admin")):
                    return self.json({"error": "You cannot disable or demote your own account."}, 400)
                AUTH.update(name, role=data.get("role"), disabled=data.get("disabled"), password=data.get("password"))
                log.info("Admin %s changed account %s", me["username"], name)
                return self.json({"ok": True})
            return self.not_found()
        except AuthError as e:
            return self.json({"error": str(e)}, 400)
        except (ValueError, json.JSONDecodeError):
            return self.json({"error": "Bad request."}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("Error on POST %s", self.path)
            self.json({"error": "Server error, see the terminal."}, 500)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    host, port = ENV.get("WEB_HOST", "127.0.0.1"), int(ENV.get("WEB_PORT", 8080))
    httpd = ThreadingHTTPServer((host, port), Handler)
    shown = "localhost" if host in ("127.0.0.1", "0.0.0.0") else host
    log.info("Replay website on http://%s:%d  (Ctrl+C to stop)  matches from %s", shown, port, DATA)
    if ENV.get("PUBLIC_MAPS_PORT"):
        pport = int(ENV["PUBLIC_MAPS_PORT"])
        public = ThreadingHTTPServer((host, pport), PublicHandler)
        threading.Thread(target=public.serve_forever, daemon=True).start()
        log.info("Public maps page (no login) on http://%s:%d", shown, pport)
    if not AUTH.has_users():
        log.warning("No account yet: create the first admin with  python recorder/manage_users.py create-admin <login>")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    log.info("Stopped at %s", datetime.now(timezone.utc).isoformat(timespec="seconds"))


if __name__ == "__main__":
    main()
