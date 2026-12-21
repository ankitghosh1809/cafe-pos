"""Staff screens on a phone (390x844) and a tablet (820x1180): nothing may be wider than the screen. Runs after e2e.py (reuses its data)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import re
from e2e import api, check, console_errors, login, shot
from playwright.sync_api import sync_playwright

s, d = api("POST", "/login", {"username": "owner", "password": "newownerpass1"})
tok = d["token"]
_, users = api("GET", "/users", token=tok)
for u in users:
    if not u["active"]:
        api("PUT", f"/users/{u['id']}", {"active": True}, tok)

with sync_playwright() as p:
    b = p.chromium.launch(executable_path=os.getenv("CHROME") or None, args=["--no-sandbox"])
    for label, vp in (("phone", {"width": 390, "height": 844}), ("tablet", {"width": 820, "height": 1180})):
        ctx = b.new_context(viewport=vp, has_touch=True)
        ctx.route(re.compile(r"https://(fonts\.googleapis\.com|fonts\.gstatic\.com|checkout\.razorpay\.com)/.*"), lambda r: r.abort())
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: console_errors.append(f"[{label}] pageerror: {e}"))
        pg.on("console", lambda m: m.type == "error" and "Failed to load resource" not in m.text and console_errors.append(f"[{label}] console: {m.text}"))
        pg.set_default_timeout(8000)
        login(pg, "waiter1", "password123")
        shot(pg, f"m_{label}_1_pos")
        pg.click(".table-chip[data-table='T4']")
        pg.click(".menu-card:has-text('Veg Sandwich')")
        shot(pg, f"m_{label}_2_cart")
        pg.evaluate("document.getElementById('orderPanel').classList.remove('sheet-open')")
        pg.click(".tab-btn[data-view=kitchen]"); shot(pg, f"m_{label}_3_kitchen")
        pg.click(".tab-btn[data-view=requests]"); shot(pg, f"m_{label}_4_requests")
        ctx.close()
        ctx = b.new_context(viewport=vp, has_touch=True)
        ctx.route(re.compile(r"https://(fonts\.googleapis\.com|fonts\.gstatic\.com|checkout\.razorpay\.com)/.*"), lambda r: r.abort())
        pg = ctx.new_page()
        pg.set_default_timeout(8000)
        login(pg, "owner", "newownerpass1")
        shot(pg, f"m_{label}_5_owner_top")
        wide = lambda: pg.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        check(f"{label}: owner POS fits the screen width", wide() <= 1, f"overflow {wide()}px")
        pg.click(".tab-btn[data-view=history]"); pg.wait_for_selector("#historyContent tbody tr"); shot(pg, f"m_{label}_6_history")
        pg.click(".tab-btn[data-view=settings]"); pg.wait_for_selector("#set_cafe_name"); shot(pg, f"m_{label}_7_settings")
        for v in ("kitchen", "requests", "close", "reports", "history", "menu", "tables", "settings", "users", "audit"):
            pg.click(f".tab-btn[data-view={v}]"); pg.wait_for_timeout(700)
            check(f"{label}: owner {v} fits the screen width", wide() <= 1, f"overflow {wide()}px")
        ctx.close()
    b.close()
import e2e
print(f"\n{e2e.passes} passed, {len(e2e.fails)} failed")
print("console/page errors:", len(console_errors), *console_errors)
sys.exit(1 if e2e.fails or console_errors else 0)
