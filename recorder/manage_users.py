"""Create or fix website accounts from the terminal (the password is typed, never shown).

Usage, from the project folder:
  python recorder/manage_users.py create-admin <login>     first admin account (or another one)
  python recorder/manage_users.py reset-password <login>   new password for an account
  python recorder/manage_users.py list                     list the accounts

Everything else (members, roles, disabling) is done in the website's admin panel.
"""

import getpass
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from hllrec.auth import Auth, AuthError, password_problem  # noqa: E402

ROOT = HERE.parent


def ask_password() -> str:
    while True:
        p1 = getpass.getpass("Password (nothing shows while you type): ")
        problem = password_problem(p1)
        if problem:
            print(problem)
            continue
        if getpass.getpass("Same password again: ") != p1:
            print("The two passwords are different, try again.")
            continue
        return p1


def main() -> None:
    auth = Auth(ROOT / "data")
    if len(sys.argv) < 2 or sys.argv[1] not in ("create-admin", "reset-password", "list"):
        print(__doc__)
        return
    cmd = sys.argv[1]
    if cmd == "list":
        for u in auth.list_users():
            print(f"  {u['username']:24} {u['role']:7} {'(disabled)' if u['disabled'] else ''}")
        if not auth.has_users():
            print("No account yet. Create one with: python recorder/manage_users.py create-admin <login>")
        return
    if len(sys.argv) < 3:
        print(f"Which login? Example: python recorder/manage_users.py {cmd} swanson.b")
        return
    name = sys.argv[2]
    try:
        if cmd == "create-admin":
            auth.create(name, ask_password(), "admin", by="terminal")
            print(f"Admin account '{name}' created. Log in at http://localhost:8080")
        else:
            if name not in auth.users:
                print(f"No account '{name}'.")
                return
            auth.update(name, password=ask_password())
            print(f"New password saved for '{name}'. Its open sessions were closed.")
    except AuthError as e:
        print(f"Not done: {e}")


if __name__ == "__main__":
    main()
