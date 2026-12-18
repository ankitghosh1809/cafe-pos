"""Ordering: rounds, approval, kitchen, voids, takeaway, tables, categories, menu."""
import pytest
from conftest import db_one


def _items(item, qty=1, **extra):
    return {"items": [{"item_id": item["id"], "quantity": qty, **extra}]}


def _kitchen(client, auth, role="kitchen"):
    return client.get("/api/kitchen/queue", headers=auth(role)).get_json()


def test_customer_round_waits_for_approval_then_reaches_the_kitchen(client, auth, make_menu_item):
    item = make_menu_item(price=100)
    order = client.post("/api/tables/T1/items", json=_items(item, 2)).get_json()
    assert order["ticket_status"] == "pending" and order["subtotal"] == 0  # pending lines aren't billed yet
    assert _kitchen(client, auth) == []
    pending = client.get("/api/tickets/pending", headers=auth("waiter")).get_json()
    assert [t["table_no"] for t in pending] == ["T1"] and pending[0]["items"][0]["quantity"] == 2

    ok = client.post(f"/api/tickets/{order['ticket_id']}/approve", headers=auth("waiter"))
    assert ok.status_code == 200 and ok.get_json()["status"] == "new"
    assert [t["id"] for t in _kitchen(client, auth)] == [order["ticket_id"]]
    tab = client.get("/api/tables/T1/tab").get_json()["order"]
    assert tab["subtotal"] == 200 and tab["total"] == 210
    assert client.post(f"/api/tickets/{order['ticket_id']}/approve", headers=auth("waiter")).status_code == 409


def test_staff_rounds_skip_approval(client, auth, make_menu_item, order_at):
    order = order_at("T2", make_menu_item()["id"])
    assert order["ticket_status"] == "new" and order["placed_by"] == "staff"
    assert len(_kitchen(client, auth)) == 1


def test_approval_can_be_switched_off(client, auth, make_menu_item):
    assert client.put("/api/settings", headers=auth("owner"), json={"customer_orders_need_approval": False}).status_code == 200
    order = client.post("/api/tables/T1/items", json=_items(make_menu_item())).get_json()
    assert order["ticket_status"] == "new"
    assert client.get("/api/config").get_json()["customer_orders_need_approval"] is False


def test_declined_round_is_not_billed_and_frees_an_otherwise_empty_table(client, auth, make_menu_item):
    item = make_menu_item(price=100)
    order = client.post("/api/tables/T1/items", json=_items(item)).get_json()
    res = client.post(f"/api/tickets/{order['ticket_id']}/reject", headers=auth("waiter"), json={"reason": "Sold out"})
    assert res.get_json()["status"] == "rejected"
    assert client.get("/api/tables/T1/tab").get_json()["order"] is None  # nothing was billed: table is free again
    assert db_one("SELECT status, total FROM orders")[0] == "cancelled"
    assert client.get("/api/reports/sales", headers=auth("owner")).get_json()["summary"]["voids_count"] == 0


def test_later_rounds_reach_the_kitchen_after_earlier_ones_were_served(client, auth, make_menu_item, order_at):
    # regression: kitchen_status was per ORDER, so once a tab was 'served' later orders never showed up in the kitchen
    item = make_menu_item()
    first = order_at("T3", item["id"])
    client.patch(f"/api/tickets/{first['ticket_id']}/status", headers=auth("kitchen"), json={"status": "served"})
    assert _kitchen(client, auth) == []
    second = order_at("T3", item["id"], 2)
    queue = _kitchen(client, auth)
    assert [t["id"] for t in queue] == [second["ticket_id"]] and queue[0]["round_no"] == 2
    assert queue[0]["items"][0]["quantity"] == 2


def test_kitchen_status_flow_and_validation(client, auth, make_menu_item, order_at):
    t = order_at("T1", make_menu_item()["id"])["ticket_id"]
    for status in ("preparing", "ready", "served"):
        res = client.patch(f"/api/tickets/{t}/status", headers=auth("kitchen"), json={"status": status})
        assert res.status_code == 200 and res.get_json()["status"] == status
    assert client.patch(f"/api/tickets/{t}/status", headers=auth("kitchen"), json={"status": "cooked"}).status_code == 400
    assert client.patch("/api/tickets/9999/status", headers=auth("kitchen"), json={"status": "ready"}).status_code == 404
    assert client.get("/api/tables/T1/tab").get_json()["order"]["kitchen_status"] == "served"


def test_customer_cannot_flood_the_staff_queue(client, make_menu_item):
    item = make_menu_item()
    codes = [client.post("/api/tables/T4/items", json=_items(item)).status_code for _ in range(4)]
    assert codes == [201, 201, 201, 429]  # at most 3 rounds waiting for approval per table


def test_customer_ordering_is_rate_limited_per_ip(client, make_menu_item):
    import app as A
    A.app.config["RATE_LIMIT_IN_TESTS"] = True
    try:
        item = make_menu_item()
        codes = [client.post(f"/api/tables/T{i % 9 + 1}/items", json=_items(item)).status_code for i in range(12)]
        assert codes[:10] == [201] * 10 and 429 in codes[10:]
    finally:
        A.app.config["RATE_LIMIT_IN_TESTS"] = False


@pytest.mark.parametrize("body", [
    {"items": []}, {"items": "x"}, {"items": [{"item_id": "abc"}]}, {"items": [{"item_id": 1, "quantity": 0}]},
    {"items": [{"item_id": 1, "quantity": 51}]}, {"items": [{"item_id": 1, "quantity": "two"}]},
    {"items": [{"item_id": 1, "modifiers": "Large"}]}, {"items": [{"item_id": 1, "modifiers": ["Large"]}]},
    {"items": [{"item_id": 999999}]}, {"items": [{"item_id": 1}] * 41}, {},
])
def test_bad_order_bodies_are_400(client, make_menu_item, body):
    make_menu_item()
    assert client.post("/api/tables/T1/items", json=body).status_code == 400


def test_unknown_table_and_unavailable_item(client, make_menu_item):
    item = make_menu_item()
    assert client.post("/api/tables/T99/items", json=_items(item)).status_code == 400
    off = make_menu_item(name="Off", available=0)
    assert client.post("/api/tables/T1/items", json=_items(off)).status_code == 400


def test_client_supplied_price_is_ignored(client, auth, make_menu_item):
    item = make_menu_item(price=100)
    body = {"items": [{"item_id": item["id"], "quantity": 1, "unit_price": 1, "line_total": 1}]}
    order = client.post("/api/tables/T1/items", headers=auth("waiter"), json=body).get_json()
    assert order["items"][0]["unit_price"] == 100 and order["subtotal"] == 100


def test_modifiers_are_priced_from_the_menu(client, auth, make_menu_item):
    mods = [{"name": "Size", "type": "single", "required": True, "options": [{"label": "Regular", "delta": 0}, {"label": "Large", "delta": 30.5}]}]
    item = make_menu_item(price=120, modifiers=mods)
    miss = client.post("/api/tables/T1/items", headers=auth("waiter"), json=_items(item))
    assert miss.status_code == 400 and "Size" in miss.get_json()["message"]
    bad = client.post("/api/tables/T1/items", headers=auth("waiter"), json=_items(item, modifiers=[{"group": "Size", "option": "Huge"}]))
    assert bad.status_code == 400
    ok = client.post("/api/tables/T1/items", headers=auth("waiter"), json=_items(item, 2, modifiers=[{"group": "Size", "option": "Large"}]))
    line = ok.get_json()["items"][0]
    assert (line["unit_price"], line["line_total"]) == (150.5, 301.0)


def test_item_void_needs_a_reason_and_keeps_the_row(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    order = order_at("T1", item["id"], 2)
    row = order["items"][0]["id"]
    url = f"/api/orders/{order['id']}/items/{row}/void"
    assert client.post(url, headers=auth("waiter"), json={"reason": "x"}).status_code == 400
    res = client.post(url, headers=auth("waiter"), json={"reason": "Wrong item"})
    voided = res.get_json()
    assert voided["subtotal"] == 0 and voided["items"][0]["voided"] is True
    assert client.post(url, headers=auth("waiter"), json={"reason": "Wrong item"}).status_code == 409
    assert db_one("SELECT count(*) FROM order_items")[0] == 1  # still there for the audit trail
    assert db_one("SELECT count(*) FROM audit_log WHERE action='item.void'")[0] == 1


def test_order_void_rules(client, auth, make_menu_item, order_at):
    item = make_menu_item(price=100)
    open_order = order_at("T1", item["id"])
    url = f"/api/orders/{open_order['id']}/void"
    assert client.post(url, headers=auth("waiter"), json={"reason": "Walked out"}).status_code == 403
    assert client.post(url, headers=auth("cashier"), json={"reason": "ok"}).status_code == 400  # reason too short
    assert client.post(url, headers=auth("cashier"), json={"reason": "Walked out"}).get_json()["status"] == "cancelled"
    assert client.post(url, headers=auth("cashier"), json={"reason": "Walked out"}).status_code == 409
    assert client.get("/api/tables/T1/tab").get_json()["order"] is None

    paid = order_at("T2", item["id"])
    assert client.post("/api/tables/T2/pay", headers=auth("cashier"), json={"payment_method": "cash"}).get_json()["status"] == "paid"
    purl = f"/api/orders/{paid['id']}/void"
    assert client.post(purl, headers=auth("cashier"), json={"reason": "Customer refund"}).status_code == 403
    assert client.post(purl, headers=auth("owner"), json={"reason": "Customer refund"}).get_json()["status"] == "cancelled"


def test_orders_and_items_can_no_longer_be_deleted_or_force_set(client, auth):
    assert client.delete("/api/orders/1", headers=auth("owner")).status_code == 405
    assert client.patch("/api/orders/1/status", headers=auth("owner"), json={"status": "paid"}).status_code == 405
    assert client.patch("/api/orders/1/kitchen-status", headers=auth("owner"), json={"status": "served"}).status_code in (404, 405)


def test_takeaway_tokens_and_access(client, auth, make_menu_item):
    item = make_menu_item(price=50)
    assert client.post("/api/takeaway", json={}).status_code == 401
    a = client.post("/api/takeaway", headers=auth("waiter"), json={"customer": "Asha", **_items(item)})
    b = client.post("/api/takeaway", headers=auth("waiter"), json={})
    assert a.status_code == b.status_code == 201
    assert (a.get_json()["token_no"], b.get_json()["token_no"]) == (1, 2)
    assert a.get_json()["table_no"] == "TA-1" and a.get_json()["tickets"][0]["status"] == "new"
    # a customer can't open, or add to, a takeaway tab by guessing its label
    assert client.post("/api/tables/TA-1/items", json=_items(item)).status_code == 403
    assert client.get("/api/tables/TA-1/tab").status_code == 403
    add = client.post("/api/tables/TA-2/items", headers=auth("waiter"), json=_items(item, 3))
    assert add.status_code == 201 and add.get_json()["subtotal"] == 150
    assert client.post("/api/tables/TA-9/items", headers=auth("waiter"), json=_items(item)).status_code == 404
    pay = client.post("/api/tables/TA-2/pay", headers=auth("cashier"), json={"payment_method": "upi"})
    assert pay.get_json()["status"] == "paid"
    status = client.get("/api/tables/status", headers=auth("waiter")).get_json()
    assert [r["table_no"] for r in status if r["order_type"] == "takeaway"] == ["TA-1"]


def test_table_crud(client, auth, make_menu_item, order_at):
    o = auth("owner")
    assert client.post("/api/tables", headers=o, json={"table_no": "T1"}).status_code == 409
    for bad in ("", "TA-5", "has space", "waytoolongtable"):
        assert client.post("/api/tables", headers=o, json={"table_no": bad}).status_code == 400, bad
    assert client.post("/api/tables", headers=o, json={"table_no": "Patio-1", "server_name": "Ravi"}).status_code == 201
    assert "Patio-1" in [t["table_no"] for t in client.get("/api/tables").get_json()]
    assert client.put("/api/tables/Patio-1/server", headers=o, json={"server_name": "Meera"}).status_code == 200

    item = make_menu_item()
    order_at("Patio-1", item["id"])
    assert client.delete("/api/tables/Patio-1", headers=o).get_json()["error"] == "has_open_tab"
    client.post("/api/tables/Patio-1/pay", headers=auth("cashier"), json={"payment_method": "cash"})
    assert client.delete("/api/tables/Patio-1", headers=o).status_code == 200
    assert "Patio-1" not in [t["table_no"] for t in client.get("/api/tables").get_json()]
    assert client.get("/api/tables/Patio-1/tab").status_code == 400
    assert client.post("/api/tables", headers=o, json={"table_no": "Patio-1"}).status_code == 201  # soft-deactivated tables come back


def test_move_table(client, auth, make_menu_item, order_at):
    item = make_menu_item()
    a, b = order_at("T1", item["id"]), order_at("T2", item["id"])
    url = f"/api/orders/{a['id']}/move"
    assert client.post(url, headers=auth("waiter"), json={"to_table": "T2"}).get_json()["error"] == "table_occupied"
    assert client.post(url, headers=auth("waiter"), json={"to_table": "T77"}).status_code == 400
    assert client.post(url, headers=auth("waiter"), json={"to_table": "T5"}).get_json()["table_no"] == "T5"
    assert client.get("/api/tables/T1/tab").get_json()["order"] is None
    assert client.get("/api/tables/T5/tab").get_json()["order"]["id"] == a["id"]
    ta = client.post("/api/takeaway", headers=auth("waiter"), json={}).get_json()
    assert client.post(f"/api/orders/{ta['id']}/move", headers=auth("waiter"), json={"to_table": "T6"}).status_code == 400
    assert b["table_no"] == "T2"


def test_category_crud(client, owner_headers, make_menu_item):
    made = client.post("/api/categories", headers=owner_headers, json={"name": "Juices", "icon": "J"})
    cid = made.get_json()["id"]
    assert client.post("/api/categories", headers=owner_headers, json={"name": "Juices"}).status_code == 409
    assert client.put(f"/api/categories/{cid}", headers=owner_headers, json={"name": "Fresh Juices"}).get_json()["name"] == "Fresh Juices"
    item = client.post("/api/menu/items", headers=owner_headers, json={"category_id": cid, "name": "OJ", "price": 80}).get_json()
    assert client.delete(f"/api/categories/{cid}", headers=owner_headers).get_json()["error"] == "has_items"
    assert client.put(f"/api/menu/items/{item['id']}", headers=owner_headers, json={"category_id": 9999}).status_code == 400
    client.delete(f"/api/menu/items/{item['id']}", headers=owner_headers)
    assert client.delete(f"/api/categories/{cid}", headers=owner_headers).status_code == 200
    assert client.delete(f"/api/categories/{cid}", headers=owner_headers).status_code == 404


def test_menu_item_validation_and_history_protection(client, owner_headers, category, auth, order_at):
    base = {"category_id": category["id"], "name": "Latte", "price": 150}
    for bad in ({**base, "price": -1}, {**base, "price": "abc"}, {**base, "name": ""}, {**base, "category_id": 999},
                {**base, "modifiers": [{"name": "Size", "type": "bogus", "options": [{"label": "S"}]}]}):
        assert client.post("/api/menu/items", headers=owner_headers, json=bad).status_code == 400, bad
    item = client.post("/api/menu/items", headers=owner_headers, json=base).get_json()
    assert client.put(f"/api/menu/items/{item['id']}", headers=owner_headers, json={"price": 160}).get_json()["price"] == 160
    assert client.put("/api/menu/items/9999", headers=owner_headers, json={"price": 1}).status_code == 404
    order_at("T1", item["id"])
    gone = client.delete(f"/api/menu/items/{item['id']}", headers=owner_headers)
    assert (gone.status_code, gone.get_json()["error"]) == (409, "has_order_history")
    names = [i["name"] for c in client.get("/api/menu").get_json() for i in c["items"]]
    assert names == ["Latte"]  # public menu is cached but cleared on every edit
