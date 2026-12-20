@echo off
cd /d "%~dp0"

if not exist .env (
  copy .env.example .env > nul
  echo Created .env - open it, fill in DATABASE_URL, OWNER_PASSWORD, STAFF_PASSWORD and SECRET_KEY, then run this again.
  pause
  exit /b 1
)

findstr /b /r "DATABASE_URL=." .env > nul || (
  echo Set DATABASE_URL in .env - remove the # in front of that line - then run this again.
  pause
  exit /b 1
)

cd backend
if not exist venv python -m venv venv
call venv\Scripts\activate
pip install -q -r requirements.txt

echo.
echo   Cafe POS  -^>  http://localhost:5000
echo   Other devices on the same Wi-Fi: http://^<this computer's IP address^>:5000
echo.
python serve.py
