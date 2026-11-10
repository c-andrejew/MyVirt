"""myvirt-admin: command line helper for user management.

    myvirt-admin set-password <user> [--random]
    myvirt-admin list-users
    myvirt-admin delete-user <user>
"""
import argparse
import getpass
import secrets
import sys

from . import auth, db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="myvirt-admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("set-password", help="create a user or reset its password")
    sp.add_argument("username")
    sp.add_argument("--random", action="store_true",
                    help="generate a random password and print it")
    sp.add_argument("--stdin", action="store_true",
                    help="read the password from standard input (used by the installer)")
    sub.add_parser("list-users")
    du = sub.add_parser("delete-user")
    du.add_argument("username")
    sub.add_parser("has-users", help="exit 0 if at least one user exists")
    args = ap.parse_args(argv)

    db.init()
    if args.cmd == "set-password":
        if args.random:
            pw = secrets.token_urlsafe(12)
        elif args.stdin:
            pw = sys.stdin.readline().rstrip("\r\n")
            if len(pw) < 8:
                print("Password must be at least 8 characters", file=sys.stderr)
                return 1
        else:
            pw = getpass.getpass("New password: ")
            if pw != getpass.getpass("Repeat password: "):
                print("Passwords do not match", file=sys.stderr)
                return 1
            if len(pw) < 8:
                print("Password must be at least 8 characters", file=sys.stderr)
                return 1
        auth.set_password(args.username, pw)
        print(pw if args.random else f"Password for '{args.username}' set.")
    elif args.cmd == "list-users":
        for row in db.query("SELECT username FROM users ORDER BY username"):
            print(row["username"])
    elif args.cmd == "delete-user":
        db.execute("DELETE FROM users WHERE username=?", (args.username,))
        db.execute("DELETE FROM sessions WHERE username=?", (args.username,))
        print(f"Deleted '{args.username}'.")
    elif args.cmd == "has-users":
        return 0 if auth.user_count() > 0 else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
