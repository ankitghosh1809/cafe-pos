"""Owner reports, day close, audit log, settings, seeding and café-time day boundaries."""
import csv
import io
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import psycopg2
import app as A
from conftest import db_one


def _exec(sql, params=()):
    conn = psycopg2.connect(A._db_url())
    cur = conn.cursor()
    cur.execute(sql, params)
    conn.commit()
    conn.close()


def _paid(client, auth, order_at, item_id, table, method="cash", qty=1, created=None, paid=None):
    o = order_at(table, item_id, qty)
    res = client.post(f"/api/tables/{table}/pay", headers=auth("cashier"), json={"payment_method": method})
    assert res.get_json()["status"] == "paid"
    if created or paid:
        _exec("UPDATE orders SET created_at=%s, paid_at=%s WHERE id=%s", (created or paid, paid or created, o["id"]))
        _exec("UPDATE payments SET created_at=%s WHERE order_id=%s", (paid or created, o["id"]))
    return o["id"]


def test_business_day_follows_the_cafe_timezone(monkeypatch):
    monkeypatch.setattr(A, "CAFE_TZ", ZoneInfo("Asia/Kolkata"))
    start, end = A.day_bounds_utc(date(2026, 12, 18))
    assert (start, end) == (datetime(2026, 12, 17, 18, 30), datetime(2026, 12, 18, 18, 30))
    assert A.business_date(datetime(2026, 12, 17, 18, 29)) == date(2026, 12, 17)
    assert A.business_date(datetime(2026, 12, 17, 18, 30)) == date(2026, 12, 18)


def test_reports_are_keyed_on_paid_at_in_cafe_time(client, auth, make_menu_item, order_at):
    # regression: reports grouped on DATE(created_at) and compared against the DB server's UTC "today"
    item = make_menu_item(price=100)
    today = A.business_date()
    s, e = A.day_bounds_utc(today)
    _paid(client, auth, order_at, item["id"], "T1", created=s - timedelta(minutes=10), paid=s + timedelta(minutes=10))  # ordered 'yesterday', paid today
    _paid(client, auth, order_at, item["id"], "T2", created=s + timedelta(minutes=20), paid=s + timedelta(hours=10), method="upi")
    _paid(client, auth, order_at, item["id"], "T3", paid=s - timedelta(minutes=1))  # last minute of yesterday
    sales = lambda period: client.get(f"/api/reports/sales?period={period}", headers=auth("owner")).get_json()
    day, week = sales("today"), sales("week")
    assert day["summary"]["order_count"] == 2 and day["summary"]["revenue"] == 210
    assert week["summary"]["order_count"] == 3
    assert [(d["day"], d["orders"]) for d in week["daily"]] == [(str(today - timedelta(days=1)), 1), (str(today), 2)]
    assert {m["method"]: m["amount"] for m in day["by_method"]} == {"cash": 105, "upi": 105}
    assert day["top_items"][0]["name"] == "Test Item" and day["top_items"][0]["qty"] == 2
    assert day["summary"]["tax_collected"] == 10 and day["summary"]["taxable_value"] == 200


def test_voids_are_reported_separately_from_revenue(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    _paid(client, auth, order_at, item["id"], "T1")
    gone = order_at("T2", item["id"])
    client.post(f"/api/orders/{gone['id']}/void", headers=auth("cashier"), json={"reason": "Customer left"})
    s = client.get("/api/reports/sales", headers=auth("owner")).get_json()["summary"]
    assert (s["order_count"], s["revenue"], s["voids_count"], s["voids_total"]) == (1, 105, 1, 105)


def test_order_history_filters_pages_and_exports_csv(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    for t in ("T1", "T2", "T3"):
        _paid(client, auth, order_at, item["id"], t)
    today = str(A.business_date())
    page = client.get(f"/api/reports/order-history?date={today}&per_page=2&page=2", headers=auth("owner")).get_json()
    assert (page["total"], page["total_pages"], len(page["orders"])) == (3, 2, 1)
    assert client.get("/api/reports/order-history?date=2020-01-01", headers=auth("owner")).get_json()["total"] == 0
    assert client.get("/api/reports/order-history?date=garbage", headers=auth("owner")).status_code == 400
    res = client.get(f"/api/reports/order-history/export?date={today}", headers=auth("owner"))
    assert res.mimetype == "text/csv" and f"orders-{today}.csv" in res.headers["Content-Disposition"]
    rows = list(csv.DictReader(io.StringIO(res.get_data(as_text=True))))
    assert len(rows) == 3 and rows[0]["Invoice No"].startswith("INV/") and {"CGST", "SGST", "Taxable Value"} <= set(rows[0])
    assert (rows[0]["Total"], rows[0]["CGST"], rows[0]["SGST"]) == ("105.00", "2.50", "2.50")


def test_day_close_counts_cash_and_cannot_be_repeated(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    _paid(client, auth, order_at, item["id"], "T1")
    _paid(client, auth, order_at, item["id"], "T2", method="upi")
    order_at("T3", item["id"])  # still open
    summary = client.get("/api/shifts/summary", headers=auth("cashier")).get_json()
    assert (summary["orders_paid"], summary["revenue"], summary["cash_collected"], summary["open_tabs"]["count"]) == (2, 210, 105, 1)
    assert summary["closed"] is None
    assert client.post("/api/shifts/close", headers=auth("cashier"), json={}).status_code == 400  # counted cash is required
    res = client.post("/api/shifts/close", headers=auth("cashier"), json={"opening_float": 500, "counted_cash": 600, "note": "short"})
    row = res.get_json()
    assert res.status_code == 201 and (row["expected_cash"], row["variance"], row["closed_by"]) == (605, -5, "cashier")
    assert client.post("/api/shifts/close", headers=auth("owner"), json={"counted_cash": 1}).get_json()["error"] == "already_closed"
    assert client.get("/api/shifts/summary", headers=auth("owner")).get_json()["closed"]["variance"] == -5
    shifts = client.get("/api/shifts", headers=auth("owner")).get_json()
    assert len(shifts) == 1 and shifts[0]["business_date"] == str(A.business_date())  # ISO date, not an HTTP-date


def test_audit_log_records_who_did_what(client, auth, make_menu_item, order_at):
    _paid(client, auth, order_at, make_menu_item()["id"], "T1")
    rows = client.get("/api/audit?action=payment.add", headers=auth("owner")).get_json()
    assert len(rows) == 1 and rows[0]["username"] == "cashier" and rows[0]["detail"]["settled"] is True
    actions = {r["action"] for r in client.get("/api/audit", headers=auth("owner")).get_json()}
    assert {"menu.create", "category.create", "payment.add"} <= actions
    assert client.get("/api/audit?limit=0", headers=auth("owner")).status_code == 400


GOOD_SETTINGS = {
    "cafe_name": "Chai Point", "address": "12 MG Road, Pune", "phone": "+91 98765 43210", "gstin": "27aapfu0939f1zv",
    "fssai": "12345678901234", "sac_code": "996331", "tax_rate": 5, "invoice_prefix": "cp",
    "thank_you": "Come again!", "customer_orders_need_approval": True,
}


def test_settings_roundtrip_and_public_config(client, auth):
    res = client.put("/api/settings", headers=auth("owner"), json=GOOD_SETTINGS)
    assert res.status_code == 200, res.get_json()
    s = client.get("/api/settings", headers=auth("owner")).get_json()
    assert (s["gstin"], s["invoice_prefix"], s["tax_rate"], s["cafe_name"]) == ("27AAPFU0939F1ZV", "CP", 5.0, "Chai Point")
    cfg = client.get("/api/config").get_json()
    assert cfg["cafe_name"] == "Chai Point" and cfg["tax_rate"] == 5 and "gstin" not in cfg and "RAZORPAY_KEY_SECRET" not in str(cfg)
    assert db_one("SELECT count(*) FROM audit_log WHERE action='settings.update'")[0] == 1


@pytest.mark.parametrize("bad", [
    {"gstin": "123"}, {"gstin": "27AAPFU0939F1Z"}, {"fssai": "123"}, {"fssai": "1234567890123x"}, {"sac_code": "12"},
    {"sac_code": "ABCDEF"}, {"tax_rate": 29}, {"tax_rate": -1}, {"tax_rate": "abc"}, {"invoice_prefix": "TOOLONG"},
    {"invoice_prefix": "A/B"}, {"cafe_name": ""}, {"cafe_name": "x" * 61}, {"customer_orders_need_approval": "yes"}, {"phone": "9" * 21},
    {"unknown_key": 1}, {},
])
def test_settings_validation(client, auth, bad):
    assert client.put("/api/settings", headers=auth("owner"), json=bad).status_code == 400


def test_clearing_optional_settings_is_allowed(client, auth):
    client.put("/api/settings", headers=auth("owner"), json=GOOD_SETTINGS)
    assert client.put("/api/settings", headers=auth("owner"), json={"gstin": "", "fssai": "", "address": ""}).status_code == 200
