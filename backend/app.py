import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import base64
import csv
import hashlib
import hmac
import io
import json
import logging
import random
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.errors
import psycopg2.extensions
import psycopg2.extras
import psycopg2.pool
from dotenv import load_dotenv
from flask import Flask, Response, g, jsonify, request, send_from_directory
from flask.json.provider import DefaultJSONProvider
from flask_cors import CORS
from psycopg2.extras import Json, execute_values
from werkzeug.security import check_password_hash, generate_password_hash

# Postgres NUMERIC columns (price, subtotal, tax, total, ...) come back from
# psycopg2 as decimal.Decimal by default. Flask's JSON encoder then renders
# those as *strings* (e.g. "3.50") to avoid float rounding in transit, which
# silently breaks arithmetic wherever a value read from the API flows back
# into a calculation (e.g. unit_price in a new order). Casting NUMERIC -> float
# at the driver level keeps every money field a real JSON number end-to-end.
# Money MATH is still done in Decimal (see _d/_q2/_paise below).
DEC2FLOAT = psycopg2.extensions.new_type(
    psycopg2.extensions.DECIMAL.values, "DEC2FLOAT",
    lambda value, curs: float(value) if value is not None else None,
)
psycopg2.extensions.register_type(DEC2FLOAT)

load_dotenv()


class _Json(DefaultJSONProvider):
    # Flask sends a plain date (business_date) as an HTTP-date; clients want YYYY-MM-DD. datetimes keep Flask's form.
    default = staticmethod(lambda o: o.isoformat() if type(o) is date else DefaultJSONProvider.default(o))


app = Flask(__name__)
app.json = _Json(app)
app.config["MAX_CONTENT_LENGTH"] = 1_000_000
CORS(app, resources={r"/api/*": {"origins": "*"}}, allow_headers=["Content-Type", "Authorization"])
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("brewco")

VALID_PAYMENT_METHODS = {"cash", "card", "upi", "online"}
TABLE_NUMBERS = [f"T{i}" for i in range(1, 11)]  # default list for first-time seeding only
KITCHEN_STATUSES = ["new", "preparing", "ready", "served"]
ROLES = ("owner", "cashier", "waiter", "kitchen")
STAFF_ROLES = ("owner", "cashier", "waiter")
FLOOR_ROLES = STAFF_ROLES + ("kitchen",)
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET")


# ══════════════════════════════════════════════════════════════════════════
# HELPERS — time, money, request parsing, errors
# ══════════════════════════════════════════════════════════════════════════
CAFE_TZ_NAME = os.getenv("CAFE_TZ", "Asia/Kolkata")
CAFE_TZ = ZoneInfo(CAFE_TZ_NAME)


def utcnow():
    """Every stored timestamp is naive UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def business_date(ts=None):
    """Calendar date of a naive-UTC instant in the café's time zone."""
    return (ts or utcnow()).replace(tzinfo=timezone.utc).astimezone(CAFE_TZ).date()


def day_bounds_utc(d):
    """[start, end) of a business date as naive UTC datetimes."""
    def edge(day):
        return datetime.combine(day, dtime.min, tzinfo=CAFE_TZ).astimezone(timezone.utc).replace(tzinfo=None)
    return edge(d), edge(d + timedelta(days=1))


_CENT = Decimal("0.01")

def _d(x):
    return x if isinstance(x, Decimal) else Decimal(str(x))

def _q2(x):
    return _d(x).quantize(_CENT, rounding=ROUND_HALF_UP)

def _paise(x):
    return int(_q2(x) * 100)


class ApiError(Exception):
    """Raised anywhere in a handler; the registered handler renders the JSON body."""
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def err(code, message, status=400):
    return jsonify({"error": code, "message": message}), status


def _json(optional=False):
    """Request body as a dict, else 400 invalid_json. optional=True lets a
    completely empty body through as {}."""
    data = request.get_json(silent=True)
    if data is None and optional and not request.get_data():
        return {}
    if not isinstance(data, dict):
        raise ApiError("invalid_json", "Send a JSON object in the request body.")
    return data


def _bad(name, what):
    raise ApiError(f"invalid_{name}", f"{name.replace('_', ' ')} must be {what}.")


def _int(v, name, lo=None, hi=None):
    if isinstance(v, bool):
        _bad(name, "a whole number")
    if isinstance(v, int):
        n = v
    elif isinstance(v, float) and v.is_integer():
        n = int(v)
    elif isinstance(v, str) and re.fullmatch(r"-?\d{1,18}", v.strip()):
        n = int(v.strip())
    else:
        _bad(name, "a whole number")
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        _bad(name, f"a whole number between {lo} and {hi}")
    return n


def _num(v, name, lo=None, hi=None):
    """Finite number -> Decimal (never float arithmetic on money)."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        _bad(name, "a number")
    try:
        n = Decimal(str(v).strip())
    except InvalidOperation:
        _bad(name, "a number")
    if not n.is_finite():
        _bad(name, "a number")
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        _bad(name, f"a number between {lo} and {hi}")
    return n


def _str(v, name, maxlen, required=True, minlen=0):
    if v is None:
        v = ""
    if not isinstance(v, str):
        _bad(name, "text")
    v = v.strip()
    if "\x00" in v:  # Postgres rejects NUL; would otherwise surface as a 500
        _bad(name, "plain text")
    if required and not v:
        raise ApiError(f"invalid_{name}", f"{name.replace('_', ' ')} is required.")
    if len(v) > maxlen or (v and len(v) < minlen):
        _bad(name, f"between {minlen} and {maxlen} characters")
    return v


# ══════════════════════════════════════════════════════════════════════════
# CONNECTION HANDLING — pooled, with stale-connection retry
# ══════════════════════════════════════════════════════════════════════════
# A small pool means requests reuse an already-open connection instead of
# paying a fresh network round trip + TLS handshake against a remote DB
# (Neon) for every statement.

def _db_url():
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise RuntimeError(
            "DATABASE_URL environment variable is not set. "
            "Add it in Vercel → Settings → Environment Variables."
        )
    return db_url

def _raw_connect():
    """A one-off, unpooled connection — used only for the schema/seed check
    in init_db()."""
    return psycopg2.connect(_db_url(), connect_timeout=8)

_pool = None
_pool_lock = threading.Lock()

def _get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    1, int(os.getenv("DB_POOL_MAX", "10")), dsn=_db_url(), connect_timeout=8,
                    keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
                )
    return _pool

class _Conn:
    """Borrow a pooled connection; always hand it back afterwards — unless
    it turned out to be dead (Neon can drop idle connections server-side),
    in which case discard it instead of returning a broken connection to
    the pool for the next request to trip over."""
    def __enter__(self):
        self.pool = _get_pool()
        self.conn = self.pool.getconn()
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None and isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
            try:
                self.pool.putconn(self.conn, close=True)
            except Exception:
                pass
            return False
        try:
            if exc_type:
                self.conn.rollback()
            else:
                self.conn.commit()
        except Exception:
            pass
        try:
            self.pool.putconn(self.conn)
        except Exception:
            pass
        return False


def _cur(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def query(sql, params=None, fetch=False, retries=1):
    """Run one statement on a pooled connection. Retries once (with a fresh
    connection) if the pooled one turned out to be stale. Returns all rows
    (fetch=True); else the first column of the first returned row, else the
    rowcount for statements that return no result set."""
    last_err = None
    for _ in range(retries + 1):
        try:
            with _Conn() as conn:
                cur = _cur(conn)
                cur.execute(sql, params or ())
                if fetch:
                    result = [dict(r) for r in cur.fetchall()]
                elif cur.description:
                    row = cur.fetchone()
                    result = list(row.values())[0] if row else cur.rowcount
                else:
                    result = cur.rowcount
                cur.close()
                return result
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            last_err = e
            continue
    raise last_err


def run(fn, retries=1):
    """Run fn(conn) on ONE checked-out pooled connection, in one transaction
    (commit on return, rollback on any exception). Never call query() from
    inside fn: it would check out a second connection."""
    last_err = None
    for _ in range(retries + 1):
        try:
            with _Conn() as conn:
                return fn(conn)
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            last_err = e
            continue
    raise last_err


# ══════════════════════════════════════════════════════════════════════════
# PUBLIC-WRITE PROTECTION
# ══════════════════════════════════════════════════════════════════════════
def client_ip():
    if os.getenv("VERCEL") or os.getenv("TRUST_PROXY") == "1":
        fwd = request.headers.get("X-Forwarded-For", "")
        if fwd.strip():
            return fwd.split(",")[0].strip()[:64]
    return (request.remote_addr or "unknown")[:64]


_rate_hits = {}
_rate_lock = threading.Lock()

def _rate_limited(key, limit, window_s):
    """True when `key` already made `limit` hits in the last `window_s` seconds
    (and records this hit otherwise).
    shortcut: per instance, upgrade to a DB/Redis counter if you scale to many instances."""
    if app.config.get("TESTING") and not app.config.get("RATE_LIMIT_IN_TESTS"):
        return False
    now = time.monotonic()
    with _rate_lock:
        if len(_rate_hits) > 5000:  # drop keys whose window has fully expired
            for k in [k for k, v in _rate_hits.items() if not v or now - v[-1] > 3600]:
                del _rate_hits[k]
        hits = [t for t in _rate_hits.get(key, []) if now - t < window_s]
        limited = len(hits) >= limit
        if not limited:
            hits.append(now)
        _rate_hits[key] = hits
        return limited


def _throttle(name, limit, window_s):
    if _rate_limited(f"{name}:{client_ip()}", limit, window_s):
        raise ApiError("rate_limited", "Too many requests. Please wait a moment and try again.", 429)


# ══════════════════════════════════════════════════════════════════════════
# AUTH — DB-backed accounts (owner / cashier / waiter / kitchen), HMAC bearer tokens
# ══════════════════════════════════════════════════════════════════════════
# Dependency-free (stdlib hmac/hashlib) rather than a JWT library for one signed
# field. The token only carries {uid, ver}; the role is read from the users row
# on every request, so deactivating a user or bumping token_version revokes
# their sessions immediately.
TOKEN_TTL = 12 * 3600


def _derive_secret_key():
    env_secret = os.getenv("SECRET_KEY")
    if env_secret:
        return env_secret
    # Never a public constant: derived from the DB credentials, which only this
    # deployment knows. Setting a dedicated SECRET_KEY is still recommended.
    basis = os.getenv("DATABASE_URL") or "brewco-unconfigured"
    return hashlib.sha256((basis + "::brewco-token-key-v2").encode()).hexdigest()

SECRET_KEY = _derive_secret_key()


def make_token(payload, max_age=TOKEN_TTL):
    body = dict(payload)
    body["_exp"] = int(time.time()) + max_age
    raw = json.dumps(body, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(raw).rstrip(b"=")
    sig = hmac.new(SECRET_KEY.encode(), b64, hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=")
    return (b64 + b"." + sig_b64).decode()


def verify_token(token):
    try:
        b64, sig_b64 = token.encode().split(b".")
        expected = hmac.new(SECRET_KEY.encode(), b64, hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected).rstrip(b"=")
        if not hmac.compare_digest(sig_b64, expected_b64):
            return None
        pad = b"=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(b64 + pad))
        if payload.get("_exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def _bearer_token():
    auth = request.headers.get("Authorization", "")
    return auth[7:].strip() if auth.startswith("Bearer ") else None


_USER_COLS = "id, username, display_name, role, active, created_at, last_login_at"


def current_user():
    """The logged-in user's row for this request (cached on g), else None."""
    if hasattr(g, "_user"):
        return g._user
    g._user = None
    token = _bearer_token()
    payload = verify_token(token) if token else None
    if payload and isinstance(payload.get("uid"), int):
        rows = query(f"SELECT {_USER_COLS}, token_version FROM users WHERE id=%s", (payload["uid"],), fetch=True)
        if rows and rows[0]["active"] and rows[0]["token_version"] == payload.get("ver"):
            g._user = rows[0]
    return g._user


def _user_json(u):
    return {k: u[k] for k in ("id", "username", "display_name", "role", "active", "created_at", "last_login_at")}


def roles_required(*roles):
    """401 when not logged in, 403 when logged in with the wrong role."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            u = current_user()
            if not u:
                raise ApiError("unauthorized", "Please log in.", 401)
            if u["role"] not in roles:
                raise ApiError("forbidden", "Your role can't do that.", 403)
            return fn(*args, **kwargs)
        return wrapper
    return deco


def is_staff():
    u = current_user()
    return bool(u and u["role"] in STAFF_ROLES)


def _actor():
    u = current_user()
    return u["username"] if u else None


def audit(action, entity=None, entity_id=None, detail=None, cur=None):
    """Append to audit_log; pass cur to join the caller's transaction."""
    u = current_user()
    args = (
        utcnow(), u["id"] if u else None, u["username"] if u else None, action, entity,
        None if entity_id is None else str(entity_id),
        None if detail is None else Json(detail, dumps=lambda o: json.dumps(o, default=str)),
        client_ip(),
    )
    sql = "INSERT INTO audit_log(at,user_id,username,action,entity,entity_id,detail,ip) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)"
    if cur is not None:
        cur.execute(sql, args)
    else:
        query(sql, args)


def _check_new_password(pw):
    if not isinstance(pw, str) or not 8 <= len(pw) <= 200:
        raise ApiError("weak_password", "Password must be 8–200 characters.")


def _login(username, password):
    username = username.strip().lower() if isinstance(username, str) else ""
    password = password if isinstance(password, str) else ""
    # Throttle per account (brute force) and, loosely, per IP: a whole café shares one IP,
    # so a tight per-IP cap would let one guest lock the staff out.
    fails = query(
        "SELECT COUNT(*) FILTER (WHERE detail->>'username' = %s) AS by_user, "
        "COUNT(*) FILTER (WHERE ip = %s) AS by_ip FROM audit_log WHERE action='login.fail' AND at >= %s",
        (username, client_ip(), utcnow() - timedelta(minutes=15)), fetch=True,
    )[0]
    if fails["by_user"] >= 8 or fails["by_ip"] >= 30:
        raise ApiError("too_many_attempts", "Too many attempts. Wait a few minutes and try again.", 429)
    rows = query("SELECT * FROM users WHERE username=%s", (username,), fetch=True)
    u = rows[0] if rows else None
    if not (u and u["active"] and len(password) <= 200 and check_password_hash(u["password_hash"], password)):
        if not u and not query("SELECT 1 FROM users LIMIT 1", fetch=True):
            raise ApiError("not_configured", "No accounts exist yet — set OWNER_PASSWORD on the server and restart it.", 500)
        audit("login.fail", "user", None, {"username": username})
        raise ApiError("invalid_credentials", "Incorrect username or password.", 401)
    query("UPDATE users SET last_login_at=%s WHERE id=%s", (utcnow(), u["id"]))
    g._user = u  # so the audit row names the user
    audit("login.ok", "user", u["id"])
    return jsonify({
        "token": make_token({"uid": u["id"], "ver": u["token_version"]}),
        "expires_in": TOKEN_TTL, "user": _user_json(u),
    })


@app.post("/api/login")
def login():
    d = _json()
    return _login(d.get("username"), d.get("password"))


# Compat for older frontends: the shared-password logins now map to the bootstrap accounts.
@app.post("/api/owner/login")
def owner_login():
    return _login("owner", _json().get("password"))


@app.post("/api/staff/login")
def staff_login():
    return _login("kitchen", _json().get("password"))


@app.get("/api/owner/verify")
@roles_required("owner")
def owner_verify():
    return jsonify({"ok": True})


@app.get("/api/me")
@roles_required(*FLOOR_ROLES)
def me():
    return jsonify({"user": _user_json(current_user())})


@app.put("/api/me/password")
@roles_required(*FLOOR_ROLES)
def change_password():
    d = _json()
    u = current_user()
    row = query("SELECT password_hash FROM users WHERE id=%s", (u["id"],), fetch=True)[0]
    current = d.get("current_password")
    if not (isinstance(current, str) and len(current) <= 200 and check_password_hash(row["password_hash"], current)):
        raise ApiError("wrong_password", "Current password is incorrect.")
    _check_new_password(d.get("new_password"))
    ver = query(
        "UPDATE users SET password_hash=%s, token_version=token_version+1 WHERE id=%s RETURNING token_version",
        (generate_password_hash(d["new_password"]), u["id"]),
    )
    audit("password.change", "user", u["id"])
    return jsonify({"ok": True, "token": make_token({"uid": u["id"], "ver": ver})})


USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,30}$")


@app.get("/api/users")
@roles_required("owner")
def list_users():
    return jsonify(query(f"SELECT {_USER_COLS} FROM users ORDER BY id", fetch=True))


@app.post("/api/users")
@roles_required("owner")
def create_user():
    d = _json()
    username = _str(d.get("username"), "username", 30).lower()
    if not USERNAME_RE.match(username):
        _bad("username", "3-30 characters of a-z, 0-9, dot, dash or underscore")
    role = d.get("role")
    if role not in ROLES:
        _bad("role", "one of " + ", ".join(ROLES))
    _check_new_password(d.get("password"))
    display = _str(d.get("display_name"), "display_name", 60, required=False) or username
    try:
        uid = query(
            "INSERT INTO users(username, display_name, password_hash, role, created_at) VALUES(%s,%s,%s,%s,%s) RETURNING id",
            (username, display, generate_password_hash(d["password"]), role, utcnow()),
        )
    except psycopg2.errors.UniqueViolation:
        raise ApiError("username_taken", "That username is already in use.", 409)
    audit("user.create", "user", uid, {"username": username, "role": role})
    return jsonify(query(f"SELECT {_USER_COLS} FROM users WHERE id=%s", (uid,), fetch=True)[0]), 201


@app.put("/api/users/<int:uid>")
@roles_required("owner")
def update_user(uid):
    d = _json()

    def _do(conn):
        cur = _cur(conn)
        cur.execute("SELECT * FROM users WHERE id=%s FOR UPDATE", (uid,))
        u = cur.fetchone()
        if not u:
            raise ApiError("not_found", "No such user.", 404)
        sets, args, revoke = [], [], False
        role, active = u["role"], u["active"]
        if "display_name" in d:
            sets.append("display_name=%s"); args.append(_str(d["display_name"], "display_name", 60))
        if "role" in d:
            if d["role"] not in ROLES:
                _bad("role", "one of " + ", ".join(ROLES))
            role = d["role"]; sets.append("role=%s"); args.append(role); revoke = True
        if "active" in d:
            active = bool(d["active"]); sets.append("active=%s"); args.append(active); revoke = True
        if "password" in d:
            _check_new_password(d["password"])
            sets.append("password_hash=%s"); args.append(generate_password_hash(d["password"])); revoke = True
        if not sets:
            raise ApiError("nothing_to_update", "Nothing to update.")
        if u["role"] == "owner" and u["active"] and not (role == "owner" and active):
            cur.execute("SELECT COUNT(*) AS n FROM users WHERE role='owner' AND active AND id<>%s", (uid,))
            if cur.fetchone()["n"] == 0:
                raise ApiError("last_owner", "There must be at least one active owner.", 409)
        if revoke:
            sets.append("token_version=token_version+1")
        cur.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=%s", (*args, uid))  # column names are fixed literals above
        audit("user.update", "user", uid, {k: ("changed" if k == "password" else v) for k, v in d.items()}, cur=cur)
        cur.execute(f"SELECT {_USER_COLS} FROM users WHERE id=%s", (uid,))
        return dict(cur.fetchone())

    return jsonify(run(_do))


def init_db():
    conn = _raw_connect()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id   SERIAL PRIMARY KEY,
            name VARCHAR(100) NOT NULL UNIQUE,
            icon VARCHAR(10) NOT NULL DEFAULT '☕'
        );

        CREATE TABLE IF NOT EXISTS menu_items (
            id          SERIAL PRIMARY KEY,
            category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE RESTRICT,
            name        VARCHAR(200) NOT NULL,
            description TEXT,
            price       NUMERIC(10,2) NOT NULL CHECK (price >= 0),
            available   SMALLINT NOT NULL DEFAULT 1,
            image_key   VARCHAR(40) NOT NULL DEFAULT 'default',
            modifiers   JSONB,
            created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_menu_category ON menu_items(category_id);

        CREATE TABLE IF NOT EXISTS orders (
            id             SERIAL PRIMARY KEY,
            table_no       VARCHAR(20),
            customer       VARCHAR(150),
            status         VARCHAR(20) NOT NULL DEFAULT 'open'
                           CHECK (status IN ('open','billed','paid','cancelled')),
            kitchen_status VARCHAR(20) NOT NULL DEFAULT 'new'
                           CHECK (kitchen_status IN ('new','preparing','ready','served')),
            subtotal       NUMERIC(10,2) NOT NULL DEFAULT 0.00,
            tax            NUMERIC(10,2) NOT NULL DEFAULT 0.00,
            discount       NUMERIC(10,2) NOT NULL DEFAULT 0.00,
            discount_percent NUMERIC(5,2) NOT NULL DEFAULT 0,
            total          NUMERIC(10,2) NOT NULL DEFAULT 0.00,
            payment_method VARCHAR(20),
            payment_ref    VARCHAR(120),
            razorpay_order_id VARCHAR(64),
            receipt_token  VARCHAR(64),
            placed_by      VARCHAR(10) NOT NULL DEFAULT 'customer',
            notes          TEXT,
            created_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            billed_at      TIMESTAMP,
            paid_at        TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
        CREATE INDEX IF NOT EXISTS idx_orders_date ON orders((created_at::date));
        CREATE INDEX IF NOT EXISTS idx_orders_table_status ON orders(table_no, status);
        -- NOTE: the one-open-order-per-table unique index is created further
        -- down, AFTER a dedup pass — see below. Don't add it here: on a
        -- database that already has duplicate open orders it would abort
        -- this entire statement batch before the dedup code ever runs.

        CREATE TABLE IF NOT EXISTS order_items (
            id         SERIAL PRIMARY KEY,
            order_id   INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            item_id    INTEGER NOT NULL REFERENCES menu_items(id) ON DELETE RESTRICT,
            quantity   INTEGER NOT NULL DEFAULT 1 CHECK (quantity > 0),
            unit_price NUMERIC(10,2) NOT NULL,
            line_total NUMERIC(10,2) NOT NULL,
            modifiers  JSONB
        );
        CREATE INDEX IF NOT EXISTS idx_oi_order ON order_items(order_id);

        CREATE TABLE IF NOT EXISTS table_servers (
            table_no    VARCHAR(10) PRIMARY KEY,
            server_name VARCHAR(100) NOT NULL DEFAULT 'Unassigned'
        );

        CREATE TABLE IF NOT EXISTS discount_requests (
            id               SERIAL PRIMARY KEY,
            table_no         VARCHAR(10) NOT NULL,
            order_id         INTEGER REFERENCES orders(id) ON DELETE CASCADE,
            requested_amount NUMERIC(10,2) NOT NULL,
            status           VARCHAR(20) NOT NULL DEFAULT 'pending'
                             CHECK (status IN ('pending','approved','denied','used')),
            discount_percent NUMERIC(5,2),
            created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_at      TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_discount_req_order ON discount_requests(order_id, status);

        CREATE TABLE IF NOT EXISTS reviews (
            id            SERIAL PRIMARY KEY,
            order_id      INTEGER REFERENCES orders(id) ON DELETE SET NULL,
            table_no      VARCHAR(10),
            server_name   VARCHAR(100),
            server_rating SMALLINT CHECK (server_rating BETWEEN 1 AND 5),
            cafe_rating   SMALLINT CHECK (cafe_rating BETWEEN 1 AND 5),
            comment       TEXT,
            created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.commit()

    # migrations for databases that already existed before this update
    cur.execute("""
        ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS image_key VARCHAR(40) NOT NULL DEFAULT 'default';
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(20);
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS placed_by VARCHAR(10) NOT NULL DEFAULT 'customer';
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS discount_percent NUMERIC(5,2) NOT NULL DEFAULT 0;
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_ref VARCHAR(120);
    """)
    conn.commit()

    # ── this update: kitchen workflow, item modifiers, receipt access token,
    #    Razorpay order binding, and a hard guarantee against duplicate tabs ──
    cur.execute("""
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS kitchen_status VARCHAR(20) NOT NULL DEFAULT 'new';
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS receipt_token VARCHAR(64);
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS razorpay_order_id VARCHAR(64);
        ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS modifiers JSONB;
        ALTER TABLE order_items ADD COLUMN IF NOT EXISTS modifiers JSONB;
    """)
    conn.commit()
    # CHECK constraints can't use ADD COLUMN IF NOT EXISTS syntax, so they're
    # added separately and guarded with a catalog lookup instead of IF NOT EXISTS
    cur.execute("""
        SELECT 1 FROM pg_constraint WHERE conname = 'orders_kitchen_status_check'
    """)
    if not cur.fetchone():
        cur.execute("""
            ALTER TABLE orders ADD CONSTRAINT orders_kitchen_status_check
            CHECK (kitchen_status IN ('new','preparing','ready','served'))
        """)
    conn.commit()
    # Partial unique index: at most one 'open' order per table at a time.
    # Closes a race where two near-simultaneous "Place Order" calls for a
    # table with no existing tab could otherwise both insert a fresh open
    # order, silently orphaning one of them (see README changelog).
    #
    # A database that's been live since before this fix may already HAVE
    # duplicate open orders sitting in it from that exact race — creating
    # the index would then fail outright. Fold every table down to its most
    # recent open order first (older duplicates -> 'cancelled', not deleted,
    # so they're still visible in order history) so the index can be added.
    cur.execute("""
        WITH ranked AS (
            SELECT id, ROW_NUMBER() OVER (PARTITION BY table_no ORDER BY created_at DESC) AS rn
            FROM orders WHERE status = 'open'
        )
        UPDATE orders SET status = 'cancelled'
        WHERE id IN (SELECT id FROM ranked WHERE rn > 1)
    """)
    conn.commit()
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_one_open_per_table
        ON orders(table_no) WHERE status = 'open';
    """)
    conn.commit()
    # Backfill receipt_token for any pre-existing rows so old orders (from
    # before this update) still resolve their own receipt link. Generated in
    # Python rather than SQL gen_random_bytes() so this doesn't depend on the
    # pgcrypto extension being enabled on every Postgres provider.
    cur.execute("SELECT id FROM orders WHERE receipt_token IS NULL")
    for (oid,) in cur.fetchall():
        cur.execute("UPDATE orders SET receipt_token=%s WHERE id=%s", (secrets.token_urlsafe(24), oid))
    conn.commit()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS table_servers (
            table_no    VARCHAR(10) PRIMARY KEY,
            server_name VARCHAR(100) NOT NULL DEFAULT 'Unassigned'
        );
        CREATE TABLE IF NOT EXISTS discount_requests (
            id               SERIAL PRIMARY KEY,
            table_no         VARCHAR(10) NOT NULL,
            order_id         INTEGER REFERENCES orders(id) ON DELETE CASCADE,
            requested_amount NUMERIC(10,2) NOT NULL,
            status           VARCHAR(20) NOT NULL DEFAULT 'pending'
                             CHECK (status IN ('pending','approved','denied','used')),
            discount_percent NUMERIC(5,2),
            created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_at      TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_discount_req_order ON discount_requests(order_id, status);
        CREATE TABLE IF NOT EXISTS reviews (
            id            SERIAL PRIMARY KEY,
            order_id      INTEGER REFERENCES orders(id) ON DELETE SET NULL,
            table_no      VARCHAR(10),
            server_name   VARCHAR(100),
            server_rating SMALLINT CHECK (server_rating BETWEEN 1 AND 5),
            cafe_rating   SMALLINT CHECK (cafe_rating BETWEEN 1 AND 5),
            comment       TEXT,
            created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_orders_table_status ON orders(table_no, status);
    """)
    conn.commit()

    # ── real-world-readiness update: accounts, settings, audit, kitchen tickets,
    #    payments ledger, invoices, day close. Expand-only: nothing is dropped or
    #    narrowed, so an older version of the app can keep running on this DB. ──
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id            SERIAL PRIMARY KEY,
            username      VARCHAR(30) NOT NULL UNIQUE,
            display_name  VARCHAR(60) NOT NULL,
            password_hash TEXT NOT NULL,
            role          VARCHAR(10) NOT NULL CHECK (role IN ('owner','cashier','waiter','kitchen')),
            active        BOOLEAN NOT NULL DEFAULT TRUE,
            token_version INTEGER NOT NULL DEFAULT 0,
            created_at    TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
            last_login_at TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS settings (
            key        VARCHAR(50) PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id        BIGSERIAL PRIMARY KEY,
            at        TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
            user_id   INTEGER,
            username  VARCHAR(30),
            action    VARCHAR(40) NOT NULL,
            entity    VARCHAR(30),
            entity_id VARCHAR(40),
            detail    JSONB,
            ip        VARCHAR(64)
        );
        CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at);
        CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action, at);

        CREATE TABLE IF NOT EXISTS kitchen_tickets (
            id         SERIAL PRIMARY KEY,
            order_id   INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            round_no   INTEGER NOT NULL,
            status     VARCHAR(10) NOT NULL DEFAULT 'new'
                       CHECK (status IN ('pending','new','preparing','ready','served','rejected')),
            placed_by  VARCHAR(10) NOT NULL DEFAULT 'customer',
            created_at TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
            updated_at TIMESTAMP,
            UNIQUE (order_id, round_no)
        );
        CREATE INDEX IF NOT EXISTS idx_tickets_status ON kitchen_tickets(status);

        CREATE TABLE IF NOT EXISTS payments (
            id                  SERIAL PRIMARY KEY,
            order_id            INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            method              VARCHAR(10) NOT NULL CHECK (method IN ('cash','card','upi','online')),
            amount              NUMERIC(10,2) NOT NULL CHECK (amount > 0),
            ref                 VARCHAR(120),
            razorpay_payment_id VARCHAR(64) UNIQUE,
            created_by          VARCHAR(30),
            created_at          TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc')
        );
        CREATE INDEX IF NOT EXISTS idx_payments_order ON payments(order_id);
        CREATE INDEX IF NOT EXISTS idx_payments_created ON payments(created_at);

        CREATE TABLE IF NOT EXISTS payment_attempts (
            razorpay_order_id VARCHAR(64) PRIMARY KEY,
            order_id          INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            amount_paise      INTEGER NOT NULL,
            created_at        TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc')
        );
        CREATE TABLE IF NOT EXISTS invoice_counters (
            fy      VARCHAR(7) PRIMARY KEY,
            last_no INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS day_closes (
            id            SERIAL PRIMARY KEY,
            business_date DATE NOT NULL UNIQUE,
            opening_float NUMERIC(10,2) NOT NULL DEFAULT 0,
            cash_collected NUMERIC(10,2) NOT NULL,
            expected_cash NUMERIC(10,2) NOT NULL,
            counted_cash  NUMERIC(10,2) NOT NULL,
            variance      NUMERIC(10,2) NOT NULL,
            totals        JSONB,
            note          TEXT,
            closed_by     VARCHAR(30),
            closed_at     TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc')
        );

        ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(10) NOT NULL DEFAULT 'dine_in'
            CHECK (order_type IN ('dine_in','takeaway'));
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_no INTEGER;
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS business_date DATE;
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS invoice_no VARCHAR(32);
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS taxable_value NUMERIC(10,2) NOT NULL DEFAULT 0;
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS bill_requested_at TIMESTAMP;
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS void_reason TEXT;
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS voided_at TIMESTAMP;
        ALTER TABLE orders ADD COLUMN IF NOT EXISTS voided_by VARCHAR(30);
        ALTER TABLE order_items ADD COLUMN IF NOT EXISTS ticket_id INTEGER REFERENCES kitchen_tickets(id) ON DELETE SET NULL;
        ALTER TABLE order_items ADD COLUMN IF NOT EXISTS voided_at TIMESTAMP;
        ALTER TABLE order_items ADD COLUMN IF NOT EXISTS void_reason TEXT;
        ALTER TABLE order_items ADD COLUMN IF NOT EXISTS voided_by VARCHAR(30);
        ALTER TABLE table_servers ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE;
        ALTER TABLE table_servers ADD COLUMN IF NOT EXISTS sort_order INTEGER NOT NULL DEFAULT 0;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_invoice_no ON orders(invoice_no) WHERE invoice_no IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_takeaway_token ON orders(business_date, token_no) WHERE token_no IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_orders_paid_at ON orders(paid_at) WHERE status = 'paid';
        CREATE INDEX IF NOT EXISTS idx_oi_ticket ON order_items(ticket_id);

        -- DB defaults agree with the app's naive-UTC convention
        ALTER TABLE menu_items ALTER COLUMN created_at SET DEFAULT (now() AT TIME ZONE 'utc');
        ALTER TABLE orders ALTER COLUMN created_at SET DEFAULT (now() AT TIME ZONE 'utc');
        ALTER TABLE discount_requests ALTER COLUMN created_at SET DEFAULT (now() AT TIME ZONE 'utc');
        ALTER TABLE reviews ALTER COLUMN created_at SET DEFAULT (now() AT TIME ZONE 'utc');
    """)
    conn.commit()

    # Backfills (idempotent). Open tabs get one kitchen ticket; paid orders get a payment row
    # so per-method reports cover history; taxable_value for pre-existing rows.
    cur.execute("""
        WITH new_t AS (
            INSERT INTO kitchen_tickets(order_id, round_no, status, placed_by, created_at)
            SELECT o.id, 1, o.kitchen_status, CASE WHEN o.placed_by = 'owner' THEN 'staff' ELSE 'customer' END, o.created_at
            FROM orders o
            WHERE o.status = 'open'
              AND EXISTS (SELECT 1 FROM order_items oi WHERE oi.order_id = o.id)
              AND NOT EXISTS (SELECT 1 FROM kitchen_tickets t WHERE t.order_id = o.id)
            RETURNING id, order_id
        )
        UPDATE order_items oi SET ticket_id = new_t.id FROM new_t WHERE oi.order_id = new_t.order_id;

        INSERT INTO payments(order_id, method, amount, ref, created_by, created_at)
        SELECT o.id,
               CASE WHEN o.payment_method IN ('cash','card','upi','online') THEN o.payment_method ELSE 'cash' END,
               o.total, o.payment_ref, 'migration', COALESCE(o.paid_at, o.created_at)
        FROM orders o
        WHERE o.status = 'paid' AND o.total > 0
          AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.order_id = o.id);

        UPDATE orders SET taxable_value = subtotal - discount WHERE taxable_value = 0 AND subtotal > 0;
    """)
    conn.commit()

    _seed_reference_data(cur)
    # One-time: an owner who later deletes every category must not get the defaults (or demo data) back on a restart.
    cur.execute("SELECT 1 FROM settings WHERE key = 'categories_seeded'")
    if not cur.fetchone():
        cur.execute("SELECT COUNT(*) FROM categories")
        if cur.fetchone()[0] == 0:
            cat_ids = _seed_categories(cur)
            if os.getenv("SEED_DEMO", "").lower() in ("1", "true", "yes"):
                _seed_demo(cur, cat_ids)
        cur.execute("INSERT INTO settings(key, value) VALUES('categories_seeded', '1') ON CONFLICT DO NOTHING")
    conn.commit()

    cur.close()
    conn.close()


# ══════════════════════════════════════════════════════════════════════════
# SEED DATA — a real café starts empty; SEED_DEMO=1 adds a demo menu + history
# ══════════════════════════════════════════════════════════════════════════
SETTING_DEFAULTS = {
    "cafe_name": "Brew & Co.", "address": "", "phone": "", "gstin": "", "fssai": "",
    "sac_code": "9963", "tax_rate": "5", "invoice_prefix": "INV",
    "thank_you": "Thank you for visiting! See you soon",
    "customer_orders_need_approval": "true",
}


def _seed_reference_data(cur):
    """Idempotent (plain cursor): default tables once, missing setting defaults,
    and bootstrap accounts from OWNER_PASSWORD / STAFF_PASSWORD when there are none."""
    cur.execute("SELECT 1 FROM settings WHERE key = 'tables_seeded'")
    if not cur.fetchone():
        execute_values(
            cur, "INSERT INTO table_servers(table_no, server_name, sort_order) VALUES %s ON CONFLICT (table_no) DO NOTHING",
            [(t, "Unassigned", i) for i, t in enumerate(TABLE_NUMBERS)],
        )
        cur.execute("INSERT INTO settings(key, value) VALUES('tables_seeded', '1') ON CONFLICT DO NOTHING")
    execute_values(cur, "INSERT INTO settings(key, value) VALUES %s ON CONFLICT (key) DO NOTHING",
                   list(SETTING_DEFAULTS.items()))
    cur.execute("SELECT COUNT(*) FROM users")
    if cur.fetchone()[0] == 0:
        made = 0
        for username, role, display, env in (("owner", "owner", "Owner", "OWNER_PASSWORD"),
                                             ("kitchen", "kitchen", "Kitchen", "STAFF_PASSWORD")):
            pw = os.getenv(env)
            if pw:
                cur.execute(
                    "INSERT INTO users(username, display_name, password_hash, role, created_at) VALUES(%s,%s,%s,%s,%s)",
                    (username, display, generate_password_hash(pw), role, utcnow()),
                )
                made += 1
        if not made:
            logger.warning("No user accounts exist and OWNER_PASSWORD is not set: nobody can log in.")


def _seed_categories(cur):
    cat_ids = []
    for name, icon in (("Hot Beverages", "☕"), ("Cold Beverages", "🧋"), ("Snacks", "🥐"),
                       ("Meals", "🍽️"), ("Desserts", "🍰")):
        cur.execute("INSERT INTO categories(name,icon) VALUES(%s,%s) RETURNING id", (name, icon))
        cat_ids.append(cur.fetchone()[0])
    return cat_ids


def _seed_demo(cur, cat_ids):
    # Modifier groups reused across several items below. Prices throughout
    # this seed list are realistic INR figures for an urban Indian café —
    # an earlier version of this data used USD-style price points (e.g.
    # espresso at "2.50") displayed with a rupee symbol, which read as
    # unrealistically cheap the moment anyone actually demoed the app.
    SIZE_SM = [{"name": "Size", "type": "single", "required": True, "options": [
        {"label": "Regular", "delta": 0}, {"label": "Large", "delta": 40},
    ]}]
    SIZE_MD = [{"name": "Size", "type": "single", "required": True, "options": [
        {"label": "Regular", "delta": 0}, {"label": "Large", "delta": 30},
    ]}]
    COFFEE_ADDONS = [{"name": "Add-ons", "type": "multi", "required": False, "options": [
        {"label": "Extra Shot", "delta": 40}, {"label": "Oat Milk", "delta": 30},
    ]}]
    SPICE_LEVEL = [{"name": "Spice Level", "type": "single", "required": False, "options": [
        {"label": "Mild", "delta": 0}, {"label": "Medium", "delta": 0}, {"label": "Spicy", "delta": 0},
    ]}]

    # (category_index, name, description, price, image_key, modifiers)
    items = [
        (0, "Espresso", "Rich single-shot espresso", 90, "espresso", SIZE_SM + COFFEE_ADDONS),
        (0, "Cappuccino", "Espresso with steamed milk foam", 140, "cappuccino", SIZE_MD + COFFEE_ADDONS),
        (0, "Flat White", "Double ristretto with velvety micro-foam", 160, "cappuccino", SIZE_MD + COFFEE_ADDONS),
        (0, "Chai Latte", "Spiced tea with steamed milk", 150, "chai", SIZE_MD),
        (0, "Masala Chai", "Bold Assam tea, whole spices, jaggery", 70, "chai", None),
        (0, "Filter Coffee", "South Indian decoction coffee, frothed milk", 90, "filter-coffee", None),
        (0, "Americano", "Espresso lengthened with hot water", 110, "espresso", SIZE_SM + COFFEE_ADDONS),
        (0, "Hot Chocolate", "Belgian cocoa, steamed milk, marshmallow", 150, "hot-chocolate", SIZE_MD),

        (1, "Cold Brew", "12-hour slow-extracted cold brew", 170, "cold-brew", SIZE_MD),
        (1, "Iced Caramel Latte", "Espresso, milk, caramel over ice", 190, "iced-latte", SIZE_MD + COFFEE_ADDONS),
        (1, "Mango Smoothie", "Fresh mango blended with yogurt", 180, "fruit-shake", None),
        (1, "Sparkling Lemonade", "House-made with fresh zest", 130, "lemonade", None),
        (1, "Cold Coffee", "Blended coffee, milk, ice, chocolate shavings", 160, "iced-latte", SIZE_MD),
        (1, "Masala Lassi", "Spiced yogurt cooler, roasted cumin", 120, "lassi", None),
        (1, "Fresh Lime Soda", "Sweet or salted, made to order", 90, "lemonade", None),
        (1, "Chocolate Milkshake", "Belgian cocoa ice cream, malt, whipped cream", 190, "fruit-shake", None),

        (2, "Butter Croissant", "Flaky, all-butter French croissant", 110, "croissant", None),
        (2, "Avocado Toast", "Smashed avo on sourdough with sea salt", 260, "toast", None),
        (2, "Club Sandwich", "Triple-decker with chicken & bacon", 240, "sandwich", None),
        (2, "Cheese Scone", "Warm cheddar scone with butter", 100, "scone", None),
        (2, "Samosa (2 pcs)", "Crisp pastry, spiced potato & pea filling", 60, "samosa", None),
        (2, "Veg Puff", "Flaky puff pastry, curried vegetables", 50, "samosa", None),
        (2, "French Fries", "Crisp-fried, tossed in peri-peri salt", 140, "fries", SPICE_LEVEL),
        (2, "Loaded Nachos", "Corn chips, cheese sauce, salsa, jalapenos", 220, "nachos", SPICE_LEVEL),
        (2, "Vada Pav", "Spiced potato fritter, soft bun, chutneys", 40, "bun-snack", None),

        (3, "Eggs Benedict", "Poached eggs, ham, hollandaise on muffin", 320, "eggs-benedict", None),
        (3, "Granola Bowl", "House granola, Greek yogurt, seasonal fruit", 260, "granola-bowl", None),
        (3, "Pasta Primavera", "Penne with garden vegetables, olive oil", 340, "pasta", None),
        (3, "Margherita Pizza", "Wood-fired, San Marzano tomato, fresh basil", 320, "pizza", None),
        (3, "Veg Fried Rice", "Wok-tossed rice, garden vegetables, soy", 220, "asian-bowl", SPICE_LEVEL),
        (3, "Paneer Tikka Wrap", "Grilled paneer, mint chutney, onion, tortilla", 210, "wrap", None),
        (3, "Chicken Burger", "Grilled patty, lettuce, cheese, house sauce", 240, "burger", None),
        (3, "Masala Maggi", "Instant noodles, tomato masala, vegetables", 130, "asian-bowl", SPICE_LEVEL),

        (4, "Tiramisu", "Classic Italian layered dessert", 220, "tiramisu", None),
        (4, "Chocolate Brownie", "Fudgy brownie, served warm with cream", 170, "brownie", None),
        (4, "Cheesecake Slice", "New York-style, berry compote", 200, "cheesecake", None),
        (4, "Gulab Jamun (2 pcs)", "Warm milk-solid dumplings, cardamom syrup", 80, "gulab-jamun", None),
        (4, "Chocolate Lava Cake", "Molten centre, vanilla ice cream", 210, "lava-cake", None),
        (4, "Vanilla Ice Cream", "Two scoops, choice of topping", 110, "ice-cream", None),
        (4, "Red Velvet Cupcake", "Cream cheese frosting", 140, "cupcake", None),
    ]
    item_rows = []
    for cat_idx, name, desc, price, image_key, modifiers in items:
        cur.execute(
            "INSERT INTO menu_items(category_id,name,description,price,image_key,modifiers) "
            "VALUES(%s,%s,%s,%s,%s,%s) RETURNING id",
            (cat_ids[cat_idx], name, desc, price, image_key, Json(modifiers) if modifiers else None),
        )
        item_rows.append((cur.fetchone()[0], price))

    # 30 days of demo history at café-local business hours (stored as naive UTC)
    today = business_date()
    for d in range(30, 0, -1):
        day = today - timedelta(days=d)
        for _ in range(random.randint(15, 35)):
            local = datetime.combine(day, dtime(random.randint(8, 20), random.randint(0, 59)), tzinfo=CAFE_TZ)
            ts = local.astimezone(timezone.utc).replace(tzinfo=None)
            lines = [(iid, price, random.randint(1, 3))
                     for iid, price in random.sample(item_rows, min(random.randint(1, 5), len(item_rows)))]
            subtotal = sum(_d(p) * q for _, p, q in lines)
            tax = _q2(subtotal * Decimal("0.05"))
            cur.execute(
                "INSERT INTO orders(table_no,status,created_at,billed_at,paid_at,subtotal,tax,taxable_value,total,"
                "payment_method,placed_by,kitchen_status) VALUES(%s,'paid',%s,%s,%s,%s,%s,%s,%s,%s,%s,'served') RETURNING id",
                (f"T{random.randint(1, 10)}", ts, ts, ts, subtotal, tax, subtotal, subtotal + tax,
                 method := random.choice(["cash", "card", "upi"]), "staff" if random.random() < 0.12 else "customer"),
            )
            oid = cur.fetchone()[0]
            execute_values(cur, "INSERT INTO order_items(order_id,item_id,quantity,unit_price,line_total) VALUES %s",
                           [(oid, iid, q, p, _q2(_d(p) * q)) for iid, p, q in lines])
            cur.execute("INSERT INTO payments(order_id,method,amount,created_by,created_at) VALUES(%s,%s,%s,'demo',%s)",
                        (oid, method, subtotal + tax, ts))

    for t, name in zip(TABLE_NUMBERS, ["Rahul", "Priya", "Aman", "Sneha", "Vikram", "Ananya", "Karan", "Divya", "Rohan", "Meera"]):
        cur.execute("UPDATE table_servers SET server_name=%s WHERE table_no=%s", (name, t))
    for table_no, server_name, sr, cr, comment in [
        ("T2", "Priya", 5, 5, "Priya was super attentive, and the cold brew was excellent!"),
        ("T5", "Vikram", 4, 4, "Good coffee, service was a little slow during rush hour."),
        ("T1", "Rahul", 5, 4, "Loved the ambience, will be back."),
    ]:
        cur.execute(
            "INSERT INTO reviews(table_no, server_name, server_rating, cafe_rating, comment) VALUES(%s,%s,%s,%s,%s)",
            (table_no, server_name, sr, cr, comment),
        )


_init = {"ok": False, "at": -1e9}


def _try_init():
    _init["at"] = time.monotonic()
    try:
        init_db()
        _init["ok"] = True
    except Exception:
        logger.exception("[startup] init_db failed; will retry on a later request")


_try_init()


# ══════════════════════════════════════════════════════════════════════════
# ERRORS, STARTUP GUARD, SETTINGS
# ══════════════════════════════════════════════════════════════════════════
@app.errorhandler(ApiError)
def handle_api_error(e):
    return jsonify({"error": e.code, "message": e.message}), e.status


@app.errorhandler(Exception)
def handle_uncaught_error(e):
    code = getattr(e, "code", 500)
    if not isinstance(code, int):
        code = 500
    if code >= 500:
        # Real error (with traceback) is logged server-side only: echoing str(e) back would
        # leak schema/constraint details for free.
        logger.exception("Unhandled error on %s %s", request.method, request.path)
        return jsonify({"error": "server_error", "message": "Something went wrong on our end. Please try again."}), code
    message = getattr(e, "description", None) or str(e)
    return jsonify({"error": getattr(e, "name", "error").lower().replace(" ", "_"), "message": message}), code


@app.before_request
def _ensure_schema():
    # A DB that was asleep (Neon) when the process started would otherwise leave the app
    # without tables until the next cold start.
    if not _init["ok"] and request.path != "/api/health" and time.monotonic() - _init["at"] > 10:
        _try_init()


def get_settings(cur=None):
    """Settings with defaults applied. Pass a RealDict cursor to stay on its connection."""
    if cur is None:
        rows = query("SELECT key, value FROM settings", fetch=True)
    else:
        cur.execute("SELECT key, value FROM settings")
        rows = cur.fetchall()
    s = dict(SETTING_DEFAULTS)
    s.update({r["key"]: r["value"] for r in rows})
    s["tax_rate"] = _d(s["tax_rate"])
    s["customer_orders_need_approval"] = s["customer_orders_need_approval"] == "true"
    return s


# ══════════════════════════════════════════════════════════════════════════
# MENU  (browsing is public — both portals need it; edits are owner-only)
# ══════════════════════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════════════════════
# MENU  (browsing is public — both portals need it; edits are owner-only)
# ══════════════════════════════════════════════════════════════════════════
_menu_cache = {"data": None, "ts": 0.0}
MENU_CACHE_TTL = 30  # seconds — menus change rarely; skip the DB on repeat loads

def _menu_cache_get():
    if _menu_cache["data"] is not None and (time.time() - _menu_cache["ts"]) < MENU_CACHE_TTL:
        return _menu_cache["data"]
    return None

def _menu_cache_set(data):
    _menu_cache["data"] = data
    _menu_cache["ts"] = time.time()

def _menu_cache_clear():
    _menu_cache["data"] = None


@app.get("/api/menu")
def get_menu():
    cached = _menu_cache_get()
    if cached is not None:
        return jsonify(cached)

    # ONE query (categories LEFT JOIN items) instead of 1 + N — this used to
    # be 6 separate connections/queries for the default 5-category menu.
    rows = query(
        "SELECT c.id AS cat_id, c.name AS cat_name, c.icon AS cat_icon, "
        "mi.id AS item_id, mi.category_id, mi.name, mi.description, mi.price, "
        "mi.available, mi.image_key, mi.modifiers, mi.created_at "
        "FROM categories c LEFT JOIN menu_items mi ON mi.category_id = c.id "
        "ORDER BY c.id, mi.name",
        fetch=True,
    )
    by_cat, order = {}, []
    for r in rows:
        cid = r["cat_id"]
        if cid not in by_cat:
            by_cat[cid] = {"id": cid, "name": r["cat_name"], "icon": r["cat_icon"] or "", "items": []}
            order.append(cid)
        if r["item_id"] is not None:
            by_cat[cid]["items"].append({
                "id": r["item_id"], "category_id": r["category_id"], "name": r["name"],
                "description": r["description"], "price": r["price"], "available": r["available"],
                "image_key": r["image_key"] or "default", "modifiers": r["modifiers"] or [],
                "created_at": r["created_at"],
            })
    result = [by_cat[cid] for cid in order]
    _menu_cache_set(result)
    return jsonify(result)


def _validate_modifier_defs(modifiers):
    """Structural check on owner-authored modifier definitions (size,
    add-ons, etc.) — not a security boundary (owner is already trusted),
    just guards against malformed data breaking _resolve_requested_items
    later when a customer tries to order that item."""
    if modifiers is None:
        return
    if not isinstance(modifiers, list):
        raise ValueError("modifiers must be a list of option groups")
    seen_names = set()
    for grp in modifiers:
        if not isinstance(grp, dict) or not grp.get("name") or "options" not in grp:
            raise ValueError("each modifier group needs a name and options")
        if grp["name"] in seen_names:
            raise ValueError(f'duplicate modifier group "{grp["name"]}"')
        seen_names.add(grp["name"])
        if grp.get("type") not in ("single", "multi"):
            raise ValueError('modifier group "type" must be "single" or "multi"')
        if not isinstance(grp["options"], list) or not grp["options"]:
            raise ValueError(f'"{grp["name"]}" needs at least one option')
        seen_labels = set()
        for o in grp["options"]:
            if not isinstance(o, dict) or not o.get("label"):
                raise ValueError(f'each option in "{grp["name"]}" needs a label')
            if o["label"] in seen_labels:
                raise ValueError(f'duplicate option "{o["label"]}" in "{grp["name"]}"')
            seen_labels.add(o["label"])
            try:
                float(o.get("delta", 0))
            except (TypeError, ValueError):
                raise ValueError(f'"{o["label"]}" has a non-numeric price delta')


# ══════════════════════════════════════════════════════════════════════════
# ORDERS
# ══════════════════════════════════════════════════════════════════════════
def _resolve_requested_items(requested_items):
    """SECURITY — this is the one function every order-item write goes
    through. The client may say WHICH item and WHICH modifier options it
    wants; it can never say what any of that costs. Every price used below
    comes from menu_items in the database, looked up by item_id, never from
    the request body. (An earlier version trusted a client-supplied
    unit_price here, which meant anyone could pay whatever they wanted for
    anything by editing the request in dev tools — see README changelog.)

    Raises ValueError (caller turns this into a 400) for anything invalid:
    unknown item, unavailable item, bad quantity, or a modifier group/option
    that doesn't actually exist on that item.
    """
    if not requested_items:
        raise ValueError("No items to add")
    try:
        item_ids = list({int(it["item_id"]) for it in requested_items})
    except (KeyError, TypeError, ValueError):
        raise ValueError("Each item needs a valid item_id")

    rows = query(
        "SELECT id, name, price, available, modifiers FROM menu_items WHERE id = ANY(%s)",
        (item_ids,), fetch=True,
    )
    menu_by_id = {r["id"]: r for r in rows}

    resolved = []
    for it in requested_items:
        item_id = int(it["item_id"])
        try:
            qty = int(it.get("quantity", 1))
        except (TypeError, ValueError):
            raise ValueError("Quantity must be a whole number")
        if not 1 <= qty <= 50:
            raise ValueError("Quantity must be between 1 and 50")

        menu_item = menu_by_id.get(item_id)
        if not menu_item:
            raise ValueError(f"Menu item {item_id} does not exist")
        if not menu_item["available"]:
            raise ValueError(f'"{menu_item["name"]}" is currently unavailable')

        base_price = _d(menu_item["price"])
        modifier_defs = menu_item["modifiers"] or []
        selected = it.get("modifiers") or []
        if not isinstance(selected, list) or not all(isinstance(s, dict) for s in selected):
            raise ValueError("Invalid modifier selection")
        resolved_mods, delta_total = [], Decimal(0)
        for sel in selected:
            group_name, option_label = sel.get("group"), sel.get("option")
            group_def = next((g for g in modifier_defs if g["name"] == group_name), None)
            if not group_def:
                raise ValueError(f'"{group_name}" is not a valid option on "{menu_item["name"]}"')
            option_def = next((o for o in group_def["options"] if o["label"] == option_label), None)
            if not option_def:
                raise ValueError(f'"{option_label}" is not a valid choice for "{group_name}"')
            delta = _q2(_d(option_def.get("delta", 0)))
            delta_total += delta
            resolved_mods.append({"group": group_name, "option": option_label, "delta": float(delta)})

        for grp in modifier_defs:
            if grp.get("required") and not any(m["group"] == grp["name"] for m in resolved_mods):
                raise ValueError(f'Please choose a {grp["name"]} for "{menu_item["name"]}"')

        unit_price = _q2(base_price + delta_total)
        resolved.append({
            "item_id": item_id, "quantity": qty, "unit_price": unit_price,
            "line_total": _q2(unit_price * qty),
            "modifiers": Json(resolved_mods) if resolved_mods else None,
        })
    return resolved


def _resolve_items(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 40 or not all(isinstance(i, dict) for i in items):
        raise ApiError("invalid_items", "Add between 1 and 40 items.")
    try:
        return _resolve_requested_items(items)
    except ValueError as ve:
        raise ApiError("invalid_items", str(ve))


TABLE_SORT = "sort_order, LENGTH(table_no), table_no"


def _check_table(table_no):
    """'dine_in' for an active table; 'takeaway' for a TA- token (staff only)."""
    if table_no.upper().startswith("TA-"):
        if not is_staff():
            raise ApiError("staff_only", "Takeaway orders are staff-only.", 403)
        return "takeaway"
    if not query("SELECT 1 FROM table_servers WHERE table_no=%s AND active", (table_no,), fetch=True):
        raise ApiError("invalid_table", "Unknown table.")
    return "dine_in"


def _get_open_order(table_no):
    rows = query(
        "SELECT * FROM orders WHERE table_no=%s AND status='open' ORDER BY created_at DESC LIMIT 1",
        (table_no,), fetch=True,
    )
    return rows[0] if rows else None


def _get_open_order_on_cursor(cur, table_no):
    cur.execute(
        "SELECT * FROM orders WHERE table_no=%s AND status='open' ORDER BY created_at DESC LIMIT 1",
        (table_no,),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def _paid_total(cur, order_id):
    cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM payments WHERE order_id=%s", (order_id,))
    return _d(cur.fetchone()["s"])


def _recalc_order_totals_on_cursor(cur, order_id):
    """Single source of truth for an order's money. Counted lines = not voided and not
    awaiting/denied approval. Tax is charged on the DISCOUNTED value."""
    cur.execute(
        "SELECT COALESCE(SUM(oi.line_total),0) AS s FROM order_items oi "
        "LEFT JOIN kitchen_tickets t ON t.id = oi.ticket_id "
        "WHERE oi.order_id=%s AND oi.voided_at IS NULL AND (t.id IS NULL OR t.status NOT IN ('pending','rejected'))",
        (order_id,),
    )
    subtotal = _q2(cur.fetchone()["s"])
    cur.execute(
        "SELECT discount_percent FROM discount_requests WHERE order_id=%s AND status='approved' "
        "ORDER BY resolved_at DESC LIMIT 1", (order_id,),
    )
    row = cur.fetchone()
    pct = _d(row["discount_percent"]) if row else Decimal(0)
    discount = _q2(subtotal * pct / 100)
    taxable = subtotal - discount
    tax = _q2(taxable * get_settings(cur)["tax_rate"] / 100)
    total = taxable + tax
    cur.execute(
        "UPDATE orders SET subtotal=%s, tax=%s, discount=%s, discount_percent=%s, taxable_value=%s, total=%s WHERE id=%s",
        (subtotal, tax, discount, pct, taxable, total, order_id),
    )
    return subtotal, tax, discount, total


def _recalc_and_guard(cur, order_id):
    """Recalculate, but refuse a change that would leave the bill below what was already paid
    (there is no refund flow). Raising rolls the whole transaction back."""
    _, _, _, total = _recalc_order_totals_on_cursor(cur, order_id)
    if _paise(total) < _paise(_paid_total(cur, order_id)):
        raise ApiError("already_paid_more", "That would take the bill below what has already been paid.", 409)


def _sync_order_kitchen_status(cur, order_id):
    cur.execute("SELECT DISTINCT status FROM kitchen_tickets WHERE order_id=%s", (order_id,))
    seen = {r["status"] for r in cur.fetchall()}
    # only rounds awaiting approval reads as 'new'; nothing left to cook reads 'served'
    ks = next((s for s in ("new", "preparing", "ready") if s in seen), "new" if seen == {"pending"} else "served")
    cur.execute("UPDATE orders SET kitchen_status=%s WHERE id=%s", (ks, order_id))


def _cancel_if_empty(cur, order_id):
    """A bill whose every round was declined has nothing on it: close it so the table frees up."""
    cur.execute("SELECT 1 FROM kitchen_tickets WHERE order_id=%s AND status <> 'rejected' LIMIT 1", (order_id,))
    if cur.fetchone():
        return
    cur.execute("SELECT 1 FROM payments WHERE order_id=%s LIMIT 1", (order_id,))
    if not cur.fetchone():
        cur.execute("UPDATE orders SET status='cancelled', void_reason='All items declined', voided_at=%s, voided_by=%s WHERE id=%s",
                    (utcnow(), _actor(), order_id))


def _order_json_on_cursor(cur, order_id):
    """OrderJSON (see DESIGN §4.5). Lists every line, flagged; money fields count only live lines."""
    cur.execute("SELECT * FROM orders WHERE id=%s", (order_id,))
    o = cur.fetchone()
    if not o:
        return None
    o = dict(o)
    for internal in ("razorpay_order_id", "business_date"):
        o.pop(internal, None)
    cur.execute(
        "SELECT oi.id, oi.order_id, oi.item_id, mi.name, mi.description, oi.quantity, oi.unit_price, oi.line_total, "
        "oi.modifiers, oi.ticket_id, t.round_no, t.status AS ticket_status, (oi.voided_at IS NOT NULL) AS voided, oi.void_reason "
        "FROM order_items oi JOIN menu_items mi ON mi.id = oi.item_id LEFT JOIN kitchen_tickets t ON t.id = oi.ticket_id "
        "WHERE oi.order_id=%s ORDER BY oi.id", (order_id,),
    )
    o["items"] = [dict(r) for r in cur.fetchall()]
    cur.execute(
        "SELECT t.id, t.round_no, t.status, t.placed_by, t.created_at, "
        "COUNT(oi.id) FILTER (WHERE oi.voided_at IS NULL) AS item_count "
        "FROM kitchen_tickets t LEFT JOIN order_items oi ON oi.ticket_id = t.id WHERE t.order_id=%s "
        "GROUP BY t.id ORDER BY t.round_no", (order_id,),
    )
    o["tickets"] = [dict(r) for r in cur.fetchall()]
    cur.execute("SELECT id, method, amount, ref, created_at, created_by FROM payments WHERE order_id=%s ORDER BY id", (order_id,))
    o["payments"] = [dict(r) for r in cur.fetchall()]
    if not is_staff():
        for p in o["payments"]:
            p.pop("created_by", None); p.pop("ref", None)
    paid, total = _d(sum(_d(p["amount"]) for p in o["payments"])), _d(o["total"])
    o["paid_total"] = float(paid)
    o["balance_due"] = float(max(Decimal(0), total - paid))
    o["overpaid"] = float(max(Decimal(0), paid - total))
    return o


def _fetch_order(order_id):
    return run(lambda conn: _order_json_on_cursor(_cur(conn), order_id))


def _lock_order(cur, order_id):
    cur.execute("SELECT * FROM orders WHERE id=%s FOR UPDATE", (order_id,))
    o = cur.fetchone()
    if not o:
        raise ApiError("not_found", "Order not found.", 404)
    return dict(o)


def _tickets(cur, where, params=()):
    """Kitchen tickets (with their live items) matching a fixed WHERE fragment."""
    cur.execute(
        "SELECT t.id, t.order_id, o.table_no, o.order_type, o.token_no, o.customer, t.round_no, t.status, "
        "t.placed_by, t.created_at, t.updated_at FROM kitchen_tickets t JOIN orders o ON o.id = t.order_id "
        f"WHERE {where} ORDER BY t.created_at, t.id", params,
    )
    tickets = [dict(r) for r in cur.fetchall()]
    if tickets:
        cur.execute(
            "SELECT oi.ticket_id, oi.id, oi.item_id, mi.name, oi.quantity, oi.unit_price, oi.line_total, oi.modifiers "
            "FROM order_items oi JOIN menu_items mi ON mi.id = oi.item_id "
            "WHERE oi.ticket_id = ANY(%s) AND oi.voided_at IS NULL ORDER BY oi.id", ([t["id"] for t in tickets],),
        )
        by_ticket = {}
        for r in cur.fetchall():
            by_ticket.setdefault(r["ticket_id"], []).append({k: v for k, v in r.items() if k != "ticket_id"})
        for t in tickets:
            t["items"] = by_ticket.get(t["id"], [])
    return tickets


def _add_round(cur, order_id, resolved, status, placed_by):
    """One 'Place Order' tap = one kitchen ticket (a round) holding its lines."""
    cur.execute("SELECT COALESCE(MAX(round_no),0)+1 AS n FROM kitchen_tickets WHERE order_id=%s", (order_id,))
    round_no = cur.fetchone()["n"]
    cur.execute(
        "INSERT INTO kitchen_tickets(order_id, round_no, status, placed_by, created_at) VALUES(%s,%s,%s,%s,%s) RETURNING id",
        (order_id, round_no, status, placed_by, utcnow()),
    )
    tid = cur.fetchone()["id"]
    execute_values(
        cur, "INSERT INTO order_items(order_id,item_id,quantity,unit_price,line_total,modifiers,ticket_id) VALUES %s",
        [(order_id, r["item_id"], r["quantity"], r["unit_price"], r["line_total"], r["modifiers"], tid) for r in resolved],
    )
    _recalc_order_totals_on_cursor(cur, order_id)
    _sync_order_kitchen_status(cur, order_id)
    return tid


# ── tables ───────────────────────────────────────────────────────────────
@app.get("/api/tables")
def list_tables():
    return jsonify(query(f"SELECT table_no, server_name FROM table_servers WHERE active ORDER BY {TABLE_SORT}", fetch=True))


@app.get("/api/tables/status")
@roles_required(*STAFF_ROLES)
def tables_status():
    tables = query(f"SELECT table_no, server_name FROM table_servers WHERE active ORDER BY {TABLE_SORT}", fetch=True)
    opens = query(
        "SELECT o.id, o.table_no, o.order_type, o.token_no, o.customer, o.subtotal, o.total, o.created_at, "
        "o.kitchen_status, o.bill_requested_at, "
        "COALESCE((SELECT SUM(p.amount) FROM payments p WHERE p.order_id = o.id),0) AS paid_total, "
        "(SELECT COUNT(*) FROM kitchen_tickets t WHERE t.order_id = o.id AND t.status = 'pending') AS pending_approval "
        "FROM orders o WHERE o.status='open' ORDER BY o.created_at", fetch=True,
    )
    open_map = {o["table_no"]: o for o in opens}

    def row(table_no, server_name, o):
        paid = _d(o["paid_total"]) if o else Decimal(0)
        return {
            "table_no": table_no, "order_type": o["order_type"] if o else "dine_in",
            "token_no": o["token_no"] if o else None, "server_name": server_name,
            "has_open_tab": o is not None, "order_id": o["id"] if o else None,
            "customer": o["customer"] if o else None,
            "subtotal": o["subtotal"] if o else 0, "total": o["total"] if o else 0,
            "paid_total": float(paid), "balance_due": float(max(Decimal(0), _d(o["total"]) - paid)) if o else 0,
            "since": o["created_at"] if o else None, "kitchen_status": o["kitchen_status"] if o else None,
            "pending_approval": o["pending_approval"] if o else 0, "bill_requested": bool(o and o["bill_requested_at"]),
        }

    result = [row(t["table_no"], t["server_name"], open_map.get(t["table_no"])) for t in tables]
    result += [row(o["table_no"], "", o) for o in opens if o["order_type"] == "takeaway"]
    return jsonify(result)


@app.get("/api/tables/<table_no>/tab")
def get_table_tab(table_no):
    _check_table(table_no)
    order = _get_open_order(table_no)
    return jsonify({"table_no": table_no, "order": _fetch_order(order["id"]) if order else None})


# ── placing orders ───────────────────────────────────────────────────────
@app.post("/api/tables/<table_no>/items")
def add_items_to_tab(table_no):
    """The 'Place Order' action: appends a ROUND (kitchen ticket) to this table's running tab,
    creating the tab if needed. Prices always come from menu_items, never from the request.
    Customer rounds wait for staff approval when settings say so; staff rounds go straight
    to the kitchen."""
    kind = _check_table(table_no)
    d = _json()
    staff = is_staff()
    if not staff:
        _throttle("items", 10, 60)
    resolved = _resolve_items(d.get("items"))
    customer = _str(d.get("customer"), "customer", 150, required=False) or None
    status = "new" if staff or not get_settings()["customer_orders_need_approval"] else "pending"
    placed_by = "staff" if staff else "customer"

    def _do(conn):
        cur = _cur(conn)
        order = _get_open_order_on_cursor(cur, table_no)
        if order:
            oid = order["id"]
        elif kind == "takeaway":
            raise ApiError("no_such_takeaway", "That takeaway order is no longer open.", 404)
        else:
            cur.execute(
                "INSERT INTO orders(table_no,status,subtotal,tax,discount,total,created_at,placed_by,receipt_token,customer) "
                "VALUES(%s,'open',0,0,0,0,%s,%s,%s,%s) RETURNING id",
                (table_no, utcnow(), placed_by, secrets.token_urlsafe(24), customer),
            )
            oid = cur.fetchone()["id"]
        _lock_order(cur, oid)
        if status == "pending":
            cur.execute("SELECT COUNT(*) AS n FROM kitchen_tickets WHERE order_id=%s AND status='pending'", (oid,))
            if cur.fetchone()["n"] >= 3:
                raise ApiError("too_many_pending", "Please wait for staff to confirm your earlier orders.", 429)
        tid = _add_round(cur, oid, resolved, status, placed_by)
        out = _order_json_on_cursor(cur, oid)
        out["ticket_id"], out["ticket_status"] = tid, status
        return out

    try:
        out = run(_do)
    except psycopg2.errors.UniqueViolation:
        out = run(_do)  # lost the race to create this table's tab (idx_orders_one_open_per_table): append to the winner's
    return jsonify(out), 201


# ── approval + kitchen ───────────────────────────────────────────────────
def _move_ticket(tid, allowed_from, new_status, audit_action=None, detail=None):
    def _do(conn):
        cur = _cur(conn)
        cur.execute(
            "SELECT t.id, t.order_id, t.status, o.status AS order_status FROM kitchen_tickets t "
            "JOIN orders o ON o.id = t.order_id WHERE t.id=%s FOR UPDATE OF t, o", (tid,),
        )
        t = cur.fetchone()
        if not t:
            raise ApiError("not_found", "Ticket not found.", 404)
        if t["order_status"] != "open":
            raise ApiError("order_closed", "That bill is already closed.", 409)
        if t["status"] not in allowed_from:
            raise ApiError("not_pending" if allowed_from == ("pending",) else "not_in_kitchen",
                           "This order isn't waiting for confirmation." if allowed_from == ("pending",)
                           else "This order isn't in the kitchen.", 409)
        cur.execute("UPDATE kitchen_tickets SET status=%s, updated_at=%s WHERE id=%s", (new_status, utcnow(), tid))
        _sync_order_kitchen_status(cur, t["order_id"])
        if allowed_from == ("pending",):  # approve/reject changes what counts toward the bill, and may let a fully paid one settle
            _recalc_order_totals_on_cursor(cur, t["order_id"])
            if not _settle_if_paid(cur, t["order_id"]) and new_status == "rejected":
                _cancel_if_empty(cur, t["order_id"])
        if audit_action:
            audit(audit_action, "ticket", tid, detail, cur=cur)
        return _tickets(cur, "t.id=%s", (tid,))[0]
    return jsonify(run(_do))


@app.get("/api/tickets/pending")
@roles_required(*STAFF_ROLES)
def pending_tickets():
    return jsonify(run(lambda conn: _tickets(_cur(conn), "t.status='pending' AND o.status='open'")))


@app.post("/api/tickets/<int:tid>/approve")
@roles_required(*STAFF_ROLES)
def approve_ticket(tid):
    return _move_ticket(tid, ("pending",), "new", "ticket.approve")


@app.post("/api/tickets/<int:tid>/reject")
@roles_required(*STAFF_ROLES)
def reject_ticket(tid):
    reason = _str(_json(optional=True).get("reason"), "reason", 200, required=False)
    return _move_ticket(tid, ("pending",), "rejected", "ticket.reject", {"reason": reason})


@app.get("/api/kitchen/queue")
@roles_required(*FLOOR_ROLES)
def kitchen_queue():
    tickets = run(lambda conn: _tickets(_cur(conn), "t.status IN ('new','preparing','ready') AND o.status='open'"))
    return jsonify([t for t in tickets if t["items"]])


@app.patch("/api/tickets/<int:tid>/status")
@roles_required(*FLOOR_ROLES)
def update_ticket_status(tid):
    status = _json().get("status")
    if status not in KITCHEN_STATUSES:
        _bad("status", "one of " + ", ".join(KITCHEN_STATUSES))
    return _move_ticket(tid, tuple(KITCHEN_STATUSES), status)


# ── void (nothing is ever deleted) ───────────────────────────────────────
@app.post("/api/orders/<int:order_id>/items/<int:row_id>/void")
@roles_required(*STAFF_ROLES)
def void_item(order_id, row_id):
    reason = _str(_json().get("reason"), "reason", 200, minlen=3)

    def _do(conn):
        cur = _cur(conn)
        if _lock_order(cur, order_id)["status"] != "open":
            raise ApiError("order_not_open", "That bill is already closed.", 409)
        cur.execute("SELECT voided_at FROM order_items WHERE id=%s AND order_id=%s FOR UPDATE", (row_id, order_id))
        item = cur.fetchone()
        if not item:
            raise ApiError("not_found", "Item not found.", 404)
        if item["voided_at"]:
            raise ApiError("already_voided", "That item was already removed.", 409)
        cur.execute("UPDATE order_items SET voided_at=%s, void_reason=%s, voided_by=%s WHERE id=%s",
                    (utcnow(), reason, _actor(), row_id))
        _recalc_and_guard(cur, order_id)
        audit("item.void", "order", order_id, {"item_row": row_id, "reason": reason}, cur=cur)
        return _order_json_on_cursor(cur, order_id)
    return jsonify(run(_do))


@app.post("/api/orders/<int:order_id>/void")
@roles_required("owner", "cashier")
def void_order(order_id):
    reason = _str(_json().get("reason"), "reason", 200, minlen=3)

    def _do(conn):
        cur = _cur(conn)
        o = _lock_order(cur, order_id)
        if o["status"] == "cancelled":
            raise ApiError("already_voided", "That bill was already voided.", 409)
        if o["status"] == "paid" and current_user()["role"] != "owner":
            raise ApiError("forbidden", "Only the owner can void a paid bill.", 403)
        cur.execute(
            "UPDATE orders SET status='cancelled', void_reason=%s, voided_at=%s, voided_by=%s, bill_requested_at=NULL WHERE id=%s",
            (reason, utcnow(), _actor(), order_id),
        )
        audit("order.void", "order", order_id, {"reason": reason, "was": o["status"], "total": o["total"]}, cur=cur)
        return _order_json_on_cursor(cur, order_id)
    return jsonify(run(_do))


@app.get("/api/orders")
@roles_required("owner", "cashier")
def list_orders():
    where, params = [], []
    status = request.args.get("status")
    if status:
        where.append("status=%s"); params.append(status)
    if request.args.get("date"):
        try:
            start, end = day_bounds_utc(datetime.strptime(request.args["date"], "%Y-%m-%d").date())
        except ValueError:
            _bad("date", "YYYY-MM-DD")
        where.append("COALESCE(paid_at, created_at) >= %s AND COALESCE(paid_at, created_at) < %s"); params += [start, end]
    limit = _int(request.args.get("limit", 100), "limit", 1, 200)
    rows = query(
        "SELECT id, table_no, order_type, token_no, status, total, payment_method, invoice_no, created_at, paid_at, void_reason "
        f"FROM orders {'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY COALESCE(paid_at, created_at) DESC LIMIT %s",
        (*params, limit), fetch=True,
    )
    return jsonify(rows)


@app.get("/api/orders/<int:order_id>")
@roles_required("owner", "cashier")
def get_order(order_id):
    order = _fetch_order(order_id)
    if not order:
        raise ApiError("not_found", "Order not found.", 404)
    return jsonify(order)


# ══════════════════════════════════════════════════════════════════════════
# PAYMENTS — a ledger (partial / split bills), server-verified online payments, invoices
# ══════════════════════════════════════════════════════════════════════════
def _next_invoice_no(cur, prefix, bdate):
    """Gapless per-financial-year (Apr–Mar) counter; the row lock serialises settlements."""
    y = bdate.year if bdate.month >= 4 else bdate.year - 1
    fy = f"{y % 100:02d}-{(y + 1) % 100:02d}"
    cur.execute(
        "INSERT INTO invoice_counters(fy,last_no) VALUES(%s,1) "
        "ON CONFLICT (fy) DO UPDATE SET last_no = invoice_counters.last_no + 1 RETURNING last_no", (fy,),
    )
    return f"{prefix}/{fy}/{cur.fetchone()['last_no']:05d}"


def _record_payment(cur, order_id, method, amount, ref=None, rp_payment_id=None, by=None):
    """Insert a payment row (False if this Razorpay payment id was already recorded).
    Caller holds the order's row lock."""
    cur.execute(
        "INSERT INTO payments(order_id, method, amount, ref, razorpay_payment_id, created_by, created_at) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (razorpay_payment_id) DO NOTHING RETURNING id",
        (order_id, method, amount, ref, rp_payment_id, by, utcnow()),
    )
    return cur.fetchone() is not None


def _settle_if_paid(cur, order_id):
    """Close the bill (status paid + invoice number) once payments cover the total and no
    customer round is still awaiting approval."""
    cur.execute("SELECT status, total FROM orders WHERE id=%s", (order_id,))
    o = cur.fetchone()
    if o["status"] != "open" or _paise(o["total"]) <= 0 or _paise(_paid_total(cur, order_id)) < _paise(o["total"]):
        return False
    cur.execute("SELECT COUNT(*) AS n FROM kitchen_tickets WHERE order_id=%s AND status='pending'", (order_id,))
    if cur.fetchone()["n"]:
        return False
    cur.execute("SELECT method, ref FROM payments WHERE order_id=%s ORDER BY id", (order_id,))
    pays = cur.fetchall()
    methods = {p["method"] for p in pays}
    invoice_no = _next_invoice_no(cur, get_settings(cur)["invoice_prefix"], business_date())
    cur.execute(
        "UPDATE orders SET status='paid', paid_at=%s, invoice_no=%s, payment_method=%s, payment_ref=%s, "
        "bill_requested_at=NULL WHERE id=%s",
        (utcnow(), invoice_no, next(iter(methods)) if len(methods) == 1 else "split", pays[-1]["ref"], order_id),
    )
    cur.execute("UPDATE discount_requests SET status='used' WHERE order_id=%s AND status='approved'", (order_id,))
    return True


def _razorpay_request(path, body_dict):
    """Minimal stdlib HTTP client for the Razorpay Orders API — kept dependency-free (urllib).
    Raises RuntimeError with a safe message; the caller turns that into a clean error response."""
    body = json.dumps(body_dict).encode()
    req = urllib.request.Request(
        f"https://api.razorpay.com/v1/{path}", data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Basic " + base64.b64encode(f"{RAZORPAY_KEY_ID}:{RAZORPAY_KEY_SECRET}".encode()).decode(),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"Razorpay rejected the request: {detail}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Could not reach Razorpay: {e.reason}")


def _razorpay_configured():
    if not (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET):
        raise ApiError("not_configured", "Online payment isn't set up yet — set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET on the server.", 500)


def _apply_online_payment(rp_order_id, rp_payment_id, amount_paise=None):
    """Record a captured Razorpay payment against the bill its Razorpay order was minted for.
    The amount is the minted amount (payment_attempts), never anything the client sent.
    Used by /pay and by the webhook, so whichever arrives first wins and the other is a no-op.
    Returns the order id, or None if this Razorpay order isn't ours."""
    def _do(conn):
        cur = _cur(conn)
        cur.execute("SELECT * FROM payment_attempts WHERE razorpay_order_id=%s", (rp_order_id,))
        attempt = cur.fetchone()
        if not attempt:
            return None
        oid = attempt["order_id"]
        order = _lock_order(cur, oid)
        if amount_paise is not None and amount_paise != attempt["amount_paise"]:
            audit("payment.amount_mismatch", "order", oid, {"razorpay_payment_id": rp_payment_id, "paid": amount_paise,
                                                              "expected": attempt["amount_paise"]}, cur=cur)
            return oid
        amount = _d(attempt["amount_paise"]) / 100
        if not _record_payment(cur, oid, "online", amount, rp_payment_id, rp_payment_id, "razorpay"):
            return oid  # already recorded
        audit("payment.add", "order", oid, {"method": "online", "amount": amount, "razorpay_payment_id": rp_payment_id}, cur=cur)
        if order["status"] != "open":
            audit("payment.orphan", "order", oid, {"razorpay_payment_id": rp_payment_id, "amount": amount,
                                                   "order_status": order["status"]}, cur=cur)
            return oid
        _settle_if_paid(cur, oid)
        if _paise(_paid_total(cur, oid)) > _paise(order["total"]) and _paise(order["total"]) > 0:
            audit("payment.overpaid", "order", oid, {"razorpay_payment_id": rp_payment_id}, cur=cur)
        return oid
    return run(_do)


@app.post("/api/tables/<table_no>/request-bill")
def request_bill(table_no):
    _check_table(table_no)
    _throttle("bill", 5, 60)
    n = query("UPDATE orders SET bill_requested_at=%s WHERE table_no=%s AND status='open' AND subtotal > 0 RETURNING id",
              (utcnow(), table_no))
    if not n:
        raise ApiError("nothing_to_bill", "There's nothing to bill for this table yet.")
    return jsonify({"ok": True})


@app.post("/api/tables/<table_no>/create-payment-order")
def create_payment_order(table_no):
    """Step 1 of an online payment: mint a Razorpay order for the bill's CURRENT balance, computed
    here from the database. The attempt row remembers which bill and how much, so the later
    verification can't be pointed at a different bill or amount."""
    _check_table(table_no)
    _throttle("payorder", 10, 600)
    _razorpay_configured()
    order = _get_open_order(table_no)
    if not order or _d(order["subtotal"]) <= 0:
        raise ApiError("nothing_to_pay", "Nothing to pay for this table yet.")
    if query("SELECT 1 FROM kitchen_tickets WHERE order_id=%s AND status='pending' LIMIT 1", (order["id"],), fetch=True):
        raise ApiError("pending_approval", "Waiting for staff to confirm your last order.", 409)
    paid = _d(query("SELECT COALESCE(SUM(amount),0) AS s FROM payments WHERE order_id=%s", (order["id"],), fetch=True)[0]["s"])
    amount_paise = _paise(_d(order["total"]) - paid)
    if amount_paise <= 0:
        raise ApiError("nothing_to_pay", "This bill is already fully paid.")
    try:
        rp_order = _razorpay_request("orders", {
            "amount": amount_paise, "currency": "INR",
            "receipt": f"table-{table_no}-order-{order['id']}",
            "notes": {"table_no": table_no, "order_id": str(order["id"])},
        })
    except RuntimeError as e:
        return jsonify({"error": "razorpay_error", "message": str(e)}), 502
    query("INSERT INTO payment_attempts(razorpay_order_id, order_id, amount_paise, created_at) VALUES(%s,%s,%s,%s)",
          (rp_order["id"], order["id"], amount_paise, utcnow()))
    return jsonify({
        "razorpay_order_id": rp_order["id"], "amount": amount_paise, "currency": "INR",
        "key_id": RAZORPAY_KEY_ID, "order_id": order["id"], "amount_due": amount_paise / 100,
    })


def _pay_online(d):
    _razorpay_configured()
    rp_order = _str(d.get("razorpay_order_id"), "razorpay_order_id", 64)
    rp_payment = _str(d.get("razorpay_payment_id"), "razorpay_payment_id", 64)
    signature = _str(d.get("razorpay_signature"), "razorpay_signature", 200)
    expected = hmac.new(RAZORPAY_KEY_SECRET.encode(), f"{rp_order}|{rp_payment}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise ApiError("payment_verification_failed", "Could not verify this payment.", 402)
    order_id = _apply_online_payment(rp_order, rp_payment)
    if order_id is None:
        raise ApiError("unknown_payment", "No online payment was started for this bill.")
    return jsonify(_fetch_order(order_id))


@app.post("/api/tables/<table_no>/pay")
def pay_tab(table_no):
    """Record a payment on a table's tab. cash/card/upi need an owner or cashier login and may be
    partial (split bills). 'online' is open to the customer but only counts after Razorpay's
    signature verifies, and always for the amount that was minted."""
    _check_table(table_no)
    d = _json()
    method = d.get("payment_method")
    if method not in VALID_PAYMENT_METHODS:
        _bad("payment_method", "one of " + ", ".join(sorted(VALID_PAYMENT_METHODS)))
    if method == "online":
        return _pay_online(d)
    user = current_user()
    if not user:
        raise ApiError("unauthorized", "Please log in.", 401)
    if user["role"] not in ("owner", "cashier"):
        raise ApiError("forbidden", "Your role can't take payments.", 403)
    ref = _str(d.get("payment_ref"), "payment_ref", 120, required=False) or None
    amount = _q2(_num(d["amount"], "amount", Decimal("0.01"))) if d.get("amount") is not None else None

    def _do(conn):
        cur = _cur(conn)
        order = _get_open_order_on_cursor(cur, table_no)
        if not order:
            raise ApiError("nothing_to_pay", "Nothing to pay for this table yet.")
        oid = order["id"]
        _lock_order(cur, oid)
        cur.execute("SELECT COUNT(*) AS n FROM kitchen_tickets WHERE order_id=%s AND status='pending'", (oid,))
        if cur.fetchone()["n"]:
            raise ApiError("pending_approval", "Accept or decline the new orders first.", 409)
        subtotal, _, _, total = _recalc_order_totals_on_cursor(cur, oid)
        balance = total - _paid_total(cur, oid)
        if subtotal <= 0 or _paise(balance) <= 0:
            raise ApiError("nothing_to_pay", "Nothing to pay for this table yet.")
        pay = balance if amount is None else amount
        if _paise(pay) <= 0 or _paise(pay) > _paise(balance):
            raise ApiError("invalid_amount", f"Amount must be between 0.01 and {balance}.")
        _record_payment(cur, oid, method, pay, ref, None, user["username"])
        settled = _settle_if_paid(cur, oid)
        audit("payment.add", "order", oid, {"method": method, "amount": pay, "settled": settled}, cur=cur)
        return _order_json_on_cursor(cur, oid)
    return jsonify(run(_do))


@app.post("/api/razorpay/webhook")
def razorpay_webhook():
    """Razorpay → us. Settles a bill even if the customer closed the browser right after paying."""
    if not RAZORPAY_WEBHOOK_SECRET:
        raise ApiError("not_configured", "Webhook isn't set up — set RAZORPAY_WEBHOOK_SECRET.", 503)
    raw = request.get_data()
    expected = hmac.new(RAZORPAY_WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), request.headers.get("X-Razorpay-Signature", "").encode()):
        raise ApiError("bad_signature", "Signature mismatch.")
    event = request.get_json(silent=True) or {}
    if event.get("event") in ("payment.captured", "order.paid"):
        entity = (((event.get("payload") or {}).get("payment") or {}).get("entity")) or {}
        if entity.get("id") and entity.get("order_id") and entity.get("status") in (None, "captured"):
            _apply_online_payment(entity["order_id"], entity["id"], entity.get("amount"))
    return jsonify({"ok": True})


# ══════════════════════════════════════════════════════════════════════════
# DISCOUNT REQUESTS
# ══════════════════════════════════════════════════════════════════════════
@app.post("/api/tables/<table_no>/discount-request")
def request_discount(table_no):
    _check_table(table_no)
    _throttle("discount", 5, 600)
    order = _get_open_order(table_no)
    if not order or _d(order["subtotal"]) <= 0:
        raise ApiError("empty_order", "Add items to your order before requesting a discount")
    existing = query("SELECT * FROM discount_requests WHERE order_id=%s AND status='pending'", (order["id"],), fetch=True)
    if existing:
        return jsonify(existing[0]), 200
    req_id = query(
        "INSERT INTO discount_requests(table_no, order_id, requested_amount, status, created_at) "
        "VALUES(%s,%s,%s,'pending',%s) RETURNING id", (table_no, order["id"], order["subtotal"], utcnow()),
    )
    return jsonify(query("SELECT * FROM discount_requests WHERE id=%s", (req_id,), fetch=True)[0]), 201


@app.get("/api/tables/<table_no>/discount-status")
def discount_status(table_no):
    _check_table(table_no)
    order = _get_open_order(table_no)
    if not order:
        return jsonify({"status": "none"})
    rows = query("SELECT * FROM discount_requests WHERE order_id=%s ORDER BY created_at DESC LIMIT 1", (order["id"],), fetch=True)
    return jsonify(rows[0] if rows else {"status": "none"})


@app.get("/api/discount-requests")
@roles_required("owner")
def list_discount_requests():
    rows = query(
        "SELECT dr.*, o.subtotal AS current_subtotal, o.total AS current_total "
        "FROM discount_requests dr LEFT JOIN orders o ON o.id = dr.order_id "
        "WHERE dr.status=%s ORDER BY dr.created_at ASC", (request.args.get("status", "pending"),), fetch=True,
    )
    return jsonify(rows)


@app.post("/api/discount-requests/<int:req_id>/resolve")
@roles_required("owner")
def resolve_discount_request(req_id):
    d = _json()
    action = d.get("action")
    if action not in ("approve", "deny"):
        _bad("action", "'approve' or 'deny'")
    pct = _num(d.get("discount_percent", 0), "discount_percent", Decimal(0), Decimal(100)) if action == "approve" else None
    if action == "approve" and pct <= 0:
        _bad("discount_percent", "between 0 and 100")

    def _do(conn):
        cur = _cur(conn)
        cur.execute("SELECT * FROM discount_requests WHERE id=%s FOR UPDATE", (req_id,))
        row = cur.fetchone()
        if not row:
            raise ApiError("not_found", "Not found", 404)
        if row["status"] != "pending":
            raise ApiError("already_resolved", "This request was already resolved", 409)
        cur.execute(
            "UPDATE discount_requests SET status=%s, discount_percent=%s, resolved_at=%s WHERE id=%s",
            ("approved" if action == "approve" else "denied", pct, utcnow(), req_id),
        )
        if row["order_id"]:
            _lock_order(cur, row["order_id"])
            _recalc_and_guard(cur, row["order_id"])  # keep the stored total in sync right away
        audit("discount.resolve", "discount_request", req_id, {"action": action, "percent": pct}, cur=cur)
        cur.execute("SELECT * FROM discount_requests WHERE id=%s", (req_id,))
        return dict(cur.fetchone())
    return jsonify(run(_do))


# ══════════════════════════════════════════════════════════════════════════
# RECEIPT / TAX INVOICE
# ══════════════════════════════════════════════════════════════════════════
def _iso(ts):
    return ts.isoformat(timespec="seconds") + "Z" if ts else None


@app.get("/api/orders/<int:order_id>/receipt")
def get_receipt(order_id):
    order = _fetch_order(order_id)
    if not order:
        raise ApiError("not_found", "Not found", 404)
    # The customer gets receipt_token back in the order object they were looking at; anyone else
    # guessing sequential IDs doesn't have it. Owner/cashier can reprint any receipt.
    u = current_user()
    if not (u and u["role"] in ("owner", "cashier")):
        provided = request.args.get("token", "")
        real = order.get("receipt_token") or ""
        if not real or not hmac.compare_digest(provided.encode(), real.encode()):
            raise ApiError("not_found", "Not found", 404)
    s = get_settings()
    rate = s["tax_rate"]
    tax = _d(order["tax"])
    cgst = _q2(tax / 2)
    live = [i for i in order["items"] if not i["voided"] and i["ticket_status"] not in ("pending", "rejected")]
    invoice = order["status"] == "paid" and bool(s["gstin"]) and rate > 0
    return jsonify({"receipt": {
        "order_id": order["id"], "invoice_no": order["invoice_no"], "title": "TAX INVOICE" if invoice else "BILL",
        "table_no": order["table_no"], "order_type": order["order_type"], "token_no": order["token_no"],
        "customer": order["customer"],
        "items": [{k: i[k] for k in ("name", "quantity", "unit_price", "line_total", "modifiers")} for i in live],
        "subtotal": order["subtotal"], "discount": order["discount"], "discount_percent": order["discount_percent"] or 0,
        "taxable_value": order["taxable_value"], "tax": order["tax"],
        "tax_rate": f"{rate.normalize():f}%", "tax_rate_num": float(rate),
        "tax_breakup": {"cgst_rate": float(rate / 2), "cgst": float(cgst), "sgst_rate": float(rate / 2), "sgst": float(tax - cgst)}
                       if rate > 0 else None,
        "total": order["total"], "paid_total": order["paid_total"], "balance_due": order["balance_due"],
        "status": order["status"], "payment_method": order["payment_method"],
        "payments": [{"method": p["method"], "amount": p["amount"], "ref": p.get("ref"), "created_at": _iso(p["created_at"])}
                     for p in order["payments"]],
        "created_at": _iso(order["created_at"]), "paid_at": _iso(order["paid_at"]), "printed_at": _iso(utcnow()),
        "cafe_name": s["cafe_name"], "address": s["address"], "phone": s["phone"], "gstin": s["gstin"],
        "fssai": s["fssai"], "sac_code": s["sac_code"], "thank_you": s["thank_you"],
    }})


# ══════════════════════════════════════════════════════════════════════════
# REVIEWS
# ══════════════════════════════════════════════════════════════════════════
@app.post("/api/reviews")
def submit_review():
    _throttle("review", 5, 600)
    d = _json()
    table_no = _str(d.get("table_no"), "table_no", 20, required=False) or None
    ratings = {k: (None if d.get(k) is None else _int(d[k], k, 1, 5)) for k in ("server_rating", "cafe_rating")}
    if all(v is None for v in ratings.values()):
        raise ApiError("no_rating", "Provide at least one rating")
    comment = _str(d.get("comment"), "comment", 1000, required=False)
    order_id = None if d.get("order_id") is None else _int(d["order_id"], "order_id", 1)
    if order_id is not None and not query("SELECT 1 FROM orders WHERE id=%s", (order_id,), fetch=True):
        order_id = None
    server_name = None
    if table_no:
        rows = query("SELECT server_name FROM table_servers WHERE table_no=%s", (table_no,), fetch=True)
        server_name = rows[0]["server_name"] if rows else None
    review_id = query(
        "INSERT INTO reviews(order_id, table_no, server_name, server_rating, cafe_rating, comment, created_at) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (order_id, table_no, server_name, ratings["server_rating"], ratings["cafe_rating"], comment, utcnow()),
    )
    return jsonify({"id": review_id}), 201


@app.get("/api/reviews")
@roles_required("owner")
def list_reviews():
    rows = query("SELECT * FROM reviews ORDER BY created_at DESC LIMIT 100", fetch=True)
    summary = query(
        "SELECT COALESCE(AVG(server_rating),0) AS avg_server, "
        "COALESCE(AVG(cafe_rating),0) AS avg_cafe, COUNT(*) AS total FROM reviews", fetch=True,
    )
    return jsonify({"reviews": rows, "summary": summary[0]})

# ══════════════════════════════════════════════════════════════════════════
# MENU EDITS, CATEGORIES  (owner)
# ══════════════════════════════════════════════════════════════════════════
def _modifiers_or_400(modifiers):
    try:
        _validate_modifier_defs(modifiers)
    except ValueError as ve:
        raise ApiError("invalid_modifiers", str(ve))


@app.post("/api/menu/items")
@roles_required("owner")
def add_menu_item():
    d = _json()
    name = _str(d.get("name"), "name", 200)
    price = _q2(_num(d.get("price"), "price", Decimal(0), Decimal(100000)))
    category_id = _int(d.get("category_id"), "category_id", 1)
    modifiers = d.get("modifiers")
    _modifiers_or_400(modifiers)
    try:
        item_id = query(
            "INSERT INTO menu_items(category_id,name,description,price,available,image_key,modifiers) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (category_id, name, _str(d.get("description"), "description", 2000, required=False), price,
             int(bool(d.get("available", 1))), _str(d.get("image_key") or "default", "image_key", 40),
             Json(modifiers) if modifiers else None),
        )
    except psycopg2.errors.ForeignKeyViolation:
        raise ApiError("invalid_category", "That category doesn't exist.")
    _menu_cache_clear()
    audit("menu.create", "menu_item", item_id, {"name": name, "price": price})
    return jsonify(query("SELECT * FROM menu_items WHERE id=%s", (item_id,), fetch=True)[0]), 201


@app.put("/api/menu/items/<int:item_id>")
@roles_required("owner")
def update_menu_item(item_id):
    d = _json()
    fields = {}
    if "name" in d:
        fields["name"] = _str(d["name"], "name", 200)
    if "description" in d:
        fields["description"] = _str(d["description"], "description", 2000, required=False)
    if "price" in d:
        fields["price"] = _q2(_num(d["price"], "price", Decimal(0), Decimal(100000)))
    if "available" in d:
        fields["available"] = int(bool(d["available"]))
    if "image_key" in d:
        fields["image_key"] = _str(d["image_key"] or "default", "image_key", 40)
    if "category_id" in d:
        fields["category_id"] = _int(d["category_id"], "category_id", 1)
    if "modifiers" in d:
        _modifiers_or_400(d["modifiers"])
    if not fields and "modifiers" not in d:
        raise ApiError("nothing_to_update", "Nothing to update.")
    logged = dict(fields)
    if "modifiers" in d:
        fields["modifiers"] = Json(d["modifiers"]) if d["modifiers"] else None
    try:
        found = query(f"UPDATE menu_items SET {', '.join(f'{k}=%s' for k in fields)} WHERE id=%s RETURNING id",
                      (*fields.values(), item_id))
    except psycopg2.errors.ForeignKeyViolation:
        raise ApiError("invalid_category", "That category doesn't exist.")
    if not found:
        raise ApiError("not_found", "Menu item not found.", 404)
    _menu_cache_clear()
    audit("menu.update", "menu_item", item_id, logged)
    return jsonify(query("SELECT * FROM menu_items WHERE id=%s", (item_id,), fetch=True)[0])


@app.delete("/api/menu/items/<int:item_id>")
@roles_required("owner")
def delete_menu_item(item_id):
    try:
        found = query("DELETE FROM menu_items WHERE id=%s RETURNING id", (item_id,))
    except psycopg2.errors.ForeignKeyViolation:
        return jsonify({
            "error": "has_order_history",
            "message": "This item appears in past orders and can't be deleted. Mark it unavailable instead.",
        }), 409
    if not found:
        raise ApiError("not_found", "Menu item not found.", 404)
    _menu_cache_clear()
    audit("menu.delete", "menu_item", item_id)
    return jsonify({"deleted": item_id})


@app.post("/api/categories")
@roles_required("owner")
def create_category():
    d = _json()
    name, icon = _str(d.get("name"), "name", 100), _str(d.get("icon") or "☕", "icon", 10)
    try:
        cid = query("INSERT INTO categories(name, icon) VALUES(%s,%s) RETURNING id", (name, icon))
    except psycopg2.errors.UniqueViolation:
        raise ApiError("duplicate_name", "A category with that name already exists.", 409)
    _menu_cache_clear()
    audit("category.create", "category", cid, {"name": name})
    return jsonify({"id": cid, "name": name, "icon": icon}), 201


@app.put("/api/categories/<int:cid>")
@roles_required("owner")
def update_category(cid):
    d = _json()
    fields = {}
    if "name" in d:
        fields["name"] = _str(d["name"], "name", 100)
    if "icon" in d:
        fields["icon"] = _str(d["icon"] or "☕", "icon", 10)
    if not fields:
        raise ApiError("nothing_to_update", "Nothing to update.")
    try:
        found = query(f"UPDATE categories SET {', '.join(f'{k}=%s' for k in fields)} WHERE id=%s RETURNING id", (*fields.values(), cid))
    except psycopg2.errors.UniqueViolation:
        raise ApiError("duplicate_name", "A category with that name already exists.", 409)
    if not found:
        raise ApiError("not_found", "Category not found.", 404)
    _menu_cache_clear()
    audit("category.update", "category", cid, fields)
    return jsonify(query("SELECT id, name, icon FROM categories WHERE id=%s", (cid,), fetch=True)[0])


@app.delete("/api/categories/<int:cid>")
@roles_required("owner")
def delete_category(cid):
    try:
        found = query("DELETE FROM categories WHERE id=%s RETURNING id", (cid,))
    except psycopg2.errors.ForeignKeyViolation:
        raise ApiError("has_items", "Move or delete this category's items first.", 409)
    if not found:
        raise ApiError("not_found", "Category not found.", 404)
    _menu_cache_clear()
    audit("category.delete", "category", cid)
    return jsonify({"deleted": cid})


# ══════════════════════════════════════════════════════════════════════════
# CONFIG + SETTINGS
# ══════════════════════════════════════════════════════════════════════════
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


def _settings_json(s):
    out = {k: s[k] for k in SETTING_DEFAULTS}
    out["tax_rate"] = float(s["tax_rate"])
    return out


@app.get("/api/config")
def public_config():
    """Non-secret runtime config the frontend needs. The Razorpay key_id is meant to be public
    (it identifies the merchant to Checkout); only key_secret stays server-side."""
    s = get_settings()
    return jsonify({
        "razorpay_key_id": RAZORPAY_KEY_ID,
        "razorpay_configured": bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET),
        "cafe_name": s["cafe_name"], "tax_rate": float(s["tax_rate"]), "currency": "INR",
        "customer_orders_need_approval": s["customer_orders_need_approval"], "tz": CAFE_TZ_NAME,
    })


@app.get("/api/settings")
@roles_required("owner")
def get_settings_route():
    return jsonify(_settings_json(get_settings()))


@app.put("/api/settings")
@roles_required("owner")
def update_settings():
    d = _json()
    out = {}
    for k, v in d.items():
        if k == "cafe_name":
            out[k] = _str(v, k, 60)
        elif k in ("address", "phone", "thank_you"):
            out[k] = _str(v, k, {"address": 200, "phone": 20, "thank_you": 120}[k], required=False)
        elif k == "gstin":
            out[k] = _str(v, k, 15, required=False).upper()
            if out[k] and not GSTIN_RE.match(out[k]):
                _bad(k, "a valid 15-character GSTIN, or empty")
        elif k == "fssai":
            out[k] = _str(v, k, 14, required=False)
            if out[k] and not re.fullmatch(r"\d{14}", out[k]):
                _bad(k, "exactly 14 digits, or empty")
        elif k == "sac_code":
            out[k] = _str(v, k, 8)
            if not re.fullmatch(r"\d{4,8}", out[k]):
                _bad(k, "4 to 8 digits")
        elif k == "tax_rate":
            out[k] = f"{_num(v, k, Decimal(0), Decimal(28)).normalize():f}"
        elif k == "invoice_prefix":
            out[k] = _str(v, k, 4).upper()
            if not re.fullmatch(r"[A-Z0-9]{1,4}", out[k]):
                _bad(k, "1 to 4 letters or digits")
        elif k == "customer_orders_need_approval":
            if not isinstance(v, bool):
                _bad(k, "true or false")
            out[k] = "true" if v else "false"
    if not out:
        raise ApiError("nothing_to_update", "Nothing to update.")

    def _do(conn):
        cur = _cur(conn)
        execute_values(
            cur, "INSERT INTO settings(key, value, updated_at) VALUES %s "
                 "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at",
            [(k, v, utcnow()) for k, v in out.items()],
        )
        audit("settings.update", "settings", None, out, cur=cur)
        return _settings_json(get_settings(cur))
    return jsonify(run(_do))


# ══════════════════════════════════════════════════════════════════════════
# TABLES (owner), TAKEAWAY, MOVE
# ══════════════════════════════════════════════════════════════════════════
TABLE_RE = re.compile(r"^[A-Za-z0-9-]{1,10}$")


@app.post("/api/tables")
@roles_required("owner")
def create_table():
    d = _json()
    table_no = _str(d.get("table_no"), "table_no", 10)
    if not TABLE_RE.match(table_no) or table_no.upper().startswith("TA-"):
        _bad("table_no", "1-10 letters, digits or dashes, and not starting with TA-")
    server = _str(d.get("server_name"), "server_name", 100, required=False) or "Unassigned"
    created = query(
        "INSERT INTO table_servers(table_no, server_name, sort_order) "
        "VALUES(%s,%s,(SELECT COALESCE(MAX(sort_order),0)+1 FROM table_servers)) "
        "ON CONFLICT (table_no) DO UPDATE SET active = TRUE, server_name = EXCLUDED.server_name "
        "WHERE NOT table_servers.active RETURNING table_no",
        (table_no, server),
    )
    if not created:
        raise ApiError("table_exists", "That table already exists.", 409)
    audit("table.create", "table", table_no)
    return jsonify({"table_no": table_no, "server_name": server}), 201


@app.put("/api/tables/<table_no>/server")
@roles_required("owner")
def set_table_server(table_no):
    server = _str(_json().get("server_name"), "server_name", 100, required=False) or "Unassigned"
    if not query("UPDATE table_servers SET server_name=%s WHERE table_no=%s AND active RETURNING table_no", (server, table_no)):
        raise ApiError("invalid_table", "Unknown table.")
    audit("table.server", "table", table_no, {"server": server})
    return jsonify({"table_no": table_no, "server_name": server})


@app.delete("/api/tables/<table_no>")
@roles_required("owner")
def deactivate_table(table_no):
    if query("SELECT 1 FROM orders WHERE table_no=%s AND status='open' LIMIT 1", (table_no,), fetch=True):
        raise ApiError("has_open_tab", "Close this table's open bill first.", 409)
    if not query("UPDATE table_servers SET active=FALSE WHERE table_no=%s RETURNING table_no", (table_no,)):
        raise ApiError("invalid_table", "Unknown table.", 404)
    audit("table.deactivate", "table", table_no)
    return jsonify({"deactivated": table_no})


@app.post("/api/takeaway")
@roles_required(*STAFF_ROLES)
def create_takeaway():
    d = _json()
    customer = _str(d.get("customer"), "customer", 150, required=False) or None
    resolved = _resolve_items(d["items"]) if d.get("items") else None
    today = business_date()

    def _do(conn, bump):
        cur = _cur(conn)
        cur.execute("SELECT COALESCE(MAX(token_no),0)+1 AS n FROM orders WHERE business_date=%s", (today,))
        token = cur.fetchone()["n"] + bump
        cur.execute(
            "INSERT INTO orders(table_no,status,subtotal,tax,discount,total,created_at,placed_by,receipt_token,customer,"
            "order_type,token_no,business_date) VALUES(%s,'open',0,0,0,0,%s,'staff',%s,%s,'takeaway',%s,%s) RETURNING id",
            (f"TA-{token}", utcnow(), secrets.token_urlsafe(24), customer, token, today),
        )
        oid = cur.fetchone()["id"]
        if resolved:
            _add_round(cur, oid, resolved, "new", "staff")
        audit("takeaway.create", "order", oid, {"token": token}, cur=cur)
        return _order_json_on_cursor(cur, oid)

    for bump in range(5):  # a leftover open TA-n from an earlier day can collide on the table label: skip ahead
        try:
            return jsonify(run(lambda conn: _do(conn, bump))), 201
        except psycopg2.errors.UniqueViolation:
            continue
    raise ApiError("try_again", "Couldn't allocate a token. Please try again.", 409)


@app.post("/api/orders/<int:order_id>/move")
@roles_required(*STAFF_ROLES)
def move_order(order_id):
    target = _str(_json().get("to_table"), "to_table", 10)

    def _do(conn):
        cur = _cur(conn)
        o = _lock_order(cur, order_id)
        if o["status"] != "open":
            raise ApiError("order_not_open", "That bill is already closed.", 409)
        if o["order_type"] == "takeaway":
            raise ApiError("takeaway_fixed", "Takeaway orders can't be moved to a table.")
        cur.execute("SELECT 1 FROM table_servers WHERE table_no=%s AND active", (target,))
        if not cur.fetchone():
            raise ApiError("invalid_table", "Unknown table.")
        cur.execute("SELECT 1 FROM orders WHERE table_no=%s AND status='open'", (target,))
        if cur.fetchone():
            raise ApiError("table_occupied", "That table already has an open bill.", 409)
        cur.execute("UPDATE orders SET table_no=%s WHERE id=%s", (target, order_id))
        audit("order.move", "order", order_id, {"from": o["table_no"], "to": target}, cur=cur)
        return _order_json_on_cursor(cur, order_id)
    try:
        return jsonify(run(_do))
    except psycopg2.errors.UniqueViolation:
        raise ApiError("table_occupied", "That table already has an open bill.", 409)


# ══════════════════════════════════════════════════════════════════════════
# REPORTS (owner) — keyed on paid_at in café business days
# ══════════════════════════════════════════════════════════════════════════
def _parse_day(s, name="date"):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        _bad(name, "YYYY-MM-DD")


@app.get("/api/reports/sales")
@roles_required("owner")
def sales_report():
    period = request.args.get("period", "today")
    until = business_date()
    since = until - timedelta(days={"today": 0, "week": 6}.get(period, 29))
    start, end = day_bounds_utc(since)[0], day_bounds_utc(until)[1]
    rng = (start, end)

    def _do(conn):
        cur = _cur(conn)
        cur.execute(
            "SELECT COUNT(*) AS order_count, COALESCE(SUM(total),0) AS revenue, COALESCE(SUM(subtotal),0) AS subtotal, "
            "COALESCE(SUM(discount),0) AS discount, COALESCE(SUM(taxable_value),0) AS taxable_value, "
            "COALESCE(SUM(tax),0) AS tax_collected, COALESCE(AVG(total),0) AS avg_order "
            "FROM orders WHERE status='paid' AND paid_at >= %s AND paid_at < %s", rng)
        summary = dict(cur.fetchone())
        cur.execute("SELECT COUNT(*) AS voids_count, COALESCE(SUM(total),0) AS voids_total FROM orders "
                    "WHERE status='cancelled' AND total > 0 AND voided_at >= %s AND voided_at < %s", rng)
        summary.update(cur.fetchone())
        cur.execute(
            "SELECT p.method, COALESCE(SUM(p.amount),0) AS amount, COUNT(*) AS count FROM payments p "
            "JOIN orders o ON o.id = p.order_id WHERE o.status <> 'cancelled' AND p.created_at >= %s AND p.created_at < %s "
            "GROUP BY p.method ORDER BY p.method", rng)
        by_method = [dict(r) for r in cur.fetchall()]
        cur.execute(
            "SELECT mi.name, SUM(oi.quantity) AS qty, SUM(oi.line_total) AS revenue FROM order_items oi "
            "JOIN menu_items mi ON mi.id = oi.item_id JOIN orders o ON o.id = oi.order_id "
            "LEFT JOIN kitchen_tickets t ON t.id = oi.ticket_id "
            "WHERE o.status='paid' AND oi.voided_at IS NULL AND (t.id IS NULL OR t.status <> 'rejected') "
            "AND o.paid_at >= %s AND o.paid_at < %s GROUP BY mi.id, mi.name ORDER BY qty DESC LIMIT 5", rng)
        top_items = [dict(r) for r in cur.fetchall()]
        cur.execute(
            "SELECT ((paid_at AT TIME ZONE 'UTC') AT TIME ZONE %s)::date AS day, COUNT(*) AS orders, "
            "COALESCE(SUM(total),0) AS revenue FROM orders WHERE status='paid' AND paid_at >= %s AND paid_at < %s "
            "GROUP BY day ORDER BY day", (CAFE_TZ_NAME, *rng))
        daily = [{**r, "day": str(r["day"])} for r in cur.fetchall()]
        return summary, by_method, top_items, daily
    summary, by_method, top_items, daily = run(_do)
    return jsonify({"period": period, "since": str(since), "until": str(until), "summary": summary,
                    "by_method": by_method, "top_items": top_items, "daily": daily})


def _history_filter():
    where, params = "(o.status IN ('paid','billed') OR (o.status = 'cancelled' AND o.total > 0))", []
    if request.args.get("date"):
        start, end = day_bounds_utc(_parse_day(request.args["date"]))
        where += " AND COALESCE(o.paid_at, o.created_at) >= %s AND COALESCE(o.paid_at, o.created_at) < %s"
        params += [start, end]
    return where, params


@app.get("/api/reports/order-history")
@roles_required("owner")
def order_history():
    page = _int(request.args.get("page", 1), "page", 1)
    per_page = _int(request.args.get("per_page", 20), "per_page", 1, 100)
    sort_sql = "ASC" if request.args.get("sort") == "asc" else "DESC"
    where, params = _history_filter()
    # window function folds the total-row-count into the same query instead of a separate COUNT(*)
    rows = query(
        f"SELECT o.*, COUNT(oi.id) AS item_count, COUNT(*) OVER() AS total_count FROM orders o "
        f"LEFT JOIN order_items oi ON oi.order_id = o.id AND oi.voided_at IS NULL WHERE {where} GROUP BY o.id "
        f"ORDER BY COALESCE(o.paid_at, o.created_at) {sort_sql} LIMIT %s OFFSET %s",
        (*params, per_page, (page - 1) * per_page), fetch=True,
    )
    total = rows[0]["total_count"] if rows else 0
    for r in rows:
        r.pop("total_count", None)
    return jsonify({
        "page": page, "per_page": per_page, "total": total, "total_pages": (-(-total // per_page)) if total else 0,
        "orders": rows, "date": request.args.get("date"), "sort": sort_sql.lower(),
    })


@app.get("/api/reports/order-history/export")
@roles_required("owner")
def export_order_history_csv():
    where, params = _history_filter()
    rows = query(
        "SELECT o.invoice_no, o.id, o.table_no, o.created_at, o.paid_at, o.status, o.subtotal, o.discount, o.taxable_value, "
        "o.tax, o.total, o.payment_method, o.placed_by, o.void_reason "
        f"FROM orders o WHERE {where} ORDER BY COALESCE(o.paid_at, o.created_at) DESC", params, fetch=True,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Invoice No", "Order ID", "Table", "Created At (UTC)", "Paid At (UTC)", "Status", "Subtotal", "Discount",
                     "Taxable Value", "CGST", "SGST", "Tax", "Total", "Payment Method", "Placed By", "Void Reason"])
    for r in rows:
        cgst = _q2(_d(r["tax"]) / 2)
        m = [f"{_q2(v):.2f}" for v in (r["subtotal"], r["discount"], r["taxable_value"], cgst, _d(r["tax"]) - cgst, r["tax"], r["total"])]
        writer.writerow([r["invoice_no"], r["id"], r["table_no"], r["created_at"], r["paid_at"], r["status"], *m,
                         r["payment_method"], r["placed_by"], r["void_reason"]])
    filename = f"orders-{request.args.get('date') or 'all'}.csv"
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={filename}"})


# ══════════════════════════════════════════════════════════════════════════
# DAY CLOSE (owner, cashier) + AUDIT + HEALTH
# ══════════════════════════════════════════════════════════════════════════
def _day_summary(day):
    start, end = day_bounds_utc(day)

    def _do(conn):
        cur = _cur(conn)
        cur.execute(
            "SELECT COUNT(*) AS orders_paid, COALESCE(SUM(total),0) AS revenue, COALESCE(SUM(tax),0) AS tax, "
            "COALESCE(SUM(discount),0) AS discount FROM orders WHERE status='paid' AND paid_at >= %s AND paid_at < %s", (start, end))
        s = dict(cur.fetchone())
        cur.execute(
            "SELECT p.method, COALESCE(SUM(p.amount),0) AS amount, COUNT(*) AS count FROM payments p "
            "JOIN orders o ON o.id = p.order_id WHERE o.status <> 'cancelled' AND p.created_at >= %s AND p.created_at < %s "
            "GROUP BY p.method ORDER BY p.method", (start, end))
        s["by_method"] = [dict(r) for r in cur.fetchall()]
        s["cash_collected"] = next((m["amount"] for m in s["by_method"] if m["method"] == "cash"), 0)
        cur.execute("SELECT COUNT(*) AS count, COALESCE(SUM(total),0) AS total FROM orders "
                    "WHERE status='cancelled' AND total > 0 AND voided_at >= %s AND voided_at < %s", (start, end))
        s["voids"] = dict(cur.fetchone())
        cur.execute("SELECT COUNT(*) AS count, COALESCE(SUM(total),0) AS total FROM orders WHERE status='open'")
        s["open_tabs"] = dict(cur.fetchone())
        cur.execute("SELECT * FROM day_closes WHERE business_date=%s", (day,))
        closed = cur.fetchone()
        s["closed"] = dict(closed) if closed else None
        return s
    return {"date": str(day), **run(_do)}


@app.get("/api/shifts/summary")
@roles_required("owner", "cashier")
def shift_summary():
    day = _parse_day(request.args["date"]) if request.args.get("date") else business_date()
    return jsonify(_day_summary(day))


@app.post("/api/shifts/close")
@roles_required("owner", "cashier")
def close_shift():
    d = _json()
    day = _parse_day(d["date"]) if d.get("date") else business_date()
    opening = _q2(_num(d.get("opening_float", 0), "opening_float", Decimal(0), Decimal(10_000_000)))
    counted = _q2(_num(d.get("counted_cash"), "counted_cash", Decimal(0), Decimal(10_000_000)))
    note = _str(d.get("note"), "note", 500, required=False) or None
    summary = _day_summary(day)
    summary.pop("closed")
    cash = _d(summary["cash_collected"])
    expected = opening + cash
    try:
        cid = query(
            "INSERT INTO day_closes(business_date, opening_float, cash_collected, expected_cash, counted_cash, variance, "
            "totals, note, closed_by, closed_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (day, opening, cash, expected, counted, counted - expected, Json(summary, dumps=lambda o: json.dumps(o, default=str)),
             note, _actor(), utcnow()),
        )
    except psycopg2.errors.UniqueViolation:
        raise ApiError("already_closed", "That day was already closed.", 409)
    audit("shift.close", "day_close", cid, {"date": str(day), "variance": counted - expected})
    return jsonify(query("SELECT * FROM day_closes WHERE id=%s", (cid,), fetch=True)[0]), 201


@app.get("/api/shifts")
@roles_required("owner")
def list_shifts():
    return jsonify(query("SELECT * FROM day_closes ORDER BY business_date DESC LIMIT %s",
                         (_int(request.args.get("limit", 30), "limit", 1, 200),), fetch=True))


@app.get("/api/audit")
@roles_required("owner")
def list_audit():
    limit = _int(request.args.get("limit", 100), "limit", 1, 200)
    action = request.args.get("action")
    rows = query(
        "SELECT id, at, username, action, entity, entity_id, detail, ip FROM audit_log "
        f"{'WHERE action=%s' if action else ''} ORDER BY id DESC LIMIT %s",
        ((action, limit) if action else (limit,)), fetch=True,
    )
    return jsonify(rows)


@app.get("/api/health")
def health():
    try:
        query("SELECT 1", fetch=True)
    except Exception:
        logger.exception("health check failed")
        return jsonify({"status": "degraded", "db": False}), 503
    return jsonify({"status": "running", "db": True})


# Serve the SPA too when the frontend directory sits next to backend/ (Docker / LAN installs).
# On Vercel the frontend isn't in the function bundle, so these routes simply don't exist.
FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")
if os.path.isdir(FRONTEND_DIR):
    @app.get("/")
    def _index():
        return send_from_directory(FRONTEND_DIR, "index.html")

    @app.get("/<path:filename>")
    def _static(filename):
        if filename.startswith("api/"):
            raise ApiError("not_found", "No such endpoint.", 404)
        return send_from_directory(FRONTEND_DIR, filename)


if __name__ == "__main__":
    app.run(host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")), debug=os.getenv("FLASK_DEBUG") == "1")
