import sqlite3

DB_NAME = "bot.db"


def connect():
    return sqlite3.connect(DB_NAME)


def init_db():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS warnings (
                chat_id INTEGER,
                user_id INTEGER,
                count INTEGER DEFAULT 0,
                PRIMARY KEY(chat_id, user_id)
            )
        """)


def set_setting(key, value):
    with connect() as db:
        db.execute("""
            INSERT INTO settings(key, value)
            VALUES(?, ?)
            ON CONFLICT(key)
            DO UPDATE SET value = excluded.value
        """, (key, value))


def get_setting(key, default=None):
    with connect() as db:
        result = db.execute(
            "SELECT value FROM settings WHERE key = ?",
            (key,)
        ).fetchone()

    return result[0] if result else default


def reset_setting(key):
    with connect() as db:
        db.execute(
            "DELETE FROM settings WHERE key = ?",
            (key,)
        )


def add_warning(chat_id, user_id):
    with connect() as db:
        db.execute("""
            INSERT INTO warnings(chat_id, user_id, count)
            VALUES(?, ?, 1)
            ON CONFLICT(chat_id, user_id)
            DO UPDATE SET count = count + 1
        """, (chat_id, user_id))

        result = db.execute("""
            SELECT count FROM warnings
            WHERE chat_id = ? AND user_id = ?
        """, (chat_id, user_id)).fetchone()

    return result[0] if result else 0

def save_user(chat_id, user_id, username):
    with connect() as db:
        db.execute("""
            INSERT INTO known_users(chat_id, user_id, username)
            VALUES(?, ?, ?)
            ON CONFLICT(chat_id, user_id)
            DO UPDATE SET username = excluded.username
        """, (chat_id, user_id, username.lower() if username else None))


def find_user(chat_id, username):
    username = username.lstrip("@").lower()

    with connect() as db:
        result = db.execute("""
            SELECT user_id FROM known_users
            WHERE chat_id = ? AND LOWER(username) = ?
        """, (chat_id, username)).fetchone()

    return result[0] if result else None
