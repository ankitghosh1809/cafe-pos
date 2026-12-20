# ☕ Café POS
**Python · Flask · PostgreSQL · Vanilla JS**

A point-of-sale for a small café or restaurant: customers order from their phone at the table, the waiter accepts the order, the kitchen sees a live ticket queue, the cashier splits the bill across cash / card / UPI / Razorpay and prints a GST invoice on an 80 mm roll, and the owner closes the day with a cash count and sees the numbers.

It runs on one Flask process and one PostgreSQL database. Run it on a café computer with Docker (recommended), on any server, or on Vercel + Neon.

**Live demo (older build):** https://cafe-pos-lake.vercel.app

---

## Who can do what

Everyone logs in with a **username and password** (Staff → Login). Customers need no login — they open the table's link.

| | Customer | Waiter | Kitchen | Cashier | Owner |
|---|:-:|:-:|:-:|:-:|:-:|
| Order from a table link, pay online, ask for the bill | ✅ | | | | |
| Take orders for a table, takeaway tokens, accept / reject customer orders | | ✅ | | ✅ | ✅ |
| Move a table, void a single item (reason required) | | ✅ | | ✅ | ✅ |
| Kitchen board: new → preparing → ready → served | | ✅ | ✅ | ✅ | ✅ |
| Take cash / card / UPI payments | | | | ✅ | ✅ |
| Void a whole bill, close the day (cash count) | | | | ✅ | ✅ |
| Give discounts, reports, order history + CSV, menu, tables, settings, staff accounts, audit log | | | | | ✅ |

## How an order flows

1. **Customer** scans the table QR (a link like `https://your-café/#customer/T3`), picks items, taps **Place Order**.
2. The order shows up on the staff **Requests** tab (with a sound). A waiter or cashier **accepts** it — or rejects it with a reason. Waiters' own orders skip this step. (Turn the check off in Settings if you don't want it.)
3. The **Kitchen** tab shows each tap of *Place Order* as its own ticket ("round 2" for the second order on a table). Kitchen moves it New → Preparing → Ready → Served. Tickets can be printed on the kitchen printer.
4. The customer sees the status of each item on their phone, can order again, and taps **Request bill** or **Pay online**.
5. The cashier opens the table's **Bill & payment**, adds one or more payments (cash with change-due helper, card, UPI, Razorpay). When the payments cover the total, the bill closes, gets an invoice number (`INV/26-27/00001`, restarting every 1 April) and prints.
6. At closing time the cashier or owner opens **Day close**, counts the drawer, and the app records the variance.

Mistakes are **voided with a reason**, never deleted, so the books always reconcile. Every login, payment, void, discount and settings change is in the **audit log**.

## Highlights

- **Server-side money.** Prices, modifiers, discounts and GST are computed on the server only; a tampered request can't change what a customer pays.
- **GST invoices.** Enter your GSTIN, FSSAI number and rate in Settings → bills print as *TAX INVOICE* with the CGST/SGST split; without a GSTIN they print as *BILL*. Prices are entered **excluding** GST.
- **Split and partial payments**, each recorded in a payments ledger (who took it, when, UTR / card reference).
- **Online payments with Razorpay**, signature-verified on the server, plus a webhook so a bill still settles if the customer closes the page.
- **Reports by paid time** (so a bill opened at 11 pm and paid at 12:30 am counts on the day it was paid), top items, payment mix, order history with CSV export.
- **Works on phones, tablets and desktops**, installs as an app (PWA), shows a banner when the connection drops and blocks changes while offline instead of silently losing them.
- **Audited and revocable**: roles, 12-hour sessions, password change signs a user out everywhere, login attempts are rate-limited.

---

## Run it

### A. Docker on a café computer (recommended)

One machine in the café runs the app and the database; every phone and tablet on the same Wi-Fi opens `http://<that machine's IP>:5000`. No internet needed to take orders, no monthly hosting bill, and your data stays in the café.

```bash
cp .env.example .env        # then edit it: DB_PASSWORD, OWNER_PASSWORD, STAFF_PASSWORD, SECRET_KEY
docker compose up -d --build
```

Open `http://localhost:5000` on that computer and log in as **owner**. To update later: `git pull && docker compose up -d --build`. The database lives in a Docker volume, so it survives rebuilds — but see [Backups](#backups).

Plain `http://` on the Wi-Fi is fine for ordering and staff use. Installing the app to a home screen and the offline cache need HTTPS (or `localhost`); put Caddy / Cloudflare Tunnel / Tailscale in front if you want that.

### B. Without Docker

Needs Python 3.11+ and a PostgreSQL database (local, or a free [Neon](https://neon.tech) one).

```bash
cp .env.example .env        # fill in DATABASE_URL, OWNER_PASSWORD, STAFF_PASSWORD, SECRET_KEY
./start_mac_linux.sh        # or start_windows.bat
```

It serves the app and the API together on `http://localhost:5000` (`python backend/serve.py`, a production server — Flask's built-in one is only for development).

### C. Vercel + Neon (cloud)

`vercel.json` is set up for it: `/api/*` goes to the Flask function, everything else is served from `frontend/`. Add `DATABASE_URL`, `OWNER_PASSWORD`, `STAFF_PASSWORD`, `SECRET_KEY` (and the Razorpay keys) as environment variables and deploy.

Know the limits before using it for a real café:

- **Vercel's free Hobby plan is for non-commercial use only**; a business needs the Pro plan ([Vercel fair use](https://vercel.com/docs/limits/fair-use-guidelines)).
- **Neon's free plan suspends the database after 5 minutes without queries** (waking takes a few hundred milliseconds) and includes 100 compute-hours per month ([Neon scale to zero](https://neon.com/docs/introduction/scale-to-zero)). Staff screens refresh every 5 seconds while open, so during opening hours the database never sleeps — a café open 12 hours a day can burn through that allowance. Use a paid Neon plan, or option A.
- Rate limits are counted per server instance (in memory), so on serverless they're a best-effort guard rather than a hard one.

---

## First-day checklist

1. **Log in as `owner`** and open **Users**: set real passwords (the bootstrap `OWNER_PASSWORD` / `STAFF_PASSWORD` are only used to create the first two accounts), and add a login for each waiter and cashier.
2. **Settings**: café name, address, phone, **GSTIN**, FSSAI, SAC code and **GST rate**.
   **Not GST-registered, or on the composition scheme? Set the GST rate to 0** — the default is 5%, and you must not charge customers tax you can't collect.
   Whether the 5% applies before or after a discount is a tax-treatment question; confirm it with your accountant.
3. **Menu**: categories, items, sizes / add-ons. **Tables**: add, remove, name your tables, assign a waiter to each.
4. **Table QR codes**: Tables → *Copy ordering link* for each table → paste it into any QR-code generator → print and stick on the table. (A link with the table in it locks the customer to that table.)
5. **Rehearse** with test orders on every role. Then wipe them: `python scripts/reset_transactions.py` (or `docker compose exec app python /app/scripts/reset_transactions.py`). It deletes orders, payments, reports and the audit log, restarts invoice numbers at 00001, and keeps your menu, tables, settings and staff.
6. **Printer**: see [Printing](#printing). **Backups**: see [Backups](#backups) — set them up *before* the first real sale.

## Printing

Bills and kitchen tickets print through the browser, sized for an 80 mm thermal roll (`@page { size: 80mm auto }`).

1. Install the thermal printer's driver and make it the computer's default printer.
2. In the browser's print dialog choose that printer, paper size = the 80 mm roll, margins = none, and untick headers/footers.
3. To skip the dialog entirely, start Chrome with `--kiosk-printing` (bills then print straight to the default printer).

I could only test the print layout with browser print emulation, not on a physical printer — do a test print before opening.

## Online payments (Razorpay)

1. Get the key id and secret from the Razorpay dashboard (use **test mode** keys first) and set `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET`. The **Online** button appears once both are set.
2. Recommended: add a webhook in Razorpay → `https://YOUR-DOMAIN/api/razorpay/webhook`, event `payment.captured`, and put its secret in `RAZORPAY_WEBHOOK_SECRET`. Without it, a payment is only recorded if the customer's browser reports it back.
3. How it works: the server creates the Razorpay order for the bill's *current* balance; the browser opens Razorpay Checkout; the server verifies Razorpay's signature (and the amount) before recording anything. A forged request can't mark a bill paid, and a payment that arrives twice (browser + webhook) is only recorded once.

Razorpay needs a public HTTPS address, so online payment is for option C or a café server exposed through a tunnel. Cash / card / UPI work everywhere.

## Backups

Your sales history is in the database; **back it up**.

```bash
scripts/backup.sh                       # → backups/cafepos-20261220-030000.dump (keeps the newest 30)
scripts/restore.sh backups/cafepos-….dump
```

- Uses `DATABASE_URL` (needs `pg_dump` 16+ installed); with the Docker install it dumps from the database container instead.
- Run it every night: `0 3 * * * cd /path/to/cafe-pos && scripts/backup.sh >> backups/backup.log 2>&1` (cron; on Windows use Task Scheduler).
- **Copy the `backups/` folder off the machine** (USB drive, cloud folder). A backup on the same disk doesn't survive that disk.
- A backup you've never restored is a hope, not a backup: run `scripts/restore.sh` into a scratch database once, and again after major upgrades. `scripts/check_backup.sh` does this round trip automatically (CI runs it).
- Neon also keeps a short point-in-time history on its own, but that is not a substitute for your own copy.

Locked out? `python scripts/reset_password.py owner` (Docker: `docker compose exec app python /app/scripts/reset_password.py owner`).

---

## Configuration

Set in `.env` (see [.env.example](.env.example)) or the host's environment.

| Variable | Needed | What it does |
|---|---|---|
| `DATABASE_URL` | yes | Postgres connection string (Docker sets it for you) |
| `DB_PASSWORD` | Docker | Password for the bundled Postgres (letters and digits only) |
| `OWNER_PASSWORD`, `STAFF_PASSWORD` | first start | Create the `owner` and `kitchen` logins when there are no users. Not read again afterwards. |
| `SECRET_KEY` | recommended | Signs login sessions. Changing it signs everyone out. |
| `CAFE_TZ` | no | Time zone for "business day" (default `Asia/Kolkata`) |
| `SEED_DEMO` | no | `1` fills an *empty* database with a demo menu and sample sales |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | for Online | Enable Razorpay |
| `RAZORPAY_WEBHOOK_SECRET` | recommended with Razorpay | Verifies Razorpay's webhook |
| `TRUST_PROXY` | behind a proxy | `1` = trust `X-Forwarded-For` for rate limits. Only when your proxy overwrites that header; otherwise anyone can forge it. |
| `HOST`, `PORT`, `HOST_PORT`, `DB_POOL_MAX` | no | Bind address, port, Docker host port, DB pool size |

## Security notes

- Passwords are hashed; sessions are signed tokens that expire after 12 hours and die immediately when the password is changed or the account is disabled.
- Wrong passwords are throttled (8 per account / 30 per address per 15 minutes) and recorded in the audit log.
- Customers have no login. They can't change prices, take cash, or open anyone's receipt (receipts need the order's own token).
- User-supplied text is HTML-escaped everywhere it is displayed.
- Over the internet, always serve it over HTTPS. Change the bootstrap passwords on day one.

## Known limits

- One GST rate for the whole menu (no per-item rates or HSN codes); prices exclude GST.
- Table links aren't secret: anyone who knows another table's link could order for it. That's why customer orders wait for a waiter to accept them — keep that setting on.
- No inventory, loyalty, multi-branch, reservation or staff-attendance features.
- No bank / UPI reconciliation: UPI and card payments are recorded by the cashier.
- Screens refresh by polling (every 5 seconds for staff, 10 for customers), not websockets. Fine for a café on a LAN or server; wasteful on serverless.
- Printing goes through the browser, not a direct ESC/POS connection.
- The kitchen can't step a ticket backwards; ask a cashier to void and re-enter.

---

## Development

```
cafe-pos/
├── backend/            Flask app (app.py is the source of truth), serve.py, tests/
├── frontend/           index.html (the whole SPA), manifest, service worker, icons
├── api/                Vercel entry point; api/app.py is a COPY of backend/app.py (see below)
├── scripts/            backup / restore / reset tools, sync_backend.sh
├── e2e/                browser tests (Playwright)
├── Dockerfile, docker-compose.yml
├── schema.sql          reference copy of the schema (the app creates and upgrades its own tables)
└── vercel.json
```

**Tests**

```bash
# API tests — real Postgres, not mocks (the database name must contain "test": the suite wipes tables)
cd backend && DATABASE_URL=postgresql://postgres:postgres@localhost:5432/cafepos_test \
  OWNER_PASSWORD=testowner123 STAFF_PASSWORD=teststaff123 pytest

# Browser tests — customer → waiter → kitchen → cashier → receipts → day close → owner screens → phone layouts
pip install -r e2e/requirements.txt && playwright install chromium
ADMIN_URL=postgresql://postgres:postgres@localhost:5432 e2e/run.sh      # CHROME=/path/to/chrome to use your own browser

# Backup/restore round trip
ADMIN_URL=postgresql://postgres:postgres@localhost:5432 scripts/check_backup.sh
```

GitHub Actions runs the API tests, the backup round trip, a Docker build and the copy check on every push and pull request. The browser tests are not in CI; run them before releasing UI changes.

**Why `api/app.py` is a copy.** `vercel.json` uses Vercel's legacy `builds` config, which bundles only each builder's own output, so `api/index.py` can't import `../backend/app.py`. Edit `backend/app.py`, then run `./scripts/sync_backend.sh` (CI runs `--check` and fails if they differ).

**The database** is created and upgraded on startup (`init_db`), only ever *adding* tables and columns, so an older deployment keeps working against a newer database. Timestamps are stored as naive UTC; the café's business day comes from `CAFE_TZ`.

<details>
<summary><b>API reference</b> (all under <code>/api</code>; errors are <code>{"error": code, "message": text}</code>)</summary>

| Method | Path | Who |
|---|---|---|
| POST | `/login` | anyone (rate-limited) |
| GET / PUT | `/me`, `/me/password` | any staff |
| GET / POST / PUT | `/users`, `/users/<id>` | owner |
| GET | `/config`, `/menu`, `/tables`, `/health` | anyone |
| GET | `/tables/status` | owner, cashier, waiter |
| GET | `/tables/<t>/tab` | anyone (a table's open bill) |
| POST | `/tables/<t>/items` | anyone — one *Place Order* tap = one kitchen round |
| GET | `/tickets/pending` | owner, cashier, waiter |
| POST | `/tickets/<id>/approve`, `/tickets/<id>/reject` | owner, cashier, waiter |
| GET | `/kitchen/queue` | all staff |
| PATCH | `/tickets/<id>/status` | all staff |
| POST | `/orders/<id>/items/<row>/void` | owner, cashier, waiter (reason required) |
| POST | `/orders/<id>/void` | owner, cashier |
| POST | `/orders/<id>/move`, `/takeaway` | owner, cashier, waiter |
| GET | `/orders`, `/orders/<id>` | owner, cashier |
| GET | `/orders/<id>/receipt` | owner, cashier — or anyone holding the order's receipt token |
| POST | `/tables/<t>/request-bill` | anyone |
| POST | `/tables/<t>/pay` | `online`: anyone with a valid Razorpay signature; `cash` / `card` / `upi`: owner, cashier |
| POST | `/tables/<t>/create-payment-order` | anyone (Razorpay order for the current balance) |
| POST | `/razorpay/webhook` | Razorpay (HMAC-signed) |
| POST / GET | `/tables/<t>/discount-request`, `/tables/<t>/discount-status` | anyone |
| GET / POST | `/discount-requests`, `/discount-requests/<id>/resolve` | owner |
| POST / GET | `/reviews` | anyone / owner |
| POST / PUT / DELETE | `/menu/items[/<id>]`, `/categories[/<id>]` | owner |
| GET / PUT | `/settings` | owner |
| POST / PUT / DELETE | `/tables`, `/tables/<t>/server`, `/tables/<t>` | owner |
| GET | `/reports/sales`, `/reports/order-history[/export]` | owner |
| GET / POST | `/shifts/summary`, `/shifts/close` | owner, cashier |
| GET | `/shifts`, `/audit` | owner |

</details>

## Performance

Database connections are pooled (reused, with a retry if Neon dropped an idle one), queries are consolidated (the menu loads in one `JOIN`), the menu response is cached for 30 seconds (cleared on any menu edit), and reports cache their last result for 20 seconds. On Neon, use the **pooled** connection string (the host with `-pooler`).

## Author

Built as a portfolio project: a REST API with role-based access built from stdlib primitives, relational design with raw SQL and safe additive migrations, server-authoritative pricing and payment verification, a framework-free single-page front end, and automated API and browser tests with CI.
