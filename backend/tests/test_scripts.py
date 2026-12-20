"""The maintenance scripts change live data, so each gets a real round-trip."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts"))
import reset_password
import reset_transactions

import app as A
from conftest import db_one


def test_go_live_reset_clears_trading_data_but_keeps_the_setup(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    assert client.put("/api/settings", headers=auth("owner"), json={"cafe_name": "Keep Me"}).status_code == 200
    order_at("T1", item["id"])
    paid = client.post("/api/tables/T1/pay", headers=auth("cashier"), json={"payment_method": "cash"}).get_json()
    assert paid["invoice_no"].endswith("/00001")

    reset_transactions.reset(A._db_url())

    for table in ("orders", "order_items", "kitchen_tickets", "payments", "invoice_counters"):
        assert db_one(f"SELECT count(*) FROM {table}")[0] == 0, table
    assert db_one("SELECT count(*), min(action) FROM audit_log") == (1, "system.reset")  # only the reset itself
    assert db_one("SELECT count(*) FROM menu_items")[0] == 1
    assert db_one("SELECT count(*) FROM users")[0] >= 4
    assert db_one("SELECT value FROM settings WHERE key='cafe_name'")[0] == "Keep Me"
    assert db_one("SELECT count(*) FROM table_servers")[0] > 0

    order_at("T1", item["id"])
    again = client.post("/api/tables/T1/pay", headers=auth("cashier"), json={"payment_method": "cash"}).get_json()
    assert again["invoice_no"].endswith("/00001") and again["id"] == 1  # numbering and ids start over


def test_password_reset_signs_the_user_out_and_the_new_password_works(client, auth):
    headers = auth("cashier")
    assert client.get("/api/me", headers=headers).status_code == 200
    assert reset_password.reset_password(A._db_url(), " Cashier ", "a-brand-new-pass") is True
    assert client.get("/api/me", headers=headers).status_code == 401  # the old session is revoked
    login = client.post("/api/login", json={"username": "cashier", "password": "a-brand-new-pass"})
    assert login.status_code == 200 and login.get_json()["user"]["role"] == "cashier"
    assert reset_password.reset_password(A._db_url(), "nobody-here", "whatever-pass") is False
