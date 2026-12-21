"""Bill maths: GST on the discounted value, half-up rounding, configurable rate, the receipt split."""
from decimal import Decimal

import pytest
import app as A


def _discount(client, auth, table, pct):
    req = client.post(f"/api/tables/{table}/discount-request")
    assert req.status_code in (200, 201), req.get_json()
    res = client.post(f"/api/discount-requests/{req.get_json()['id']}/resolve", headers=auth("owner"),
                      json={"action": "approve", "discount_percent": pct})
    assert res.status_code == 200, res.get_json()


def test_tax_is_charged_on_the_discounted_value(client, auth, make_menu_item, order_at):
    # regression: tax used to be computed before the discount (320 @10% off -> 304.00; correct is 302.40)
    order_at("T1", make_menu_item(price=320)["id"])
    _discount(client, auth, "T1", 10)
    o = client.get("/api/tables/T1/tab").get_json()["order"]
    assert (o["subtotal"], o["discount"], o["taxable_value"], o["tax"], o["total"]) == (320, 32, 288, 14.4, 302.4)


def test_discount_is_kept_when_more_food_is_added_and_validated(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    order_at("T1", item["id"])
    _discount(client, auth, "T1", 20)
    o = order_at("T1", item["id"])
    assert (o["subtotal"], o["discount"], o["total"]) == (200, 40, 168)
    req = client.post("/api/tables/T2/discount-request")
    assert req.status_code == 400  # nothing on the table yet
    order_at("T2", item["id"])
    rid = client.post("/api/tables/T2/discount-request").get_json()["id"]
    for pct in (0, -5, 101, "abc"):
        res = client.post(f"/api/discount-requests/{rid}/resolve", headers=auth("owner"), json={"action": "approve", "discount_percent": pct})
        assert res.status_code == 400, pct
    assert client.post(f"/api/discount-requests/{rid}/resolve", headers=auth("owner"), json={"action": "deny"}).get_json()["status"] == "denied"
    assert client.post(f"/api/discount-requests/{rid}/resolve", headers=auth("owner"), json={"action": "deny"}).status_code == 409


@pytest.mark.parametrize("price,qty,rate,tax,total", [
    (33.33, 3, "5", 5.00, 104.99),     # 99.99 * 5% = 4.9995 -> 5.00
    (10.10, 1, "5", 0.51, 10.61),      # 0.505 -> 0.51 (round-half-up, not float/bankers rounding)
    (100, 1, "18", 18.00, 118.00),
    (100, 1, "0", 0.00, 100.00),
    (199.99, 2, "12", 48.00, 447.98),  # 399.98 * 12% = 47.9976
])
def test_tax_rate_setting_and_rounding(client, auth, make_menu_item, order_at, price, qty, rate, tax, total):
    assert client.put("/api/settings", headers=auth("owner"), json={"tax_rate": float(rate)}).status_code == 200
    o = order_at("T1", make_menu_item(price=price)["id"], qty)
    assert (o["tax"], o["total"]) == (tax, total)


def test_receipt_splits_gst_and_names_the_document(client, auth, make_menu_item, order_at):
    o = order_at("T1", make_menu_item(price=10.10)["id"])  # tax 0.51 -> CGST 0.26 + SGST 0.25 (remainder goes to SGST)
    bill = client.get(f"/api/orders/{o['id']}/receipt", headers=auth("cashier")).get_json()["receipt"]
    assert bill["title"] == "BILL" and bill["tax_breakup"]["cgst"] == 0.26 and bill["tax_breakup"]["sgst"] == 0.25
    client.put("/api/settings", headers=auth("owner"), json={"gstin": "27AAPFU0939F1ZV", "address": "1 MG Road", "fssai": "12345678901234"})
    unpaid = client.get(f"/api/orders/{o['id']}/receipt", headers=auth("cashier")).get_json()["receipt"]
    assert unpaid["title"] == "BILL"  # a tax invoice only exists once it's paid
    client.post("/api/tables/T1/pay", headers=auth("cashier"), json={"payment_method": "cash"})
    paid = client.get(f"/api/orders/{o['id']}/receipt", headers=auth("cashier")).get_json()["receipt"]
    assert paid["title"] == "TAX INVOICE" and paid["gstin"] == "27AAPFU0939F1ZV" and paid["invoice_no"].startswith("INV/")
    assert paid["tax_rate"] == "5%" and paid["fssai"] == "12345678901234" and paid["paid_at"].endswith("Z")


def test_receipt_access(client, auth, make_menu_item, order_at):
    o = order_at("T1", make_menu_item()["id"])
    assert client.get(f"/api/orders/{o['id']}/receipt").status_code == 404
    assert client.get(f"/api/orders/{o['id']}/receipt?token=wrong").status_code == 404
    assert client.get(f"/api/orders/{o['id']}/receipt?token={o['receipt_token']}").status_code == 200
    assert client.get(f"/api/orders/{o['id']}/receipt", headers=auth("waiter")).status_code == 404  # waiters need the token too
    assert client.get(f"/api/orders/{o['id']}/receipt", headers=auth("cashier")).status_code == 200


def test_money_helpers():
    assert A._q2(Decimal("2.675")) == Decimal("2.68") and A._q2(0.125) == Decimal("0.13")
    assert A._paise(1.1) == 110 and A._paise(Decimal("19.995")) == 2000
