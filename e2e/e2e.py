"""Browser end-to-end flow against the real backend (see server.py). Prints PASS/FAIL per check; exit code 1 on any FAIL.
Run it through e2e/run.sh."""
import json, os, re, sys, urllib.request
from playwright.sync_api import sync_playwright

BASE = os.getenv("E2E_BASE", "http://localhost:5055")
SHOTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots")  # screenshots to eyeball (git-ignored)
os.makedirs(SHOTS, exist_ok=True)
fails, passes = [], 0
console_errors = []


def check(name, cond, detail=""):
    global passes
    if cond:
        passes += 1
        print(f"  PASS {name}")
    else:
        fails.append(name)
        print(f"  FAIL {name} {detail}")


def api(method, path, body=None, token=None):
    req = urllib.request.Request(BASE + "/api" + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


FAKE_RZP = """
window.print = () => { window.__printed = (window.__printed || 0) + 1; };
window.Razorpay = class {
  constructor(o) { this.o = o; }
  open() { (async () => {
    const enc = new TextEncoder();
    const key = await crypto.subtle.importKey("raw", enc.encode("e2e_secret"), {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
    const pid = "pay_E2E" + Date.now();
    const sig = await crypto.subtle.sign("HMAC", key, enc.encode(this.o.order_id + "|" + pid));
    const hex = [...new Uint8Array(sig)].map(b => b.toString(16).padStart(2, "0")).join("");
    this.o.handler({razorpay_order_id: this.o.order_id, razorpay_payment_id: pid, razorpay_signature: hex});
  })(); }
};
"""


def new_page(browser, name, mobile=False):
    ctx = browser.new_context(viewport={"width": 390, "height": 844} if mobile else {"width": 1280, "height": 800},
                              has_touch=mobile, accept_downloads=True)
    ctx.route(re.compile(r"https://(fonts\.googleapis\.com|fonts\.gstatic\.com|checkout\.razorpay\.com)/.*"), lambda r: r.abort())
    ctx.add_init_script(FAKE_RZP)
    page = ctx.new_page()
    page.on("pageerror", lambda e: console_errors.append(f"[{name}] pageerror: {e}"))
    page.on("console", lambda m: m.type == "error" and "Failed to load resource" not in m.text and console_errors.append(f"[{name}] console: {m.text}"))
    page.set_default_timeout(8000)
    return page


def login(page, username, password):
    page.goto(BASE + "/#staff", wait_until="domcontentloaded")
    page.wait_for_selector("#loginUser", state="visible")
    page.fill("#loginUser", username)
    page.fill("#loginPass", password)
    page.click("#loginBtn")
    try:
        page.wait_for_selector("#appRoot", state="visible")
    except Exception:
        print(f"  login as {username} failed: loginError={page.inner_text('#loginError')!r} errors={console_errors}")
        shot(page, f"login_fail_{username}")
        raise


def shot(page, name):
    page.wait_for_timeout(350)  # let CSS transitions settle so the picture shows the real state
    page.screenshot(path=f"{SHOTS}/{name}.png")


def toasts(page):
    return " | ".join(page.locator(".toast").all_inner_texts())


def tick(page):
    page.evaluate("staffTick()")
    page.wait_for_timeout(400)


def main():
    # ── seed through the API ──────────────────────────────────────────────
    s, d = api("POST", "/login", {"username": "owner", "password": "ownerpass123"})
    assert s == 200, (s, d)
    owner_tok = d["token"]
    for u, role in (("cashier1", "cashier"), ("waiter1", "waiter")):
        s, d = api("POST", "/users", {"username": u, "display_name": u.title(), "password": "password123", "role": role}, owner_tok)
        assert s == 201, (s, d)
    s, d = api("PUT", "/settings", {"cafe_name": "Sunrise & Co.", "address": "12 MG Road, Pune", "phone": "9876543210",
                                    "gstin": "27ABCDE1234F1Z5", "fssai": "12345678901234", "tax_rate": 5}, owner_tok)
    assert s == 200, (s, d)
    s, menu = api("GET", "/menu")
    cat = menu[0]["id"]
    size = [{"name": "Size", "type": "single", "required": True, "options": [{"label": "Regular", "delta": 0}, {"label": "Large", "delta": 30}]}]
    for name, price, mods in (("Cappuccino", 120, size), ("Veg Sandwich", 100, None), ("Brownie", 80, None)):
        s, d = api("POST", "/menu/items", {"name": name, "price": price, "category_id": cat, "description": f"{name} desc", "image_key": "default", "modifiers": mods}, owner_tok)
        assert s == 201, (s, d)
    print("seeded: users, settings, 3 items")

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.getenv("CHROME") or None, args=["--no-sandbox"])

        # ── landing ───────────────────────────────────────────────────────
        print("landing")
        land = new_page(browser, "landing")
        land.goto(BASE + "/", wait_until="domcontentloaded")
        land.wait_for_selector("#landingScreen", state="visible")
        check("branding from /config on the landing page", "Sunrise" in land.inner_text("#landingLogo"))
        check("title uses cafe name", "Sunrise" in land.title(), land.title())
        shot(land, "01_landing")
        land.click("#pickStaff")
        land.wait_for_selector("#loginForm", state="visible")
        land.fill("#loginUser", "cashier1"); land.fill("#loginPass", "wrong-password"); land.click("#loginBtn")
        land.wait_for_selector("#loginError.show")
        check("wrong password shows an error, stays on login", land.is_visible("#loginForm"), land.inner_text("#loginError"))
        shot(land, "02_login_error")
        land.context.close()

        # ── customer places a round ───────────────────────────────────────
        print("customer")
        cust = new_page(browser, "customer", mobile=True)
        cust.goto(BASE + "/#customer/T1", wait_until="domcontentloaded")
        cust.wait_for_selector(".menu-card")
        check("locked table badge", "Table 1" in cust.inner_text("#tableLockedBadge"), cust.inner_text("#tableLockedBadge"))
        check("customer sees no staff tabs", cust.locator(".tab-btn").count() == 0)
        cust.click(".menu-card:has-text('Cappuccino')")
        cust.wait_for_selector("#customizeModal.open")
        cust.click(".mod-opt:has-text('Large')")
        cust.click("text=Add to order")
        cust.click(".menu-card:has-text('Veg Sandwich')")
        shot(cust, "03_customer_menu_cart")
        cust.click("#placeOrderBtn")
        cust.wait_for_selector(".toast")
        check("customer toast says waiting for staff", "waiting for staff" in toasts(cust), toasts(cust))
        cust.wait_for_selector("#placedBox .chip")
        chips = cust.locator("#placedBox .chip").all_inner_texts()
        check("both lines show Awaiting confirmation", [c.lower() for c in chips] == ["awaiting confirmation"] * 2, str(chips))
        check("customer sees no prices on placed box", "₹" not in cust.inner_text("#placedBox"))
        cust.evaluate("document.getElementById('orderPanel').classList.add('sheet-open')")
        shot(cust, "04_customer_placed")
        cust.evaluate("document.getElementById('orderPanel').classList.remove('sheet-open')")

        # ── waiter accepts ────────────────────────────────────────────────
        print("waiter")
        waiter = new_page(browser, "waiter")
        login(waiter, "waiter1", "password123")
        check("waiter tabs = Order, Kitchen, Requests", waiter.locator(".tab-btn").all_inner_texts() and
              [re.sub(r"\d+$", "", t.split()[-1]) for t in waiter.locator(".tab-btn").all_inner_texts()][:3] == ["Order", "Kitchen", "Requests"],
              str(waiter.locator(".tab-btn").all_inner_texts()))
        check("waiter has no reports/users tabs", waiter.locator(".tab-btn[data-view=reports]").count() == 0 and waiter.locator(".tab-btn[data-view=users]").count() == 0)
        tick(waiter)
        check("requests badge shows 1", waiter.inner_text("#requestsBadge") == "1", waiter.inner_text("#requestsBadge") if waiter.locator("#requestsBadge").count() else "missing")
        check("table chip shows 1 new", "1 new" in waiter.inner_text(".table-chip[data-table='T1']"))
        shot(waiter, "05_waiter_pos")
        waiter.click(".tab-btn[data-view=requests]")
        waiter.wait_for_selector("[data-act=approve]")
        check("pending ticket lists the items", "Cappuccino" in waiter.inner_text("#requestsContent") and "Veg Sandwich" in waiter.inner_text("#requestsContent"))
        shot(waiter, "06_requests")
        waiter.click("[data-act=approve]")
        waiter.wait_for_selector("text=Nothing waiting")
        check("accepted: requests empty", True)

        # ── kitchen advances the ticket ───────────────────────────────────
        print("kitchen")
        kit = new_page(browser, "kitchen")
        login(kit, "kitchen", "kitchenpass1")
        kit.wait_for_selector(".kitchen-card")
        check("kitchen lands on Kitchen only", kit.locator(".tab-btn").count() == 1 and kit.is_visible("#kitchenView"))
        check("kitchen ticket shows modifiers", "Large" in kit.inner_text(".kitchen-card"), kit.inner_text(".kitchen-card"))
        shot(kit, "07_kitchen")
        kit.click("[data-act=advance]"); kit.wait_for_selector(".kitchen-card.kstatus-preparing")
        cust.evaluate("refreshPlaced(true)"); cust.wait_for_timeout(500)
        check("customer sees Preparing", set(c.lower() for c in cust.locator("#placedBox .chip").all_inner_texts()) == {"preparing"}, str(cust.locator("#placedBox .chip").all_inner_texts()))
        kit.click("[data-act=advance]"); kit.wait_for_selector(".kitchen-card.kstatus-ready")
        kit.click("[data-act=kot]")
        check("print KOT calls window.print", kit.evaluate("window.__printed") == 1)
        check("KOT is in the print area", "KITCHEN ORDER" in kit.inner_html("#printArea") and "Cappuccino" in kit.inner_html("#printArea"))
        kit.click("[data-act=advance]"); kit.wait_for_selector("text=No open tickets")
        cust.evaluate("refreshPlaced(true)"); cust.wait_for_timeout(500)
        check("customer sees Served", set(c.lower() for c in cust.locator("#placedBox .chip").all_inner_texts()) == {"served"}, str(cust.locator("#placedBox .chip").all_inner_texts()))

        # ── second round (+ the customer asks for the bill) ───────────────
        print("round 2")
        cust.click(".menu-card:has-text('Brownie')")
        cust.click("#placeOrderBtn"); cust.wait_for_selector("#placedBox .chip.pending")
        cust.click("#payBillBtn"); cust.wait_for_selector("#billModal.open")
        bill = cust.inner_text("#billModalCard")
        check("customer bill: server totals, pending item flagged", "262.50" in bill and "waiting for staff" in bill, bill)
        check("customer bill: no cash/card/UPI buttons", cust.locator(".pay-method-btn").count() == 0)
        check("customer can pay online", cust.locator("[data-act=payOnline]").count() == 1 and cust.is_disabled("[data-act=payOnline]"))
        cust.click("[data-act=requestBill]"); cust.wait_for_selector("text=Staff has been told")
        shot(cust, "08_customer_bill")
        cust.click("[data-act=closeBill]")

        # ── cashier: accept round 2, part-pay cash, finish online ─────────
        print("cashier")
        cash = new_page(browser, "cashier")
        login(cash, "cashier1", "password123")
        tick(cash)
        check("strip shows the bill request", "bill asked" in cash.inner_text(".table-chip[data-table='T1']"))
        cash.click(".tab-btn[data-view=requests]"); cash.wait_for_selector("[data-act=approve]"); cash.click("[data-act=approve]")
        cash.wait_for_selector("text=Nothing waiting")
        cash.click(".tab-btn[data-view=pos]")
        cash.click(".table-chip[data-table='T1']")
        cash.wait_for_selector("#placedBox .pl-row")
        cash.click("#payBillBtn"); cash.wait_for_selector("#billModal.open .pay-method-btn")
        b = cash.inner_text("#billModalCard")
        check("cashier bill totals: 330.00 + GST = 346.50", "346.50" in b, b)   # 150 + 100 + 80 = 330, GST 16.50
        shot(cash, "09_cashier_bill")
        cash.click("[data-method=cash]")
        cash.fill("#payAmount", "100"); cash.fill("#cashGiven", "500")
        check("change helper", "Change due: ₹400.00" in cash.inner_text("#changeDue"), cash.inner_text("#changeDue"))
        cash.click("#addPayBtn"); cash.wait_for_selector(".bill-row.paid")
        check("part payment recorded, balance 246.50", "246.50" in cash.inner_text("#billModalCard") and "still due" in toasts(cash), toasts(cash))
        cash.click("[data-method=card]"); cash.fill("#payAmount", "46.50"); cash.fill("#payRef", "SLIP-77")
        cash.click("#addPayBtn"); cash.wait_for_function("document.querySelectorAll('#billModalCard .bill-row.paid').length === 2")
        check("split: two payments listed, 200.00 due", "200.00" in cash.inner_text("#billModalCard"))
        cash.click("[data-method=online]")
        check("online hides amount input", not cash.is_visible("#payAmount"))
        cash.click("#addPayBtn")
        cash.wait_for_selector("#receiptModal.open")
        rec = cash.inner_text("#receiptCard")
        check("receipt is a TAX INVOICE", "TAX INVOICE" in rec and "(provisional)" not in rec, rec)
        check("invoice number INV/26-27/00001", "INV/26-27/00001" in rec)
        check("CGST/SGST 2.5% each = 8.25", "CGST 2.5%" in rec and "SGST 2.5%" in rec and rec.count("8.25") == 2, rec)
        check("receipt shows GSTIN + FSSAI + address", "27ABCDE1234F1Z5" in rec and "12345678901234" in rec and "12 MG Road" in rec)
        check("receipt lists the three payments", all(x in rec for x in ("Cash", "Card (SLIP-77)", "Online")), rec)
        shot(cash, "10_receipt")
        cash.click("[data-act=printReceipt]")
        check("print area holds the receipt", "INV/26-27/00001" in cash.inner_html("#printArea"))
        cash.emulate_media(media="print")
        shot(cash, "11_print_media")
        check("print media hides the app", not cash.is_visible("#appRoot") and cash.is_visible("#printArea"))
        cash.emulate_media(media="screen")
        cash.click("[data-act=closeReceipt]")

        # ── customer sees the paid receipt ────────────────────────────────
        cust.evaluate("refreshPlaced(true)"); cust.wait_for_selector("#receiptModal.open")
        check("customer gets the tax invoice automatically", "TAX INVOICE" in cust.inner_text("#receiptCard"))
        cust.click("[data-act=closeReceipt]"); cust.wait_for_selector("#reviewModal.open")
        check("review offered after the receipt", True)
        cust.click("text=Skip")

        # ── waiter places an order, voids a line; cashier voids the bill ──
        print("voids")
        waiter.click(".tab-btn[data-view=pos]")
        waiter.click(".table-chip[data-table='T2']")
        waiter.click(".menu-card:has-text('Brownie')"); waiter.click(".menu-card:has-text('Veg Sandwich')")
        waiter.click("#placeOrderBtn"); waiter.wait_for_selector("#placedBox .pl-row")
        check("staff order goes straight to the kitchen (Confirmed)", set(c.lower() for c in waiter.locator("#placedBox .chip").all_inner_texts()) == {"confirmed"}, str(waiter.locator("#placedBox .chip").all_inner_texts()))
        check("waiter has no Void bill button", waiter.locator("[data-act=voidBill]").count() == 0)
        waiter.click("[data-act=voidItem] >> nth=0")
        waiter.fill("#dlg_reason", "ab"); waiter.click("#dialogCard [type=submit]")
        check("void reason needs 3+ chars", "at least 3" in waiter.inner_text("#dialogCard .dlg-err"), waiter.inner_text("#dialogCard"))
        waiter.fill("#dlg_reason", "customer changed mind"); waiter.click("#dialogCard [type=submit]")
        waiter.wait_for_selector("#placedBox .chip.voided")
        check("voided line flagged Removed", "removed" in waiter.inner_text("#placedBox").lower())
        waiter.click("#payBillBtn"); waiter.wait_for_selector("#billModal.open")
        check("waiter bill has no payment controls", waiter.locator(".pay-method-btn").count() == 0 and "cashier or owner" in waiter.inner_text("#billModalCard"))
        waiter.click("[data-act=closeBill]")
        waiter.click("[data-act=moveTable]"); waiter.wait_for_selector("#dlg_to_table")
        waiter.select_option("#dlg_to_table", "T3"); waiter.click("#dialogCard [type=submit]")
        waiter.wait_for_selector(".table-chip.active[data-table='T3']")
        check("tab moved to T3", True)
        cash.click(".tab-btn[data-view=pos]")
        cash.wait_for_selector(".table-chip[data-table='T3']")
        cash.evaluate("refreshTableStrip()"); cash.click(".table-chip[data-table='T3']"); cash.wait_for_selector("#placedBox [data-act=voidBill]")
        cash.click("[data-act=voidBill]"); cash.fill("#dlg_reason", "test void"); cash.click("#dialogCard [type=submit]")
        cash.wait_for_selector("text=Bill voided")
        check("cashier voided the bill", True)

        # ── takeaway ──────────────────────────────────────────────────────
        print("takeaway")
        cash.click("[data-act=takeaway]"); cash.fill("#dlg_customer", "Meera"); cash.click("#dialogCard [type=submit]")
        cash.wait_for_selector(".table-chip.takeaway.active")
        cash.click(".menu-card:has-text('Brownie')"); cash.click("#placeOrderBtn"); cash.wait_for_selector("#placedBox .pl-row")
        cash.click("#payBillBtn"); cash.wait_for_selector("#billModal.open .pay-method-btn")
        check("takeaway bill label", "Takeaway" in cash.inner_text("#billModalCard") and "Meera" in cash.inner_text("#billModalCard"))
        cash.click("#addPayBtn"); cash.wait_for_selector("#receiptModal.open")
        check("takeaway receipt has token + second invoice number", "Token 1" in cash.inner_text("#receiptCard") and "INV/26-27/00002" in cash.inner_text("#receiptCard"), cash.inner_text("#receiptCard"))
        cash.click("[data-act=closeReceipt]")

        # ── day close (cashier) ───────────────────────────────────────────
        print("day close")
        cash.click(".tab-btn[data-view=close]"); cash.wait_for_selector("#closeCounted")
        txt = cash.inner_text("#closeContent")
        check("day close summary: 2 paid bills, 1 void", "2 paid bills" in txt and "1 bill" in txt, txt[:400])
        cash.fill("#closeCounted", "150");
        check("expected/variance helper", "₹" in cash.inner_text("#closeExpected"))
        shot(cash, "12_day_close")

        # ── owner screens ────────────────────────────────────────────────
        print("owner")
        own = new_page(browser, "owner")
        login(own, "owner", "ownerpass123")
        check("owner has 11 tabs", own.locator(".tab-btn").count() == 11, str(own.locator(".tab-btn").count()))
        shot(own, "13_owner_pos")
        for view, needle in (("reports", "Revenue"), ("history", "Bill"), ("menu", "Categories"), ("tables", "Add table"),
                             ("settings", "GST rate"), ("users", "Add account"), ("audit", "Activity")):
            own.click(f".tab-btn[data-view={view}]")
            own.wait_for_function(f"document.getElementById('{view}View').classList.contains('active') && !document.querySelector('#{view}View .loader')")
            check(f"owner {view} view renders", needle.lower() in own.inner_text(f"#{view}View").lower(), own.inner_text(f"#{view}View")[:200])
            shot(own, f"14_owner_{view}")
        own.click(".tab-btn[data-view=reports]"); own.wait_for_selector("#reportsContent .stat-card")
        rep = own.inner_text("#reportsContent")
        check("report: By Payment Method lists cash/card/online", all(x in rep for x in ("Cash", "Card", "Online")), rep)
        check("report: voids counted", "voided" in rep.lower() and "1 bill" in rep.lower(), rep)
        own.click(".tab-btn[data-view=history]"); own.wait_for_selector("#historyContent tbody tr")
        h = own.inner_text("#historyContent")
        check("history: invoice numbers and a VOID pill", "INV/26-27/00001" in h and "VOID" in h, h)
        own.click(".tab-btn[data-view=settings]"); own.wait_for_selector("#set_cafe_name")
        own.fill("#set_tax_rate", "99"); own.click("[data-act=saveSettings]"); own.wait_for_selector("#settingsErr.show")
        check("settings: server validation shown inline", "tax_rate" in own.inner_text("#settingsErr") or "28" in own.inner_text("#settingsErr"), own.inner_text("#settingsErr"))
        own.fill("#set_tax_rate", "5"); own.fill("#set_thank_you", "Come again!"); own.click("[data-act=saveSettings]"); own.wait_for_selector("text=Settings saved")
        own.click(".tab-btn[data-view=tables]"); own.wait_for_selector("[data-act=addTable]")
        own.click("[data-act=addTable]"); own.fill("#dlg_table_no", "Patio-1"); own.fill("#dlg_server_name", "Asha"); own.click("#dialogCard [type=submit]")
        own.wait_for_selector("text=Patio-1 added")
        check("table added", "Patio-1" in own.inner_text("#tablesContent"))
        own.click(".tab-btn[data-view=users]"); own.wait_for_selector("[data-act=addUser]")
        own.click("[data-act=addUser]"); own.fill("#dlg_username", "bad name"); own.fill("#dlg_password", "password123"); own.click("#dialogCard [type=submit]")
        own.wait_for_selector("#dialogCard .dlg-err.show")
        check("add-user: server rejection shown in the dialog", own.is_visible("#dialogCard"), own.inner_text("#dialogCard"))
        own.fill("#dlg_username", "waiter2"); own.click("#dialogCard [type=submit]"); own.wait_for_selector("text=can now log in")
        check("user added", "waiter2" in own.inner_text("#usersContent"))
        own.click(".tab-btn[data-view=menu]"); own.wait_for_selector("[data-act=editItem]")
        own.click("[data-act=editItem] >> nth=0"); own.wait_for_selector("#addItemForm.open")
        own.fill("#newItemPrice", "125"); own.click("#saveNewItemBtn"); own.wait_for_selector("text=updated")
        check("menu item edited", "125.00" in own.inner_text("#mgmtTableWrap"))
        own.click("[data-act=addCat]"); own.fill("#dlg_name", "Specials"); own.click("#dialogCard [type=submit]"); own.wait_for_selector("text=Category saved")
        check("category added", "Specials" in own.inner_text("#categoriesWrap"))
        own.click(".tab-btn[data-view=audit]"); own.wait_for_selector("#auditContent tbody tr")
        a = own.inner_text("#auditContent")
        check("audit log has payment, void and settings entries", all(x in a for x in ("payment.add", "order.void", "settings.update", "user.create")), a[:300])
        own.click(".tab-btn[data-view=close]"); own.wait_for_selector("#closeCounted")
        own.fill("#closeCounted", "100"); own.click("[data-act=closeDay]"); own.wait_for_selector("#dialogCard [type=submit]"); own.click("#dialogCard [type=submit]")
        own.wait_for_selector("text=Closed by")
        cl = own.inner_text("#closeContent")
        check("day closed with a variance row", "-₹84.00" in cl and "GMT" not in cl, cl[-400:])
        tail = cl.upper().split("PAST CLOSES")[-1]
        check("past closes show a readable date", "20 DEC" in tail and "GMT" not in tail, tail[:200])
        shot(own, "15_owner_close_done")
        own.click("#pwBtn"); own.fill("#dlg_current_password", "ownerpass123"); own.fill("#dlg_new_password", "newownerpass1"); own.fill("#dlg_confirm", "newownerpass1")
        own.click("#dialogCard [type=submit]"); own.wait_for_selector("text=Password changed")
        check("password changed, session kept", own.is_visible("#appRoot"))
        own.reload(wait_until="domcontentloaded"); own.wait_for_selector("#appRoot", state="visible")
        check("reload resumes the staff session", own.locator(".tab-btn").count() == 11)
        own.click("#logoutBtn"); own.wait_for_selector("#landingScreen", state="visible")
        check("logout returns to landing and clears the token", own.evaluate("localStorage.getItem('bcToken')") is None)

        # ── offline banner ───────────────────────────────────────────────
        print("offline")
        cust.context.set_offline(True)
        cust.wait_for_timeout(300)
        check("offline banner appears", cust.is_visible("#offlineBanner"))
        cust.context.set_offline(False)
        cust.wait_for_timeout(300)
        check("offline banner clears", not cust.is_visible("#offlineBanner"))

        # ── revoked token ───────────────────────────────────────────────
        print("session revoke")
        s, users = api("GET", "/users", token=api("POST", "/login", {"username": "owner", "password": "newownerpass1"})[1]["token"])
        wid = next(u["id"] for u in users if u["username"] == "waiter1")
        api("PUT", f"/users/{wid}", {"active": False}, api("POST", "/login", {"username": "owner", "password": "newownerpass1"})[1]["token"])
        tick(waiter)
        waiter.wait_for_selector("#loginScreen", state="visible")
        check("disabled account is signed out on the next poll", "session ended" in waiter.inner_text("#loginError").lower(), waiter.inner_text("#loginError"))

        browser.close()

    print(f"\n{passes} passed, {len(fails)} failed")
    if fails:
        print("FAILED:", *fails, sep="\n  ")
    print("console/page errors:", len(console_errors))
    for e in console_errors[:15]:
        print("  ", e)
    sys.exit(1 if fails or console_errors else 0)


if __name__ == "__main__":
    main()
