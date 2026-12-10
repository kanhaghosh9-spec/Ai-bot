
import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "7782541493"))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Set it in hosting variables.")
