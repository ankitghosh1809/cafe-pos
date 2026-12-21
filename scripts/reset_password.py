#!/usr/bin/env python3
"""Set a new password for a staff account (e.g. the owner is locked out). Also re-enables the account and signs it
out everywhere.

    python scripts/reset_password.py owner

Docker: docker compose exec app python /app/scripts/reset_password.py owner"""
import getpass
import os
import sys

import psycopg2
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash


def reset_password(dsn, username, password):
    """Returns False when there is no such user."""
    username = username.strip().lower()
    with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("UPDATE users SET password_hash=%s, token_version=token_version+1, active=TRUE WHERE username=%s",
                    (generate_password_hash(password), username))
        if not cur.rowcount:
            return False
        cur.execute("INSERT INTO audit_log(username, action, entity, entity_id) VALUES ('cli', 'password.reset', 'user', %s)", (username,))
    return True


if __name__ == "__main__":
    load_dotenv()
    dsn = os.getenv("DATABASE_URL") or sys.exit("DATABASE_URL is not set (put it in .env).")
    if len(sys.argv) != 2:
        sys.exit("usage: python scripts/reset_password.py USERNAME")
    pw = getpass.getpass("New password (8-200 characters): ")
    if not 8 <= len(pw) <= 200 or pw != getpass.getpass("Type it again: "):
        sys.exit("The passwords differ or are not 8-200 characters. Nothing changed.")
    if not reset_password(dsn, sys.argv[1], pw):
        sys.exit(f"There is no user called {sys.argv[1]!r}.")
    print("Done. That account is signed out everywhere and can log in with the new password.")
