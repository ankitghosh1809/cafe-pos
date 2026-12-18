"""First-run data: a real café starts empty; demo data is opt-in and never comes back by itself."""
import app as A
from conftest import db_one


def _count(table):
    return db_one(f"SELECT count(*) FROM {table}")[0]


def test_fresh_install_has_tables_and_categories_but_no_fake_history(monkeypatch):
    # regression: every fresh database used to be seeded with ~715 fake paid orders and 3 fake reviews
    monkeypatch.delenv("SEED_DEMO", raising=False)
    A.init_db()
    assert (_count("table_servers"), _count("categories")) == (10, 5)
    assert (_count("menu_items"), _count("orders"), _count("payments"), _count("reviews")) == (0, 0, 0, 0)
    assert {r[0] for r in [db_one("SELECT value FROM settings WHERE key='sac_code'")]} == {"9963"}


def test_demo_data_is_opt_in(monkeypatch):
    monkeypatch.setenv("SEED_DEMO", "1")
    A.init_db()
    assert _count("menu_items") > 20 and _count("reviews") == 3 and _count("orders") > 300
    assert db_one("SELECT count(*) FROM orders WHERE status <> 'paid'")[0] == 0
    # every demo bill is backed by a payment row for its full total, at café opening hours (IST)
    assert db_one("SELECT count(*) FROM orders o WHERE o.total <> (SELECT SUM(amount) FROM payments p WHERE p.order_id = o.id)")[0] == 0
    assert db_one("SELECT min(extract(hour FROM (paid_at AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata')), "
                  "max(extract(hour FROM (paid_at AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata')) FROM orders") == (8, 20)


def test_deleting_every_category_does_not_bring_the_defaults_back(monkeypatch):
    monkeypatch.setenv("SEED_DEMO", "1")
    A.init_db()
    from conftest import _conn
    conn = _conn()
    cur = conn.cursor()
    cur.execute("TRUNCATE orders, order_items, kitchen_tickets, payments, discount_requests, reviews, menu_items, categories RESTART IDENTITY CASCADE")
    conn.commit()
    conn.close()
    A.init_db()  # a restart
    assert (_count("categories"), _count("orders")) == (0, 0)


def test_init_is_idempotent(monkeypatch):
    monkeypatch.delenv("SEED_DEMO", raising=False)
    A.init_db()
    before = (_count("table_servers"), _count("users"), _count("categories"), _count("settings"))
    A.init_db()
    assert (_count("table_servers"), _count("users"), _count("categories"), _count("settings")) == before
