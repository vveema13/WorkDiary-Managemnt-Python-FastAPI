"""Paths and environment. Secrets come from .env; user preferences live in the DB settings table."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = Path(os.getenv("WORKDIARY_DATA", str(BASE_DIR / "data"))).expanduser()
DB_PATH = DATA_DIR / "workdiary.db"
BACKUP_DIR = DATA_DIR / "backups"

HOST = os.getenv("WORKDIARY_HOST", "127.0.0.1")
PORT = int(os.getenv("WORKDIARY_PORT", "8765"))
BASE_URL = os.getenv("WORKDIARY_URL", f"http://localhost:{PORT}")

# Web Push (browser notifications): the server's signing key lives here, created on first use.
VAPID_KEY_PATH = DATA_DIR / "vapid_private.pem"
# Contact the browser push services see (mailto: or https:). Never a user's address.
WEBPUSH_CONTACT = os.getenv("WEBPUSH_CONTACT", "mailto:workdiary@example.com")

# Session cookies get the Secure flag when the app is served over HTTPS (set WORKDIARY_URL=https://…),
# or force it with WORKDIARY_SECURE_COOKIES=1.
SECURE_COOKIES = os.getenv("WORKDIARY_SECURE_COOKIES", "") == "1" or BASE_URL.startswith("https://")
