"""Payments ledger, invoice numbers, and Razorpay (mocked: the real API is never called)."""
import hashlib
import hmac
import json
from datetime import date

import pytest
import app as A
from conftest import db_one

SECRET, WH_SECRET = "rzp-secret-xyz", "whsec-xyz"


def _pay(client, auth, table, role="cashier", **body):
    return client.post(f"/api/tables/{table}/pay", headers=auth(role) if role else {}, json={"payment_method": "cash", **body})


def test_anonymous_and_floor_staff_cannot_take_cash_card_upi(client, auth, make_menu_item, order_at):
    # regression: anyone could POST /pay with cash and close a table's bill
    order_at("T1", make_menu_item()["id"])
    for method in ("cash", "card", "upi"):
        assert _pay(client, auth, "T1", role=None, payment_method=method).status_code == 401
        assert _pay(client, auth, "T1", role="waiter", payment_method=method).status_code == 403
        assert _pay(client, auth, "T1", role="kitchen", payment_method=method).status_code == 403
    assert client.get("/api/tables/T1/tab").get_json()["order"]["status"] == "open"
    assert _pay(client, auth, "T1", role="owner").get_json()["status"] == "paid"


def test_pay_validates_method_amount_and_state(client, auth, make_menu_item, order_at):
    assert _pay(client, auth, "T1").status_code == 400  # nothing on the table
    order_at("T1", make_menu_item(price=100)["id"])  # total 105
    assert _pay(client, auth, "T1", payment_method="barter").status_code == 400
    for amount in (0, -5, 105.01, "abc"):
        assert _pay(client, auth, "T1", amount=amount).status_code == 400, amount
    assert _pay(client, auth, "T1", amount=105).get_json()["status"] == "paid"
    assert _pay(client, auth, "T1").status_code == 400  # already closed -> no open tab


def test_split_bill_partial_payments_settle_on_the_last_one(client, auth, make_menu_item, order_at):
    order_at("T1", make_menu_item(price=200)["id"])  # total 210
    a = _pay(client, auth, "T1", amount=100).get_json()
    assert (a["status"], a["paid_total"], a["balance_due"]) == ("open", 100, 110)
    b = _pay(client, auth, "T1", payment_method="upi", amount=60.5, payment_ref="UTR123").get_json()
    assert (b["status"], b["balance_due"]) == ("open", 49.5)
    c = _pay(client, auth, "T1", payment_method="card").get_json()  # no amount = the whole balance
    assert (c["status"], c["payment_method"], c["paid_total"], c["balance_due"]) == ("paid", "split", 210, 0)
    assert [(p["method"], p["amount"]) for p in c["payments"]] == [("cash", 100), ("upi", 60.5), ("card", 49.5)]
    assert db_one("SELECT SUM(amount) FROM payments")[0] == 210


def test_same_method_twice_is_not_called_split(client, auth, make_menu_item, order_at):
    order_at("T1", make_menu_item(price=100)["id"])
    _pay(client, auth, "T1", amount=50)
    assert _pay(client, auth, "T1").get_json()["payment_method"] == "cash"


def test_more_food_after_a_part_payment_raises_the_balance(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    order_at("T2", item["id"])
    _pay(client, auth, "T2", amount=50)
    o = order_at("T2", item["id"])
    assert (o["total"], o["balance_due"]) == (210, 160)
    assert _pay(client, auth, "T2").get_json()["status"] == "paid"


def test_cannot_void_below_what_was_already_paid(client, auth, make_menu_item, order_at):
    o = order_at("T1", make_menu_item(price=100)["id"], 2)  # 210
    _pay(client, auth, "T1", amount=150)
    res = client.post(f"/api/orders/{o['id']}/items/{o['items'][0]['id']}/void", headers=auth("waiter"), json={"reason": "Changed mind"})
    assert (res.status_code, res.get_json()["error"]) == (409, "already_paid_more")
    assert client.get("/api/tables/T1/tab").get_json()["order"]["subtotal"] == 200  # rolled back


def test_payment_waits_for_unapproved_rounds(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    order_at("T1", item["id"])
    pending = client.post("/api/tables/T1/items", json={"items": [{"item_id": item["id"], "quantity": 1}]}).get_json()
    assert _pay(client, auth, "T1").get_json()["error"] == "pending_approval"
    client.post(f"/api/tickets/{pending['ticket_id']}/reject", headers=auth("waiter"))
    assert _pay(client, auth, "T1").get_json()["status"] == "paid"


def test_invoice_numbers_are_gapless_per_financial_year(client, auth, make_menu_item, order_at, monkeypatch):
    item = make_menu_item(price=100)
    nos = []
    for table, today in (("T1", date(2027, 3, 30)), ("T2", date(2027, 3, 31)), ("T3", date(2027, 4, 1)), ("T4", date(2027, 4, 2))):
        monkeypatch.setattr(A, "business_date", lambda ts=None, d=today: d)
        order_at(table, item["id"])
        nos.append(_pay(client, auth, table).get_json()["invoice_no"])
    assert nos == ["INV/26-27/00001", "INV/26-27/00002", "INV/27-28/00001", "INV/27-28/00002"]
    client.put("/api/settings", headers=auth("owner"), json={"invoice_prefix": "bc"})
    order_at("T5", item["id"])
    assert _pay(client, auth, "T5").get_json()["invoice_no"] == "BC/27-28/00003"


# ── Razorpay (mocked) ────────────────────────────────────────────────────
@pytest.fixture
def rzp(monkeypatch):
    monkeypatch.setattr(A, "RAZORPAY_KEY_ID", "rzp_test_abc")
    monkeypatch.setattr(A, "RAZORPAY_KEY_SECRET", SECRET)
    monkeypatch.setattr(A, "RAZORPAY_WEBHOOK_SECRET", WH_SECRET)
    minted = []

    def fake_request(path, body):
        assert path == "orders"
        minted.append({"id": f"order_{len(minted) + 1}", **body})
        return {"id": minted[-1]["id"]}
    monkeypatch.setattr(A, "_razorpay_request", fake_request)
    return minted


def _sig(order_id, payment_id, secret=SECRET):
    return hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


def _online(client, table, rp_order, rp_payment, sig=None):
    return client.post(f"/api/tables/{table}/pay", json={
        "payment_method": "online", "razorpay_order_id": rp_order, "razorpay_payment_id": rp_payment,
        "razorpay_signature": sig or _sig(rp_order, rp_payment)})


def test_create_payment_order_mints_the_server_computed_balance(client, auth, make_menu_item, order_at, rzp):
    # regression: this endpoint returned 500 (query() called fetchone() on an INSERT without RETURNING)
    order_at("T1", make_menu_item(price=200)["id"])
    _pay(client, auth, "T1", amount=10)
    res = client.post("/api/tables/T1/create-payment-order", json={"amount": 1})  # a client-sent amount means nothing
    assert res.status_code == 200, res.get_json()
    body = res.get_json()
    assert body["amount"] == 20000 and rzp[0]["amount"] == 20000 and body["key_id"] == "rzp_test_abc"
    assert db_one("SELECT amount_paise FROM payment_attempts WHERE razorpay_order_id=%s", (body["razorpay_order_id"],))[0] == 20000


def test_online_payment_is_verified_idempotent_and_settles(client, auth, make_menu_item, order_at, rzp):
    order_at("T1", make_menu_item(price=100)["id"])
    rp = client.post("/api/tables/T1/create-payment-order").get_json()["razorpay_order_id"]
    assert _online(client, "T1", rp, "pay_1", sig="0" * 64).status_code == 402
    assert _online(client, "T1", rp, "pay_1", sig=_sig(rp, "pay_1", "wrong-secret")).status_code == 402
    assert _online(client, "T1", "order_unknown", "pay_1").status_code == 400  # validly signed, but we never minted it
    paid = _online(client, "T1", rp, "pay_1").get_json()
    assert (paid["status"], paid["payment_method"], paid["paid_total"]) == ("paid", "online", 105)
    assert _online(client, "T1", rp, "pay_1").status_code == 200  # replay: no second row
    assert db_one("SELECT count(*) FROM payments")[0] == 1
    assert paid["invoice_no"].startswith("INV/")


def test_online_payment_only_covers_what_was_minted(client, auth, make_menu_item, order_at, rzp):
    # regression: extra food added after the Razorpay order was created used to be booked as paid
    item = make_menu_item(price=100)
    order_at("T1", item["id"])
    rp = client.post("/api/tables/T1/create-payment-order").get_json()["razorpay_order_id"]
    order_at("T1", item["id"])  # +105 after minting
    o = _online(client, "T1", rp, "pay_9").get_json()
    assert (o["status"], o["total"], o["paid_total"], o["balance_due"]) == ("open", 210, 105, 105)


def test_online_payment_errors(client, auth, make_menu_item, order_at, rzp, monkeypatch):
    assert client.post("/api/tables/T1/create-payment-order").get_json()["error"] == "nothing_to_pay"
    item = make_menu_item()
    order_at("T1", item["id"])
    client.post("/api/tables/T1/items", json={"items": [{"item_id": item["id"], "quantity": 1}]})  # waiting for approval
    assert client.post("/api/tables/T1/create-payment-order").get_json()["error"] == "pending_approval"
    monkeypatch.setattr(A, "RAZORPAY_KEY_SECRET", None)
    assert client.post("/api/tables/T1/create-payment-order").get_json()["error"] == "not_configured"
    assert _online(client, "T1", "o", "p").get_json()["error"] == "not_configured"


def test_razorpay_outage_is_a_clean_502(client, make_menu_item, order_at, rzp, monkeypatch):
    order_at("T1", make_menu_item()["id"])

    def down(path, body):
        raise RuntimeError("Could not reach Razorpay: timed out")
    monkeypatch.setattr(A, "_razorpay_request", down)
    res = client.post("/api/tables/T1/create-payment-order")
    assert (res.status_code, res.get_json()["error"]) == (502, "razorpay_error")


def test_payment_after_the_table_was_already_settled_is_flagged_not_lost(client, auth, make_menu_item, order_at, rzp):
    order_at("T1", make_menu_item()["id"])
    rp = client.post("/api/tables/T1/create-payment-order").get_json()["razorpay_order_id"]
    _pay(client, auth, "T1")  # cashier takes cash while the customer is on the Razorpay screen
    assert _online(client, "T1", rp, "pay_dup").status_code == 200
    assert db_one("SELECT count(*) FROM payments WHERE method='online'")[0] == 1
    assert db_one("SELECT count(*) FROM audit_log WHERE action='payment.orphan'")[0] == 1


def _webhook(client, payload, secret=WH_SECRET, sig=None):
    raw = json.dumps(payload).encode()
    sig = sig or hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/api/razorpay/webhook", data=raw, headers={"X-Razorpay-Signature": sig, "Content-Type": "application/json"})


def _captured(rp_order, pay_id, amount):
    return {"event": "payment.captured", "payload": {"payment": {"entity": {
        "id": pay_id, "order_id": rp_order, "amount": amount, "status": "captured"}}}}


def test_webhook_settles_a_bill_even_if_the_browser_never_came_back(client, make_menu_item, order_at, rzp):
    order_at("T1", make_menu_item(price=100)["id"])
    rp = client.post("/api/tables/T1/create-payment-order").get_json()["razorpay_order_id"]
    assert _webhook(client, _captured(rp, "pay_w", 10500), sig="f" * 64).status_code == 400
    assert _webhook(client, _captured(rp, "pay_w", 10500), secret="other").status_code == 400
    assert _webhook(client, _captured(rp, "pay_w", 10500)).status_code == 200
    assert client.get("/api/tables/T1/tab").get_json()["order"] is None  # settled
    assert _webhook(client, _captured(rp, "pay_w", 10500)).status_code == 200  # redelivery is a no-op
    assert _online(client, "T1", rp, "pay_w").status_code == 200  # ...and so is the browser arriving late
    assert db_one("SELECT count(*), sum(amount) FROM payments") == (1, 105)


def test_webhook_amount_mismatch_and_unknown_orders_are_ignored(client, make_menu_item, order_at, rzp):
    order_at("T1", make_menu_item(price=100)["id"])
    rp = client.post("/api/tables/T1/create-payment-order").get_json()["razorpay_order_id"]
    assert _webhook(client, _captured(rp, "pay_x", 100)).status_code == 200
    assert _webhook(client, _captured("order_nope", "pay_y", 10500)).status_code == 200
    assert _webhook(client, {"event": "payment.failed"}).status_code == 200
    assert db_one("SELECT count(*) FROM payments")[0] == 0
    assert db_one("SELECT count(*) FROM audit_log WHERE action='payment.amount_mismatch'")[0] == 1


def test_webhook_needs_its_secret_configured(client, monkeypatch):
    monkeypatch.setattr(A, "RAZORPAY_WEBHOOK_SECRET", None)
    assert _webhook(client, {"event": "x"}).status_code == 503
