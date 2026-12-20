#!/usr/bin/env bash
# Run the café app on this machine without Docker. Needs Python 3.11+ and a Postgres database.
set -e
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env — open it, fill in DATABASE_URL, OWNER_PASSWORD, STAFF_PASSWORD and SECRET_KEY, then run this again."
  exit 1
fi

grep -q '^DATABASE_URL=.' .env || { echo "Set DATABASE_URL in .env (remove the # in front of that line), then run this again."; exit 1; }

cd backend
[ -d venv ] || python3 -m venv venv
source venv/bin/activate
pip install -q -r requirements.txt

echo ""
echo "  Café POS  →  http://localhost:5000"
echo "  Other devices on the same Wi-Fi: http://<this computer's IP address>:5000"
echo ""
python serve.py
