"""The real backend for browser tests: real Postgres, fake Razorpay (no network), served by waitress."""
import itertools
import os
import sys

os.environ.update({
    "DATABASE_URL": os.getenv("E2E_DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/cafepos_e2e"),
    "SECRET_KEY": "e2e-secret", "OWNER_PASSWORD": "ownerpass123", "STAFF_PASSWORD": "kitchenpass1",
    "RAZORPAY_KEY_ID": "rzp_test_e2e", "RAZORPAY_KEY_SECRET": "e2e_secret",
})
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
import app as backend  # noqa: E402

_ids = itertools.count(1)
backend._razorpay_request = lambda path, body=None, *a, **k: {"id": f"order_E2E{next(_ids)}"}

from waitress import serve  # noqa: E402
serve(backend.app, host="127.0.0.1", port=int(os.getenv("E2E_PORT", "5055")), threads=8)
