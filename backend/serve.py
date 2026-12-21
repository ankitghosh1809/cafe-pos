"""Production entry point (Flask's own server is for development only):  python serve.py"""
import os

from waitress import serve

from app import app

serve(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "5000")), threads=8)
