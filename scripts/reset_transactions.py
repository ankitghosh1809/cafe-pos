#!/usr/bin/env python3
"""Go-live reset: delete every order, payment, kitchen ticket, review, day close and audit entry, and start invoice
numbers again at 00001. The menu, tables, settings and staff accounts are kept.

    python scripts/reset_transactions.py          (asks you to type RESET; --yes skips that)

Do it before opening day, after a backup (scripts/backup.sh).
Docker: docker compose exec app python /app/scripts/reset_transactions.py"""
import os
import sys

import psycopg2
from dotenv import load_dotenv


def reset(dsn):
    with psycopg2.connect(dsn) as conn, conn.cursor() as cur:  # one transaction: all or nothing
        # CASCADE reaches order_items, kitchen_tickets, payments and payment_attempts
        cur.execute("TRUNCATE orders, discount_requests, reviews, invoice_counters, day_closes, audit_log RESTART IDENTITY CASCADE")
        cur.execute("INSERT INTO audit_log(username, action) VALUES ('cli', 'system.reset')")


if __name__ == "__main__":
    load_dotenv()
    dsn = os.getenv("DATABASE_URL") or sys.exit("DATABASE_URL is not set (put it in .env).")
    print(f"This deletes ALL orders, payments and reports in the database on {psycopg2.extensions.parse_dsn(dsn).get('host')}.")
    if "--yes" not in sys.argv and input("Type RESET to continue: ").strip() != "RESET":
        sys.exit("Cancelled.")
    reset(dsn)
    print("Done. Orders, payments, reports and the audit log are empty; invoice numbers restart at 00001.")
