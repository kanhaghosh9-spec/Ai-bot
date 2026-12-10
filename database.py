
import sqlite3
from datetime import date

DB_NAME = "bot.db"


def connect():
    db = sqlite3.connect(DB_NAME)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS members (
            chat_id INTEGER,
            user_id INTEGER,
            username TEXT,
            first_name TEXT,
            PRIMARY KEY(chat_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS daily_pairs (
            chat_id INTEGER,
            user_id INTEGER,
            partner_id INTEGER,
            pair_date TEXT,
            PRIMARY KEY(chat_id, user_id, pair_date)
        );

        CREATE TABLE IF NOT EXISTS marriages (
            chat_id INTEGER,
            user1 INTEGER,
            user2 INTEGER,
            married_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(chat_id, user1),
            UNIQUE(chat_id, user2)
        );

        CREATE TABLE IF NOT EXISTS warnings (
            chat_id INTEGER,
            user_id INTEGER,
            count INTEGER DEFAULT 0,
            PRIMARY KEY(chat_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """)


def save_member(chat_id, user):
    with connect() as db:
        db.execute("""
        INSERT INTO members(chat_id,user_id,username,first_name)
        VALUES(?,?,?,?)
        ON CONFLICT(chat_id,user_id) DO UPDATE SET
        username=excluded.username,
        first_name=excluded.first_name
        """, (
            chat_id,
            user.id,
            (user.username or "").lower(),
            user.first_name or "Member"
        ))


def get_members(chat_id):
    with connect() as db:
        return db.execute(
            "SELECT * FROM members WHERE chat_id=?",
            (chat_id,)
        ).fetchall()


def find_member(chat_id, username):
    username = username.lstrip("@").lower()
    with connect() as db:
        result = db.execute("""
        SELECT user_id FROM members
        WHERE chat_id=? AND username=?
        """, (chat_id, username)).fetchone()
    return result["user_id"] if result else None


def get_married_ids(chat_id):
    with connect() as db:
        rows = db.execute("""
        SELECT user1,user2 FROM marriages WHERE chat_id=?
        """, (chat_id,)).fetchall()

    return {uid for row in rows for uid in (row["user1"], row["user2"])}


def get_daily_pair(chat_id, user_id):
    today = date.today().isoformat()
    with connect() as db:
        row = db.execute("""
        SELECT partner_id FROM daily_pairs
        WHERE chat_id=? AND user_id=? AND pair_date=?
        """, (chat_id, user_id, today)).fetchone()

    return row["partner_id"] if row else None


def save_daily_pair(chat_id, user1, user2):
    today = date.today().isoformat()
    with connect() as db:
        db.execute("""
        INSERT OR REPLACE INTO daily_pairs
        VALUES(?,?,?,?)
        """, (chat_id, user1, user2, today))
        db.execute("""
        INSERT OR REPLACE INTO daily_pairs
        VALUES(?,?,?,?)
        """, (chat_id, user2, user1, today))


def create_marriage(chat_id, user1, user2):
    a, b = sorted((user1, user2))
    with connect() as db:
        db.execute("""
        INSERT INTO marriages(chat_id,user1,user2)
        VALUES(?,?,?)
        """, (chat_id, a, b))


def get_marriage(chat_id, user_id):
    with connect() as db:
        row = db.execute("""
        SELECT user1,user2 FROM marriages
        WHERE chat_id=? AND (user1=? OR user2=?)
        """, (chat_id, user_id, user_id)).fetchone()
    return row


def end_marriage(chat_id, user_id):
    with connect() as db:
        db.execute("""
        DELETE FROM marriages
        WHERE chat_id=? AND (user1=? OR user2=?)
        """, (chat_id, user_id, user_id))


def add_warning(chat_id, user_id):
    with connect() as db:
        db.execute("""
        INSERT INTO warnings(chat_id,user_id,count)
        VALUES(?,?,1)
        ON CONFLICT(chat_id,user_id)
        DO UPDATE SET count=count+1
        """, (chat_id, user_id))
        row = db.execute("""
        SELECT count FROM warnings WHERE chat_id=? AND user_id=?
        """, (chat_id, user_id)).fetchone()
    return row["count"]


def set_setting(key, value):
    with connect() as db:
        db.execute("""
        INSERT INTO settings(key,value) VALUES(?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, value))


def get_setting(key, default=None):
    with connect() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE key=?",
            (key,)
        ).fetchone()
    return row["value"] if row else default


def reset_setting(key):
    with connect() as db:
        db.execute("DELETE FROM settings WHERE key=?", (key,))
