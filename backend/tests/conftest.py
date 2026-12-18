"""
Shared pytest fixtures.

These tests run against a REAL Postgres database (DATABASE_URL), not a mock: the app leans on
Postgres features (JSONB, partial unique indexes, row locks, time-zone maths) that an in-memory
stand-in wouldn't exercise honestly. Locally: point DATABASE_URL at a scratch database (see
README -> Running tests). In CI, GitHub Actions starts a Postgres service container.
"""
import os
import sys
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/cafepos_test")
os.environ.setdefault("OWNER_PASSWORD", "testowner123")
os.environ.setdefault("STAFF_PASSWORD", "teststaff123")
os.environ.setdefault("SECRET_KEY", "pytest-secret-not-for-prod")

import pytest

# Checked BEFORE importing the app (which creates tables) because the fixtures below TRUNCATE.
if "test" not in urlparse(os.environ["DATABASE_URL"]).path.lower():
    raise pytest.UsageError("Refusing to run: these tests wipe tables, so the DATABASE_URL database name must contain 'test'.")

import psycopg2
from werkzeug.security import generate_password_hash

import app as A

WIPE = ("orders, order_items, kitchen_tickets, payments, payment_attempts, discount_requests, reviews, audit_log, "
        "day_closes, invoice_counters, categories, menu_items, table_servers, settings")
STANDARD_USERS = {"owner": "owner", "kitchen": "kitchen", "cashier": "cashier", "waiter": "waiter"}
PASSWORDS = {"owner": os.environ["OWNER_PASSWORD"], "kitchen": os.environ["STAFF_PASSWORD"],
             "cashier": "cashier-pass-1", "waiter": "waiter-pass-1"}


def _conn():
    return psycopg2.connect(A._db_url())


@pytest.fixture(scope="session", autouse=True)
def _users():
    """One account per role with known passwords (hashing is slow, so once per session)."""
    conn = _conn()
    cur = conn.cursor()
    ids = {}
    for name, role in STANDARD_USERS.items():
        cur.execute(
            "INSERT INTO users(username, display_name, password_hash, role, created_at) VALUES(%s,%s,%s,%s,%s) "
            "ON CONFLICT (username) DO UPDATE SET password_hash = EXCLUDED.password_hash, role = EXCLUDED.role "
            "RETURNING id",
            (name, name.title(), generate_password_hash(PASSWORDS[name]), role, A.utcnow()),
        )
        ids[name] = cur.fetchone()[0]
    conn.commit()
    conn.close()
    return ids


@pytest.fixture(autouse=True)
def _clean_db(_users):
    """Every test starts from the same state: default tables and settings, no menu, no orders."""
    conn = _conn()
    cur = conn.cursor()
    cur.execute(f"TRUNCATE {WIPE} RESTART IDENTITY CASCADE")
    cur.execute("DELETE FROM users WHERE username <> ALL(%s)", (list(STANDARD_USERS),))
    cur.execute("UPDATE users SET active = TRUE, token_version = 0")
    A._seed_reference_data(cur)
    conn.commit()
    conn.close()
    A._menu_cache_clear()
    A._rate_hits.clear()
    yield


@pytest.fixture
def client():
    A.app.config["TESTING"] = True
    A.app.config["RATE_LIMIT_IN_TESTS"] = False
    with A.app.test_client() as c:
        yield c


@pytest.fixture
def auth(_users):
    """auth('cashier') -> Authorization header for that role's account."""
    return lambda role: {"Authorization": "Bearer " + A.make_token({"uid": _users[role], "ver": 0})}


@pytest.fixture
def owner_headers(auth):
    return auth("owner")


@pytest.fixture
def category(client, owner_headers):
    res = client.post("/api/categories", headers=owner_headers, json={"name": "Test Category", "icon": "T"})
    assert res.status_code == 201, res.get_json()
    return res.get_json()


@pytest.fixture
def make_menu_item(client, owner_headers, category):
    """make_menu_item(price=140, modifiers=[...]) -> item dict."""
    def _make(name="Test Item", price=100, available=1, modifiers=None):
        res = client.post("/api/menu/items", headers=owner_headers, json={
            "category_id": category["id"], "name": name, "price": price, "available": available, "modifiers": modifiers})
        assert res.status_code == 201, res.get_json()
        return res.get_json()
    return _make


@pytest.fixture
def order_at(client, auth):
    """order_at('T1', item_id, qty=1, role='waiter') -> order JSON (staff round, straight to the kitchen)."""
    def _place(table, item_id, qty=1, role="waiter"):
        res = client.post(f"/api/tables/{table}/items", headers=auth(role), json={"items": [{"item_id": item_id, "quantity": qty}]})
        assert res.status_code == 201, res.get_json()
        return res.get_json()
    return _place


def db_one(sql, params=()):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(sql, params)
    row = cur.fetchone()
    conn.close()
    return row
