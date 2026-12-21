"""Accounts, roles, sessions and the shared DB helper."""
import pytest
import app as A
from conftest import PASSWORDS

OWNER, CASH, WAIT, KIT = "owner", "cashier", "waiter", "kitchen"
ALL = {OWNER, CASH, WAIT, KIT}

# (method, path, roles allowed). Authorised roles may still get 400/404 for the empty body; they must not get 401/403.
MATRIX = [
    ("get", "/api/users", {OWNER}), ("post", "/api/users", {OWNER}), ("put", "/api/users/1", {OWNER}),
    ("get", "/api/settings", {OWNER}), ("put", "/api/settings", {OWNER}),
    ("post", "/api/menu/items", {OWNER}), ("put", "/api/menu/items/1", {OWNER}), ("delete", "/api/menu/items/1", {OWNER}),
    ("post", "/api/categories", {OWNER}), ("put", "/api/categories/1", {OWNER}), ("delete", "/api/categories/1", {OWNER}),
    ("post", "/api/tables", {OWNER}), ("put", "/api/tables/T1/server", {OWNER}), ("delete", "/api/tables/T1", {OWNER}),
    ("get", "/api/reports/sales", {OWNER}), ("get", "/api/reports/order-history", {OWNER}),
    ("get", "/api/reports/order-history/export", {OWNER}),
    ("get", "/api/audit", {OWNER}), ("get", "/api/shifts", {OWNER}), ("get", "/api/discount-requests", {OWNER}),
    ("post", "/api/discount-requests/1/resolve", {OWNER}), ("get", "/api/reviews", {OWNER}),
    ("get", "/api/shifts/summary", {OWNER, CASH}), ("post", "/api/shifts/close", {OWNER, CASH}),
    ("get", "/api/orders", {OWNER, CASH}), ("get", "/api/orders/1", {OWNER, CASH}), ("post", "/api/orders/1/void", {OWNER, CASH}),
    ("get", "/api/tables/status", {OWNER, CASH, WAIT}), ("get", "/api/tickets/pending", {OWNER, CASH, WAIT}),
    ("post", "/api/tickets/1/approve", {OWNER, CASH, WAIT}), ("post", "/api/tickets/1/reject", {OWNER, CASH, WAIT}),
    ("post", "/api/takeaway", {OWNER, CASH, WAIT}), ("post", "/api/orders/1/move", {OWNER, CASH, WAIT}),
    ("post", "/api/orders/1/items/1/void", {OWNER, CASH, WAIT}),
    ("get", "/api/kitchen/queue", ALL), ("patch", "/api/tickets/1/status", ALL),
    ("get", "/api/me", ALL), ("put", "/api/me/password", ALL),
]


@pytest.mark.parametrize("method,path,allowed", MATRIX)
def test_role_matrix(client, auth, method, path, allowed):
    call = getattr(client, method)
    assert call(path, json={}).status_code == 401
    for role in ALL:
        code = call(path, headers=auth(role), json={}).status_code
        if role in allowed:
            assert code not in (401, 403), (role, code)
        else:
            assert code == 403, (role, code)


def test_login_and_wrong_password(client):
    ok = client.post("/api/login", json={"username": "cashier", "password": PASSWORDS[CASH]})
    assert ok.status_code == 200 and ok.get_json()["user"]["role"] == CASH
    bad = client.post("/api/login", json={"username": "cashier", "password": "nope-nope"})
    assert (bad.status_code, bad.get_json()["error"]) == (401, "invalid_credentials")
    ghost = client.post("/api/login", json={"username": "ghost", "password": "x"})
    assert (ghost.status_code, ghost.get_json()["error"]) == (401, "invalid_credentials")  # same answer: no user enumeration


def test_non_ascii_password_is_401_not_500(client):
    # regression: hmac.compare_digest() on str raised TypeError for non-ASCII input -> 500
    assert client.post("/api/owner/login", json={"password": "pässwörd-ñ"}).status_code == 401
    assert client.post("/api/login", json={"username": "owner", "password": "पासवर्ड"}).status_code == 401
    assert client.post("/api/login", json={"username": "owner", "password": 12345}).status_code == 401


def test_legacy_shared_password_logins_still_work(client):
    t = client.post("/api/owner/login", json={"password": PASSWORDS[OWNER]}).get_json()["token"]
    assert client.get("/api/owner/verify", headers={"Authorization": "Bearer " + t}).status_code == 200
    k = client.post("/api/staff/login", json={"password": PASSWORDS[KIT]})
    assert k.status_code == 200 and k.get_json()["user"]["role"] == KIT


def test_login_is_throttled_per_account_not_per_cafe(client):
    for _ in range(8):
        assert client.post("/api/login", json={"username": "waiter", "password": "bad-bad-bad"}).status_code == 401
    locked = client.post("/api/login", json={"username": "waiter", "password": PASSWORDS[WAIT]})
    assert locked.status_code == 429  # even the right password waits out the lockout
    assert client.post("/api/login", json={"username": "cashier", "password": PASSWORDS[CASH]}).status_code == 200


def test_tampered_and_expired_tokens_are_rejected(client, _users):
    good = A.make_token({"uid": _users[OWNER], "ver": 0})
    assert client.get("/api/me", headers={"Authorization": "Bearer " + good}).status_code == 200
    assert client.get("/api/me", headers={"Authorization": "Bearer " + good[:-2] + "xx"}).status_code == 401
    expired = A.make_token({"uid": _users[OWNER], "ver": 0}, max_age=-5)
    assert client.get("/api/me", headers={"Authorization": "Bearer " + expired}).status_code == 401
    assert client.get("/api/me", headers={"Authorization": "Bearer " + A.make_token({"uid": "1", "ver": 0})}).status_code == 401


def _new_user(client, owner_headers, username="temp", role=WAIT, password="temp-pass-123"):
    res = client.post("/api/users", headers=owner_headers,
                      json={"username": username, "password": password, "role": role, "display_name": "Temp"})
    assert res.status_code == 201, res.get_json()
    tok = client.post("/api/login", json={"username": username, "password": password}).get_json()["token"]
    return res.get_json()["id"], {"Authorization": "Bearer " + tok}


def test_deactivating_or_demoting_a_user_revokes_live_sessions(client, owner_headers):
    uid, h = _new_user(client, owner_headers)
    assert client.get("/api/me", headers=h).status_code == 200
    assert client.put(f"/api/users/{uid}", headers=owner_headers, json={"active": False}).status_code == 200
    assert client.get("/api/me", headers=h).status_code == 401
    assert client.post("/api/login", json={"username": "temp", "password": "temp-pass-123"}).status_code == 401


def test_changing_own_password_revokes_old_token_and_issues_a_new_one(client, owner_headers):
    _, h = _new_user(client, owner_headers)
    wrong = client.put("/api/me/password", headers=h, json={"current_password": "x", "new_password": "another-pass-1"})
    assert (wrong.status_code, wrong.get_json()["error"]) == (400, "wrong_password")
    short = client.put("/api/me/password", headers=h, json={"current_password": "temp-pass-123", "new_password": "short"})
    assert short.get_json()["error"] == "weak_password"
    ok = client.put("/api/me/password", headers=h, json={"current_password": "temp-pass-123", "new_password": "another-pass-1"})
    assert ok.status_code == 200
    assert client.get("/api/me", headers=h).status_code == 401
    assert client.get("/api/me", headers={"Authorization": "Bearer " + ok.get_json()["token"]}).status_code == 200


def test_cannot_remove_the_last_owner(client, owner_headers, _users):
    for body in ({"role": CASH}, {"active": False}):
        res = client.put(f"/api/users/{_users[OWNER]}", headers=owner_headers, json=body)
        assert (res.status_code, res.get_json()["error"]) == (409, "last_owner")


def test_user_validation_and_duplicates(client, owner_headers):
    ok = {"username": "dup", "password": "long-enough-pass", "role": WAIT}
    assert client.post("/api/users", headers=owner_headers, json=ok).status_code == 201
    assert client.post("/api/users", headers=owner_headers, json=ok).status_code == 409
    for bad in ({**ok, "username": "x"}, {**ok, "role": "boss"}, {**ok, "password": "short"}, {**ok, "username": "Has Space"}):
        assert client.post("/api/users", headers=owner_headers, json=bad).status_code == 400, bad


def test_password_hashes_are_never_returned(client, owner_headers):
    body = client.get("/api/users", headers=owner_headers).get_data(as_text=True)
    assert "password" not in body and "scrypt" not in body


def test_query_helper_handles_statements_without_a_result_set():
    # regression: query() called fetchone() on an INSERT/UPDATE with no RETURNING, which broke create_payment_order
    assert A.query("UPDATE settings SET value = value WHERE key = 'no-such-key'") == 0
    assert A.query("INSERT INTO settings(key, value) VALUES('t-key', 'v') RETURNING key") == "t-key"
    assert A.query("UPDATE settings SET value='w' WHERE key='t-key'") == 1
    assert not A.query("UPDATE settings SET value='w' WHERE key='absent' RETURNING key")  # falsy = nothing matched
    assert A.query("SELECT 1 AS n", fetch=True) == [{"n": 1}]


def test_malformed_requests_are_400_never_500(client, owner_headers):
    assert client.post("/api/login", data="not json", content_type="application/json").status_code == 400
    assert client.post("/api/login", json=[1, 2]).status_code == 400
    assert client.post("/api/menu/items", headers=owner_headers, json={"name": "x"}).status_code == 400
    assert client.get("/api/reports/order-history?page=abc", headers=owner_headers).status_code == 400
    assert client.get("/api/no-such-endpoint").get_json()["error"] == "not_found"


def test_health_reports_database_state(client, monkeypatch):
    assert client.get("/api/health").get_json() == {"status": "running", "db": True}

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(A, "query", boom)
    res = client.get("/api/health")
    assert res.status_code == 503 and res.get_json()["status"] == "degraded"
