"""Telegram group bot - consolidated main.py
Requires: python-telegram-bot==21.10
Environment: BOT_TOKEN (required), OWNER_ID (default 7782541493)

Implemented here: basic commands, pinning, purges, filters, blocklists,
antiflood detection/settings, admin listing/promotion (owner-only), dice,
kill/economy/protection, tracked name history, owner-only moderation.
"""

import asyncio
import html
import json
import logging
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import quote

from telegram import Update, ChatPermissions
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "7782541493"))
DB_PATH = os.getenv("DB_PATH", "bot_data.db")
LOG = logging.getLogger("groupbot")

if not TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing")

# ------------------------------- DATABASE -------------------------------

def connect():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def setup_db():
    with connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS members(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            first_name TEXT NOT NULL, username TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(chat_id,user_id));
        CREATE TABLE IF NOT EXISTS history(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER,
            user_id INTEGER NOT NULL, first_name TEXT, username TEXT,
            changed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS filters_data(
            chat_id INTEGER NOT NULL, trigger TEXT NOT NULL, reply TEXT NOT NULL,
            PRIMARY KEY(chat_id,trigger));
        CREATE TABLE IF NOT EXISTS blocklists(
            chat_id INTEGER NOT NULL, trigger TEXT NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY(chat_id,trigger));
        CREATE TABLE IF NOT EXISTS settings(
            chat_id INTEGER NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL,
            PRIMARY KEY(chat_id,name));
        CREATE TABLE IF NOT EXISTS economy(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            coins INTEGER NOT NULL DEFAULT 0, kills INTEGER NOT NULL DEFAULT 0,
            protection_until TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(chat_id,user_id));
        CREATE TABLE IF NOT EXISTS purge_marks(
            chat_id INTEGER NOT NULL, admin_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL, PRIMARY KEY(chat_id,admin_id));
        CREATE TABLE IF NOT EXISTS warnings(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            reason TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS marriages(
            chat_id INTEGER NOT NULL, user1 INTEGER NOT NULL, user2 INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(chat_id, user1, user2));
        CREATE TABLE IF NOT EXISTS waifu_assignments(
            user_id INTEGER PRIMARY KEY,
            waifu_name TEXT NOT NULL,
            photo_url TEXT NOT NULL,
            bond INTEGER NOT NULL,
            assigned_at TEXT NOT NULL);
        """)


def get_setting(chat_id, name, default=""):
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE chat_id=? AND name=?",
                          (chat_id, name)).fetchone()
    return row["value"] if row else default


def set_setting(chat_id, name, value):
    with connect() as con:
        con.execute("""INSERT INTO settings(chat_id,name,value) VALUES(?,?,?)
          ON CONFLICT(chat_id,name) DO UPDATE SET value=excluded.value""",
                    (chat_id, name, str(value)))


def ensure_economy(chat_id, user_id):
    with connect() as con:
        con.execute("INSERT OR IGNORE INTO economy(chat_id,user_id) VALUES(?,?)",
                    (chat_id, user_id))


def balance_of(chat_id, user_id):
    ensure_economy(chat_id, user_id)
    with connect() as con:
        row = con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?",
                          (chat_id, user_id)).fetchone()
    return row["coins"]


def is_owner(user_id):
    return bool(user_id and user_id == OWNER_ID)


# ------------------------------- PERMISSIONS -------------------------------

async def is_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id=None):
    user_id = user_id or update.effective_user.id
    if is_owner(user_id):
        return True
    try:
        member = await context.bot.get_chat_member(update.effective_chat.id, user_id)
        return member.status in ("administrator", "creator")
    except TelegramError:
        return False


async def require_admin(update, context):
    if await is_group_admin(update, context):
        return True
    if get_setting(update.effective_chat.id, "adminerror", "on") == "on":
        await update.effective_message.reply_text("❌ Only group admins can use this command.")
    return False


async def require_owner(update, context):
    if is_owner(update.effective_user.id):
        return True
    await update.effective_message.reply_text("🔒 This command is reserved for the bot owner.")
    return False


async def target_is_safe(update, target_id):
    # Moderation commands cannot target the bot or the bot owner.
    if target_id == update.get_bot().id:
        await update.effective_message.reply_text("🛡️ I cannot moderate myself.")
        return False
    if target_id == OWNER_ID:
        await update.effective_message.reply_text("🛡️ The bot owner is protected from moderation.")
        return False
    return True


async def owner_moderation_guard(update, context, target_id=None):
    # Group admins and the bot owner may moderate regular members.
    if not await is_group_admin(update, context):
        await update.effective_message.reply_text("❌ Only group admins and the bot owner can use moderation commands.")
        return False
    if target_id is not None:
        if not await target_is_safe(update, target_id):
            return False
        if not is_owner(update.effective_user.id):
            try:
                member = await context.bot.get_chat_member(update.effective_chat.id, target_id)
                if member.status in ("administrator", "creator"):
                    await update.effective_message.reply_text("🛡️ Admins cannot moderate other group admins or the bot owner.")
                    return False
            except TelegramError:
                await update.effective_message.reply_text("I cannot verify that user in this group.")
                return False
    return True


# ------------------------------- HELPERS -------------------------------

async def get_target_user(update, context):
    msg = update.effective_message
    if msg.reply_to_message and msg.reply_to_message.from_user:
        return msg.reply_to_message.from_user
    if not context.args:
        return None
    arg = context.args[0]
    if arg.isdigit():
        try:
            return (await context.bot.get_chat_member(update.effective_chat.id, int(arg))).user
        except TelegramError:
            return None
    if arg.startswith("@"):
        with connect() as con:
            row = con.execute("SELECT user_id FROM members WHERE chat_id=? AND LOWER(username)=?",
                              (update.effective_chat.id, arg[1:].lower())).fetchone()
        if row:
            try:
                return (await context.bot.get_chat_member(update.effective_chat.id, row["user_id"])).user
            except TelegramError:
                return None
    return None


def parse_duration(value):
    match = re.fullmatch(r"(\d+)([smhd])", value.lower())
    if not match:
        return None
    return int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]


def parse_yes_no(value):
    value = value.lower()
    if value in ("yes", "on"):
        return "on"
    if value in ("no", "off"):
        return "off"
    return None


async def track_user(update, context):
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or user.is_bot:
        return
    name, username = user.full_name, user.username or ""
    now = datetime.now(timezone.utc).isoformat()
    with connect() as con:
        old = con.execute("SELECT first_name,username FROM members WHERE chat_id=? AND user_id=?",
                          (chat.id, user.id)).fetchone()
        if old and (old["first_name"] != name or old["username"] != username):
            con.execute("INSERT INTO history(chat_id,user_id,first_name,username,changed_at) VALUES(?,?,?,?,?)",
                        (chat.id, user.id, old["first_name"], old["username"], now))
        con.execute("""INSERT INTO members(chat_id,user_id,first_name,username) VALUES(?,?,?,?)
          ON CONFLICT(chat_id,user_id) DO UPDATE SET first_name=excluded.first_name, username=excluded.username""",
                    (chat.id, user.id, name, username))


async def send_moderation_action(context, chat_id, user_id, action, reason=""):
    """Moderation engine; caller must have authorized the action."""
    parts = action.split()
    mode = parts[0].lower() if parts else ""
    duration = parse_duration(parts[1]) if len(parts) > 1 else None
    try:
        if mode == "ban":
            await context.bot.ban_chat_member(chat_id, user_id)
        elif mode == "kick":
            await context.bot.ban_chat_member(chat_id, user_id)
            await context.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
        elif mode == "mute":
            await context.bot.restrict_chat_member(chat_id, user_id,
                ChatPermissions(can_send_messages=False))
        elif mode == "tban" and duration:
            await context.bot.ban_chat_member(chat_id, user_id,
                until_date=datetime.now(timezone.utc) + timedelta(seconds=duration))
        elif mode == "tmute" and duration:
            await context.bot.restrict_chat_member(chat_id, user_id,
                ChatPermissions(can_send_messages=False),
                until_date=datetime.now(timezone.utc) + timedelta(seconds=duration))
        elif mode == "warn":
            with connect() as con:
                con.execute("INSERT INTO warnings VALUES(?,?,?,?)",
                    (chat_id, user_id, reason or "No reason", datetime.now(timezone.utc).isoformat()))
            await context.bot.send_message(chat_id, f"⚠️ User {user_id} warned: {reason or 'No reason'}")
    except TelegramError as exc:
        LOG.warning("Moderation action failed: %s", exc)


# ------------------------------- BASIC -------------------------------

async def start(update, context):
    await update.effective_message.reply_text("Hello! I'm online. Use /help to see commands.")


async def help_command(update, context):
    await update.effective_message.reply_text(
        "📌 PIN: /pinned /pin /permapin /unpin /unpinall /antichannelpin /cleanlinked\n"
        "🧹 PURGE: /purge /spurge /del /purgefrom /purgeto\n"
        "💬 FILTERS: /filter /filters /stop /stopall\n"
        "🚫 BLOCKLIST: /addblocklist /rmblocklist /unblocklistall /blocklist /blocklistmode /blocklistdelete /setblocklistreason /resetblocklistreason\n"
        "🌊 FLOOD: /flood /setflood /setfloodtimer /floodmode /clearflood\n"
        "👮 ADMIN: /promote /demote /adminlist /admincache /anonadmin /adminerror\n"
        "🎮 ECONOMY: /dice /kill /bal /protect /killtop /addcoins (owner only)\n"
        "🌸 SOCIAL: /waifu /marry /marriages\n"
        "👤 HISTORY: /allhistory\n"
        "🛡️ MODERATION: /ban /kick /mute /unmute /unban /warn /warnings (admins + owner)"
    )


async def id_command(update, context):
    await update.effective_message.reply_text(
        f"User ID: {update.effective_user.id}\nChat ID: {update.effective_chat.id}")


# ------------------------------- PIN -------------------------------

async def pinned(update, context):
    try:
        chat = await context.bot.get_chat(update.effective_chat.id)
        msg = chat.pinned_message
        if not msg:
            await update.effective_message.reply_text("No pinned message.")
        else:
            await update.effective_message.reply_text((msg.text or msg.caption or "Pinned media")[:3500])
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Couldn't get pinned message: {exc}")


async def pin(update, context):
    if not await require_admin(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Reply to a message and use /pin [loud|notify]."); return
    loud = bool(context.args and context.args[0].lower() in ("loud", "notify"))
    try:
        await msg.reply_to_message.pin(disable_notification=not loud)
        await msg.reply_text("📌 Pinned.")
    except TelegramError as exc:
        await msg.reply_text(f"Pin failed: {exc}")


async def permapin(update, context):
    if not await require_admin(update, context): return
    text = update.effective_message.text.partition(" ")[2].strip()
    if not text:
        await update.effective_message.reply_text("Usage: /permapin your message"); return
    try:
        sent = await context.bot.send_message(update.effective_chat.id, text)
        await sent.pin()
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Couldn't pin: {exc}")


async def unpin(update, context):
    if not await require_admin(update, context): return
    msg = update.effective_message
    try:
        if msg.reply_to_message:
            await context.bot.unpin_chat_message(update.effective_chat.id, msg.reply_to_message.message_id)
        else:
            await context.bot.unpin_chat_message(update.effective_chat.id)
        await msg.reply_text("📌 Unpinned.")
    except TelegramError as exc:
        await msg.reply_text(f"Unpin failed: {exc}")


async def unpinall(update, context):
    if not await require_admin(update, context): return
    try:
        await context.bot.unpin_all_chat_messages(update.effective_chat.id)
        await update.effective_message.reply_text("All messages unpinned.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Unpin all failed: {exc}")


async def pin_toggle(update, context, key):
    if not await require_admin(update, context): return
    chat_id = update.effective_chat.id
    if not context.args:
        await update.effective_message.reply_text(f"{key}: {get_setting(chat_id, key, 'off')}"); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(chat_id, key, value)
    await update.effective_message.reply_text(f"{key} set to {value}.")


async def antichannelpin(update, context): await pin_toggle(update, context, "antichannelpin")
async def cleanlinked(update, context): await pin_toggle(update, context, "cleanlinked")


# ------------------------------- PURGES -------------------------------

async def delete_range(context, chat_id, start_id, end_id):
    if end_id < start_id: return 0
    deleted = 0
    # Telegram only permits deletion of recent messages; attempt each ID safely.
    for mid in range(start_id, end_id + 1):
        try:
            await context.bot.delete_message(chat_id, mid)
            deleted += 1
        except (BadRequest, Forbidden):
            pass
        except TelegramError:
            pass
    return deleted


async def purge_common(update, context, silent=False):
    if not await require_admin(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Reply to the first message to purge."); return
    start = msg.reply_to_message.message_id
    if context.args:
        try:
            count = int(context.args[0])
            if count < 1: raise ValueError
        except ValueError:
            await msg.reply_text("Usage: /purge or /purge 20"); return
        end = start + count
    else:
        end = msg.message_id - 1
    deleted = await delete_range(context, update.effective_chat.id, start, end)
    if not silent:
        confirmation = await context.bot.send_message(update.effective_chat.id, f"🧹 Deleted {deleted} messages.")
        context.application.create_task(delete_later(context, update.effective_chat.id, confirmation.message_id))


async def delete_later(context, chat_id, message_id):
    await asyncio.sleep(4)
    try: await context.bot.delete_message(chat_id, message_id)
    except TelegramError: pass


async def purge(update, context): await purge_common(update, context, False)
async def spurge(update, context): await purge_common(update, context, True)


async def del_command(update, context):
    if not await require_admin(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Reply to a message and use /del."); return
    try:
        await msg.reply_to_message.delete()
        await msg.delete()
    except TelegramError as exc:
        await msg.reply_text(f"Delete failed: {exc}")


async def purgefrom(update, context):
    if not await require_admin(update, context): return
    if not update.effective_message.reply_to_message:
        await update.effective_message.reply_text("Reply to the starting message."); return
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO purge_marks VALUES(?,?,?)",
            (update.effective_chat.id, update.effective_user.id,
             update.effective_message.reply_to_message.message_id))
    await update.effective_message.reply_text("Starting message marked.")


async def purgeto(update, context):
    if not await require_admin(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Reply to the ending message."); return
    with connect() as con:
        row = con.execute("SELECT message_id FROM purge_marks WHERE chat_id=? AND admin_id=?",
            (update.effective_chat.id, update.effective_user.id)).fetchone()
    if not row:
        await msg.reply_text("Use /purgefrom first."); return
    deleted = await delete_range(context, update.effective_chat.id, row["message_id"], msg.reply_to_message.message_id)
    with connect() as con:
        con.execute("DELETE FROM purge_marks WHERE chat_id=? AND admin_id=?",
            (update.effective_chat.id, update.effective_user.id))
    await msg.reply_text(f"Deleted {deleted} messages.")


# ------------------------------- FILTERS -------------------------------

async def filter_add(update, context):
    if not await require_admin(update, context): return
    raw = update.effective_message.text.partition(" ")[2].strip()
    match = re.match(r'^"(.+?)"\s+(.+)$', raw, re.S)
    if match:
        trigger, reply = match.groups()
    else:
        parts = raw.split(maxsplit=1)
        if len(parts) != 2:
            await update.effective_message.reply_text('Usage: /filter hello Hello!\nMultiword: /filter "hello there" Hi!'); return
        trigger, reply = parts
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO filters_data VALUES(?,?,?)",
            (update.effective_chat.id, trigger.casefold(), reply))
    await update.effective_message.reply_text(f"Filter added: {trigger}")


async def filters_list(update, context):
    with connect() as con:
        rows = con.execute("SELECT trigger,reply FROM filters_data WHERE chat_id=? ORDER BY trigger",
            (update.effective_chat.id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No filters found."); return
    await update.effective_message.reply_text("\n".join(f"• {r['trigger']} → {r['reply']}" for r in rows)[:4000])


async def filter_stop(update, context):
    if not await require_admin(update, context): return
    trigger = " ".join(context.args).strip().strip('"').casefold()
    if not trigger:
        await update.effective_message.reply_text("Usage: /stop trigger"); return
    with connect() as con:
        con.execute("DELETE FROM filters_data WHERE chat_id=? AND trigger=?", (update.effective_chat.id, trigger))
    await update.effective_message.reply_text("Filter removed.")


async def filter_stopall(update, context):
    if not await require_admin(update, context): return
    with connect() as con:
        con.execute("DELETE FROM filters_data WHERE chat_id=?", (update.effective_chat.id,))
    await update.effective_message.reply_text("All filters removed.")


# ------------------------------- BLOCKLIST -------------------------------

def wildcard_regex(trigger):
    out, i = "", 0
    while i < len(trigger):
        if trigger[i:i+2] == "**": out += r"[\s\S]*"; i += 2
        elif trigger[i] == "*": out += r"\S*"; i += 1
        elif trigger[i] == "?": out += r"\S"; i += 1
        else: out += re.escape(trigger[i]); i += 1
    return re.compile(out, re.I)


async def addblocklist(update, context):
    if not await require_admin(update, context): return
    raw = update.effective_message.text.partition(" ")[2].strip()
    match = re.match(r'^"(.+?)"\s+(.+)$', raw, re.S)
    if match: trigger, reason = match.groups()
    else:
        parts = raw.split(maxsplit=1)
        if len(parts) != 2:
            await update.effective_message.reply_text('Usage: /addblocklist word reason\nUse quotes for phrases.'); return
        trigger, reason = parts
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO blocklists VALUES(?,?,?)",
            (update.effective_chat.id, trigger.casefold(), reason))
    await update.effective_message.reply_text("Blocklist trigger added.")


async def rmblocklist(update, context):
    if not await require_admin(update, context): return
    trigger = " ".join(context.args).strip().strip('"').casefold()
    with connect() as con:
        con.execute("DELETE FROM blocklists WHERE chat_id=? AND trigger=?", (update.effective_chat.id, trigger))
    await update.effective_message.reply_text("Blocklist trigger removed.")


async def unblocklistall(update, context):
    if not await require_admin(update, context): return
    member = await context.bot.get_chat_member(update.effective_chat.id, update.effective_user.id)
    if member.status != "creator":
        await update.effective_message.reply_text("Only the group creator can clear all blocklists."); return
    with connect() as con:
        con.execute("DELETE FROM blocklists WHERE chat_id=?", (update.effective_chat.id,))
    await update.effective_message.reply_text("All blocklists removed.")


async def blocklist(update, context):
    with connect() as con:
        rows = con.execute("SELECT trigger,reason FROM blocklists WHERE chat_id=?", (update.effective_chat.id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No blocklist triggers."); return
    await update.effective_message.reply_text("\n".join(f"• {r['trigger']} — {r['reason']}" for r in rows)[:4000])


async def blocklistmode(update, context):
    if not await require_admin(update, context): return
    allowed = {"nothing", "ban", "mute", "kick", "warn", "tban", "tmute"}
    if not context.args:
        await update.effective_message.reply_text("Mode: " + get_setting(update.effective_chat.id, "blocklistmode", "nothing")); return
    mode = context.args[0].lower()
    if mode not in allowed:
        await update.effective_message.reply_text("Choose nothing/ban/mute/kick/warn/tban/tmute."); return
    duration = context.args[1] if len(context.args) > 1 else ""
    if mode in ("tban", "tmute") and not parse_duration(duration):
        await update.effective_message.reply_text("Timed mode needs a duration, e.g. /blocklistmode tmute 1h."); return
    set_setting(update.effective_chat.id, "blocklistmode", f"{mode} {duration}".strip())
    await update.effective_message.reply_text("Blocklist mode updated. Automatic moderation remains owner-only.")


async def blocklistdelete(update, context):
    if not await require_admin(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Delete: " + get_setting(update.effective_chat.id, "blocklistdelete", "on")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "blocklistdelete", value)
    await update.effective_message.reply_text("Blocklist deletion setting updated.")


async def setblocklistreason(update, context):
    if not await require_admin(update, context): return
    reason = update.effective_message.text.partition(" ")[2].strip()
    if not reason:
        await update.effective_message.reply_text("Usage: /setblocklistreason reason"); return
    set_setting(update.effective_chat.id, "blockreason", reason)
    await update.effective_message.reply_text("Default blocklist reason updated.")


async def resetblocklistreason(update, context):
    if not await require_admin(update, context): return
    set_setting(update.effective_chat.id, "blockreason", "Blocklist violation")
    await update.effective_message.reply_text("Default reason reset.")


# ------------------------------- ANTIFLOOD -------------------------------

async def flood(update, context):
    chat = update.effective_chat.id
    await update.effective_message.reply_text(
        f"Flood limit: {get_setting(chat, 'flood', 'off')}\n"
        f"Timed flood: {get_setting(chat, 'floodtimer', 'off')}\n"
        f"Action: {get_setting(chat, 'floodmode', 'mute 1h')}\n"
        f"Clear messages: {get_setting(chat, 'clearflood', 'off')}"
    )


async def setflood(update, context):
    if not await require_admin(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Usage: /setflood 7 or /setflood off"); return
    value = context.args[0].lower()
    if value in ("off", "no", "0"): value = "off"
    elif not value.isdigit() or int(value) < 2:
        await update.effective_message.reply_text("Enter 2 or more, or off."); return
    set_setting(update.effective_chat.id, "flood", value)
    await update.effective_message.reply_text(f"Flood limit set to {value}.")


async def setfloodtimer(update, context):
    if not await require_admin(update, context): return
    if not context.args or context.args[0].lower() in ("off", "no"):
        set_setting(update.effective_chat.id, "floodtimer", "off")
        await update.effective_message.reply_text("Timed flood disabled."); return
    if len(context.args) != 2 or not context.args[0].isdigit() or not parse_duration(context.args[1]):
        await update.effective_message.reply_text("Usage: /setfloodtimer 10 30s"); return
    set_setting(update.effective_chat.id, "floodtimer", f"{int(context.args[0])} {parse_duration(context.args[1])}")
    await update.effective_message.reply_text("Timed flood setting updated.")


async def floodmode(update, context):
    if not await require_admin(update, context): return
    allowed = {"ban", "mute", "kick", "tban", "tmute"}
    if not context.args or context.args[0].lower() not in allowed:
        await update.effective_message.reply_text("Usage: /floodmode ban/mute/kick/tban/tmute [duration]"); return
    mode = context.args[0].lower()
    duration = context.args[1] if len(context.args) > 1 else "1h"
    if mode in ("tban", "tmute") and not parse_duration(duration):
        await update.effective_message.reply_text("Invalid duration, e.g. 3d."); return
    set_setting(update.effective_chat.id, "floodmode", f"{mode} {duration}")
    await update.effective_message.reply_text("Flood action setting updated. Automatic moderation is owner-only.")


async def clearflood(update, context):
    if not await require_admin(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Clear flood: " + get_setting(update.effective_chat.id, "clearflood", "off")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "clearflood", value)
    await update.effective_message.reply_text("Flood deletion setting updated.")


# ------------------------------- ADMIN MANAGEMENT -------------------------------

async def promote(update, context):
    if not await require_owner(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, user.id,
            can_manage_chat=True, can_delete_messages=True, can_restrict_members=True,
            can_invite_users=True, can_pin_messages=True)
        await update.effective_message.reply_text("User promoted.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Promote failed: {exc}")


async def demote(update, context):
    if not await require_owner(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, user.id,
            can_manage_chat=False, can_delete_messages=False, can_manage_video_chats=False,
            can_restrict_members=False, can_promote_members=False, can_change_info=False,
            can_invite_users=False, can_pin_messages=False, can_post_messages=False,
            can_edit_messages=False)
        await update.effective_message.reply_text("User demoted.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Demote failed: {exc}")


async def adminlist(update, context):
    try:
        admins = await context.bot.get_chat_administrators(update.effective_chat.id)
        lines = [f"• {html.escape(a.user.full_name)} — <code>{a.user.id}</code>" for a in admins]
        await update.effective_message.reply_text("👮 Admins:\n" + "\n".join(lines), parse_mode="HTML")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Couldn't get admins: {exc}")


async def admincache(update, context):
    if not await require_admin(update, context): return
    try:
        admins = await context.bot.get_chat_administrators(update.effective_chat.id)
        context.chat_data["admin_cache"] = {a.user.id for a in admins}
        await update.effective_message.reply_text("Admin cache refreshed.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Error: {exc}")


async def anonadmin(update, context):
    if not await require_owner(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Anonymous admin: " + get_setting(update.effective_chat.id, "anonadmin", "off")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "anonadmin", value)
    await update.effective_message.reply_text("Setting saved. Anonymous admin identity cannot be verified through Bot API.")


async def adminerror(update, context):
    if not await require_owner(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Admin errors: " + get_setting(update.effective_chat.id, "adminerror", "on")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "adminerror", value)
    await update.effective_message.reply_text("Setting saved.")


# ------------------------------- DICE / ECONOMY -------------------------------

async def dice(update, context):
    await update.effective_message.reply_text(f"🎲 You rolled: {random.randint(0, 6)}")


async def is_protected(chat_id, user_id):
    ensure_economy(chat_id, user_id)
    with connect() as con:
        row = con.execute("SELECT protection_until FROM economy WHERE chat_id=? AND user_id=?",
                          (chat_id, user_id)).fetchone()
    if not row or not row["protection_until"]: return False
    try:
        return datetime.fromisoformat(row["protection_until"]) > datetime.now(timezone.utc)
    except ValueError:
        return False


async def kill(update, context):
    # A harmless in-chat game command available to group members.
    chat_id, killer = update.effective_chat.id, update.effective_user
    target = await get_target_user(update, context)
    if target is None:
        with connect() as con:
            rows = con.execute(
                "SELECT user_id FROM members WHERE chat_id=? AND user_id!=?",
                (chat_id, killer.id)
            ).fetchall()
        candidates = []
        for row in rows:
            uid = row["user_id"]
            try:
                member = await context.bot.get_chat_member(chat_id, uid)
                if member.status in ("left", "kicked") or member.user.is_bot:
                    continue
                if member.status in ("administrator", "creator") and uid != OWNER_ID:
                    continue
                candidates.append(member.user)
            except TelegramError:
                continue
        # Owner can be selected as a target only if they are not a group admin.
        if not candidates:
            await update.effective_message.reply_text("No eligible tracked players found.")
            return
        target = random.choice(candidates)

    if target.id == killer.id:
        await update.effective_message.reply_text("You cannot target yourself!")
        return
    if target.is_bot:
        await update.effective_message.reply_text("🤖 Bots cannot be targeted.")
        return

    try:
        target_member = await context.bot.get_chat_member(chat_id, target.id)
    except TelegramError:
        await update.effective_message.reply_text("I cannot verify that player in this group.")
        return
    if target_member.status in ("left", "kicked"):
        await update.effective_message.reply_text("That player is not in this group.")
        return
    if target_member.status in ("administrator", "creator") and target.id != OWNER_ID:
        await update.effective_message.reply_text("🛡️ Group admins cannot be targeted by /kill.")
        return
    if await is_protected(chat_id, target.id):
        await update.effective_message.reply_text(f"🛡️ {target.full_name} is protected for now!")
        return

    reward = random.randint(150, 200)
    ensure_economy(chat_id, killer.id)
    with connect() as con:
        con.execute(
            "UPDATE economy SET kills=kills+1, coins=coins+? WHERE chat_id=? AND user_id=?",
            (reward, chat_id, killer.id)
        )
    await update.effective_message.reply_text(
        f"💀 {html.escape(killer.first_name)} knocked out {html.escape(target.first_name)}!\n"
        f"🏆 Reward: +{reward} coins\n💰 Balance: {balance_of(chat_id, killer.id)} coins",
        parse_mode="HTML"
    )


async def protect(update, context):
    chat_id, user_id = update.effective_chat.id, update.effective_user.id
    ensure_economy(chat_id, user_id)
    if await is_protected(chat_id, user_id):
        await update.effective_message.reply_text("🛡️ You are already protected!"); return
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?",
                          (chat_id, user_id)).fetchone()
        if row["coins"] < 500:
            con.rollback()
            await update.effective_message.reply_text(f"You need 500 coins. Your balance: {row['coins']}."); return
        expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
        con.execute("UPDATE economy SET coins=coins-500, protection_until=? WHERE chat_id=? AND user_id=?",
                    (expires, chat_id, user_id))
        con.commit()
    await update.effective_message.reply_text("🛡️ Protection activated for 24 hours. 500 coins deducted.")


async def bal(update, context):
    target = await get_target_user(update, context)
    user = target or update.effective_user
    amount = balance_of(update.effective_chat.id, user.id)
    await update.effective_message.reply_text(f"💰 {user.full_name}: {amount} coins")


async def killtop(update, context):
    with connect() as con:
        rows = con.execute("SELECT user_id,kills FROM economy WHERE chat_id=? ORDER BY kills DESC LIMIT 10",
                           (update.effective_chat.id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No kills recorded yet."); return
    lines = ["🏆 KILL LEADERBOARD"]
    for i, row in enumerate(rows, 1):
        try: name = (await context.bot.get_chat(row["user_id"])).first_name
        except TelegramError: name = str(row["user_id"])
        lines.append(f"{i}. {name} — {row['kills']} kills")
    await update.effective_message.reply_text("\n".join(lines))


# ------------------------------- HISTORY -------------------------------

async def allhistory(update, context):
    target = await get_target_user(update, context)
    if target: user_id = target.id
    elif context.args and context.args[0].isdigit(): user_id = int(context.args[0])
    else: user_id = update.effective_user.id
    with connect() as con:
        current = con.execute("SELECT first_name,username FROM members WHERE user_id=? ORDER BY rowid DESC LIMIT 1",
                              (user_id,)).fetchone()
        rows = con.execute("SELECT first_name,username,changed_at FROM history WHERE user_id=? ORDER BY id DESC LIMIT 25",
                           (user_id,)).fetchall()
    lines = [f"👤 History for ID: {user_id}"]
    if current: lines.append(f"Current: {current['first_name']} | @{current['username'] or 'none'}")
    if rows:
        lines.append("Previous records:")
        lines.extend(f"• {r['first_name']} | @{r['username'] or 'none'} | {r['changed_at'][:10]}" for r in rows)
    else: lines.append("No previous changes recorded.")
    lines.append("\nHistory only covers changes observed after this bot began tracking the user.")
    await update.effective_message.reply_text("\n".join(lines)[:4000])


# ------------------------------- OWNER MODERATION -------------------------------

async def ban(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide ID/@username."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await update.effective_message.reply_text("User banned.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Ban failed: {exc}")


async def kick(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide ID/@username."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await context.bot.unban_chat_member(update.effective_chat.id, user.id, only_if_banned=True)
        await update.effective_message.reply_text("User kicked.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Kick failed: {exc}")


async def mute(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide ID/@username."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.restrict_chat_member(update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=False))
        await update.effective_message.reply_text("User muted.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Mute failed: {exc}")


async def unmute(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide ID/@username."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.restrict_chat_member(update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=True, can_send_audios=True,
                can_send_documents=True, can_send_photos=True, can_send_videos=True,
                can_send_video_notes=True, can_send_voice_notes=True, can_send_polls=True,
                can_send_other_messages=True, can_add_web_page_previews=True))
        await update.effective_message.reply_text("User unmuted.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Unmute failed: {exc}")


async def unban(update, context):
    if not await require_admin(update, context): return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /unban USER_ID"); return
    uid = int(context.args[0])
    if not await target_is_safe(update, uid): return
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, uid, only_if_banned=True)
        await update.effective_message.reply_text("User unbanned.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Unban failed: {exc}")



async def warn(update, context):
    user = await get_target_user(update, context)

    if not user:
        await update.effective_message.reply_text(
            "Reply to a user or provide ID/@username."
        )
        return

    if not await owner_moderation_guard(update, context, user.id):
        return

    reason = " ".join(context.args) or "No reason provided"
    chat_id = update.effective_chat.id

    with connect() as con:
        con.execute(
            "INSERT INTO warnings(chat_id,user_id,reason,created_at) VALUES(?,?,?,?)",
            (chat_id, user.id, reason,
             datetime.now(timezone.utc).isoformat())
        )

        count = con.execute(
            "SELECT COUNT(*) AS total FROM warnings WHERE chat_id=? AND user_id=?",
            (chat_id, user.id)
        ).fetchone()["total"]

    if count >= 3:
        try:
            await context.bot.ban_chat_member(chat_id, user.id)
            await update.effective_message.reply_text(
                f"🚫 {user.full_name} has received {count} warnings and is now banned."
            )
        except TelegramError as exc:
            await update.effective_message.reply_text(
                f"⚠️ Warning {count} saved, but ban failed: {exc}"
            )
    else:
        await update.effective_message.reply_text(
            f"⚠️ {user.full_name} warned!\n"
            f"Warnings: {count}/3\nReason: {reason}"
        )


async def warnings(update, context):
    user = await get_target_user(update, context) or update.effective_user
    with connect() as con:
        rows = con.execute("SELECT reason,created_at FROM warnings WHERE chat_id=? AND user_id=? ORDER BY rowid DESC LIMIT 20",
                           (update.effective_chat.id, user.id)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No warnings found."); return
    await update.effective_message.reply_text("Warnings:\n" + "\n".join(f"• {r['reason']} ({r['created_at'][:10]})" for r in rows))



# ------------------------------- SOCIAL / EXTRA COMMANDS -------------------------------

WAIFU_CHARACTER_POOL = [
    "Rem", "Zero Two", "Hinata Hyuga", "Mikasa Ackerman",
    "Nezuko Kamado", "Nami", "Asuna Yuuki", "Sakura Haruno",
    "Marin Kitagawa", "Mai Sakurajima", "Violet Evergarden",
    "Emilia", "Yor Forger", "Shinobu Kocho", "Chika Fujiwara",
]


def fetch_waifu_data():
    """Fetch a named anime character and their profile image from Jikan."""
    character_query = random.choice(WAIFU_CHARACTER_POOL)
    api_url = f"https://api.jikan.moe/v4/characters?q={quote(character_query)}&limit=1"
    request = Request(api_url, headers={"User-Agent": "AiGroupBot/1.0"})
    with urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))

    results = payload.get("data") or []
    if not results:
        raise ValueError("No character result was returned.")

    character = results[0]
    name = character.get("name") or character_query
    images = character.get("images") or {}
    photo_url = (images.get("webp") or {}).get("image_url") or (images.get("jpg") or {}).get("image_url")
    if not photo_url or not photo_url.startswith("https://"):
        raise ValueError("The character profile image is unavailable.")
    return name, photo_url


async def waifu(update, context):
    user = update.effective_user
    now = datetime.now(timezone.utc)
    assignment = None

    # A user's assignment is shared across groups and stays unchanged for 12 hours.
    with connect() as con:
        assignment = con.execute(
            "SELECT waifu_name,photo_url,bond,assigned_at FROM waifu_assignments WHERE user_id=?",
            (user.id,)
        ).fetchone()

    if assignment:
        try:
            assigned_at = datetime.fromisoformat(assignment["assigned_at"])
            if assigned_at.tzinfo is None:
                assigned_at = assigned_at.replace(tzinfo=timezone.utc)
            if now - assigned_at < timedelta(hours=12):
                waifu_name = assignment["waifu_name"]
                photo_url = assignment["photo_url"]
                bond = assignment["bond"]
            else:
                assignment = None
        except (TypeError, ValueError):
            assignment = None

    if not assignment:
        try:
            waifu_name, photo_url = await asyncio.to_thread(fetch_waifu_data)
            bond = random.randint(1, 100)
            with connect() as con:
                con.execute(
                    """INSERT INTO waifu_assignments(user_id,waifu_name,photo_url,bond,assigned_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(user_id) DO UPDATE SET
                       waifu_name=excluded.waifu_name, photo_url=excluded.photo_url,
                       bond=excluded.bond, assigned_at=excluded.assigned_at""",
                    (user.id, waifu_name, photo_url, bond, now.isoformat())
                )
        except Exception as exc:
            LOG.warning("Waifu request failed: %s", exc)
            await update.effective_message.reply_text(
                "Waifu service is unavailable right now. Please try again later."
            )
            return

    user_tag = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'
    caption = (
        f"🌸 Today your waifu: <b>{html.escape(waifu_name)}</b>\n"
        f"👤 User: {user_tag}\n"
        f"💗 Bond: <b>{bond}/100</b>\n"
        "⏳ Your waifu refreshes in 12 hours."
    )
    try:
        await update.effective_message.reply_photo(
            photo=photo_url,
            caption=caption,
            parse_mode="HTML"
        )
    except TelegramError as exc:
        LOG.warning("Could not send waifu profile photo: %s", exc)
        await update.effective_message.reply_text(
            caption, parse_mode="HTML", disable_web_page_preview=False
        )


async def marry(update, context):
    user1 = update.effective_user
    target = await get_target_user(update, context)
    if not target:
        await update.effective_message.reply_text(
            "Usage: reply to a member with /marry, or use /marry @username."
        )
        return
    if target.id == user1.id:
        await update.effective_message.reply_text("You cannot marry yourself 😅")
        return
    if target.is_bot:
        await update.effective_message.reply_text("Bots cannot be married.")
        return

    chat_id = update.effective_chat.id
    a, b = sorted((user1.id, target.id))
    with connect() as con:
        existing = con.execute(
            "SELECT user1,user2 FROM marriages WHERE chat_id=? AND (user1=? OR user2=? OR user1=? OR user2=?)",
            (chat_id, user1.id, user1.id, target.id, target.id)
        ).fetchone()
        if existing:
            await update.effective_message.reply_text(
                "💍 One of these members is already listed in a group marriage."
            )
            return
        con.execute(
            "INSERT INTO marriages(chat_id,user1,user2,created_at) VALUES(?,?,?,?)",
            (chat_id, a, b, datetime.now(timezone.utc).isoformat())
        )
    await update.effective_message.reply_text(
        f"💍 {user1.full_name} and {target.full_name} are now married in this group's fun marriage list!"
    )


async def marriages(update, context):
    chat_id = update.effective_chat.id
    with connect() as con:
        rows = con.execute(
            "SELECT user1,user2,created_at FROM marriages WHERE chat_id=? ORDER BY created_at DESC LIMIT 50",
            (chat_id,)
        ).fetchall()
    if not rows:
        await update.effective_message.reply_text("💍 No marriages recorded in this group yet.")
        return

    lines = ["💍 **Group Marriages**"]
    for row in rows:
        names = []
        for uid in (row["user1"], row["user2"]):
            with connect() as con:
                member = con.execute(
                    "SELECT first_name,username FROM members WHERE chat_id=? AND user_id=?",
                    (chat_id, uid)
                ).fetchone()
            if member:
                names.append("@" + member["username"] if member["username"] else member["first_name"])
            else:
                names.append(f"User {uid}")
        lines.append(f"• {names[0]} ❤️ {names[1]}")
    await update.effective_message.reply_text("\n".join(lines))


async def addcoins(update, context):
    if not await require_owner(update, context):
        return

    target = await get_target_user(update, context)
    amount_arg = None
    if update.effective_message.reply_to_message:
        if context.args:
            amount_arg = context.args[0]
    elif len(context.args) >= 2:
        amount_arg = context.args[1]

    if not target or not amount_arg or not amount_arg.isdigit():
        await update.effective_message.reply_text(
            "Usage: reply to a user with /addcoins AMOUNT, or /addcoins USER_ID AMOUNT."
        )
        return

    amount = int(amount_arg)
    if amount <= 0 or amount > 1_000_000_000:
        await update.effective_message.reply_text("Amount must be between 1 and 1,000,000,000.")
        return

    chat_id = update.effective_chat.id
    ensure_economy(chat_id, target.id)
    with connect() as con:
        con.execute(
            "UPDATE economy SET coins=coins+? WHERE chat_id=? AND user_id=?",
            (amount, chat_id, target.id)
        )
    await update.effective_message.reply_text(
        f"💰 Added {amount} coins to {target.full_name}. New balance: {balance_of(chat_id, target.id)}."
    )


# ------------------------------- MESSAGE HANDLER -------------------------------

async def process_message(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not user or not chat or user.is_bot: return
    await track_user(update, context)
    text = msg.text or msg.caption or ""
    if not text: return

    # Do not apply text filters to commands.
    if text.startswith("/"): return

    # Per-user rolling flood window (10 seconds).
    now = time.monotonic()
    key = (chat.id, user.id)
    buckets = context.application.bot_data.setdefault("flood_buckets", {})
    times = [t for t in buckets.get(key, []) if now - t <= 10]
    times.append(now)
    buckets[key] = times

    triggered = False
    try:
        limit = int(get_setting(chat.id, "flood", "off"))
        if limit >= 2 and len(times) >= limit: triggered = True
    except ValueError:
        pass
    timer = get_setting(chat.id, "floodtimer", "off")
    if timer != "off":
        parts = timer.split()
        if len(parts) == 2:
            try:
                if len(times) >= int(parts[0]) and int(parts[1]) <= 10: triggered = True
            except ValueError: pass

    if triggered:
        buckets[key] = []
        if get_setting(chat.id, "clearflood", "off") == "on":
            try: await msg.delete()
            except TelegramError: pass
        # Auto-punishments are deliberately disabled: only the bot owner may
        # perform moderation, and a normal member message cannot authorize it.
        if is_owner(user.id):
            mode = get_setting(chat.id, "floodmode", "mute 1h")
            await send_moderation_action(context, chat.id, user.id, mode, "Antiflood")
        else:
            await msg.reply_text("🌊 Flood detected. Messages were counted; owner-only moderation is not enabled automatically.")
        return

    with connect() as con:
        filter_rows = con.execute("SELECT trigger,reply FROM filters_data WHERE chat_id=?", (chat.id,)).fetchall()
    lower = text.casefold()
    for row in filter_rows:
        if row["trigger"].casefold() in lower:
            await msg.reply_text(row["reply"])
            break

    with connect() as con:
        block_rows = con.execute("SELECT trigger,reason FROM blocklists WHERE chat_id=?", (chat.id,)).fetchall()
    for row in block_rows:
        if wildcard_regex(row["trigger"]).search(lower):
            if get_setting(chat.id, "blocklistdelete", "on") == "on":
                try: await msg.delete()
                except TelegramError: pass
            # No automated ban/mute/kick: moderation remains owner-only.
            if get_setting(chat.id, "blocklistmode", "nothing").split()[0] == "warn":
                await context.bot.send_message(chat.id, f"⚠️ Blocklist match: {row['reason'] or get_setting(chat.id, 'blockreason', 'Blocklist violation')}")
            break


# ------------------------------- ERROR HANDLER -------------------------------

async def error_handler(update, context):
    LOG.exception("Unhandled bot error", exc_info=context.error)


# ------------------------------- REGISTRATION -------------------------------

COMMANDS = {
    "start": start, "help": help_command, "id": id_command,
    "pinned": pinned, "pin": pin, "permapin": permapin,
    "unpin": unpin, "unpinall": unpinall,
    "antichannelpin": antichannelpin, "cleanlinked": cleanlinked,
    "purge": purge, "spurge": spurge, "del": del_command,
    "purgefrom": purgefrom, "purgeto": purgeto,
    "filter": filter_add, "filters": filters_list,
    "stop": filter_stop, "stopall": filter_stopall,
    "addblocklist": addblocklist, "rmblocklist": rmblocklist,
    "unblocklistall": unblocklistall, "blocklist": blocklist,
    "blocklistmode": blocklistmode, "blocklistdelete": blocklistdelete,
    "setblocklistreason": setblocklistreason,
    "resetblocklistreason": resetblocklistreason,
    "flood": flood, "setflood": setflood,
    "setfloodtimer": setfloodtimer, "floodmode": floodmode,
    "clearflood": clearflood,
    "promote": promote, "demote": demote, "adminlist": adminlist,
    "admincache": admincache, "anonadmin": anonadmin, "adminerror": adminerror,
    "dice": dice, "kill": kill, "bal": bal, "protect": protect,
    "killtop": killtop, "allhistory": allhistory,
    "ban": ban, "kick": kick, "mute": mute, "unmute": unmute,
    "unban": unban, "warn": warn, "warnings": warnings,
    "waifu": waifu, "marry": marry, "marriages": marriages,
    "addcoins": addcoins,
}




def main():
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    setup_db()

    app = Application.builder().token(TOKEN).build()

    for name, callback in COMMANDS.items():
        app.add_handler(CommandHandler(name, callback))

    app.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND, process_message),
        group=1
    )

    app.add_error_handler(error_handler)

    LOG.info("Bot polling started")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()"""Telegram group bot - consolidated main.py
Requires: python-telegram-bot==21.10
Environment: BOT_TOKEN (required), OWNER_ID (default 7782541493)

Implemented here: basic commands, pinning, purges, filters, blocklists,
antiflood detection/settings, admin listing/promotion (owner-only), dice,
kill/economy/protection, tracked name history, owner-only moderation.
"""

import asyncio
import html
import json
import logging
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import quote

from telegram import Update, ChatPermissions
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "7782541493"))
DB_PATH = os.getenv("DB_PATH", "bot_data.db")
LOG = logging.getLogger("groupbot")

if not TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing")

# ------------------------------- DATABASE -------------------------------

def connect():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def setup_db():
    with connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS members(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            first_name TEXT NOT NULL, username TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(chat_id,user_id));
        CREATE TABLE IF NOT EXISTS history(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER,
            user_id INTEGER NOT NULL, first_name TEXT, username TEXT,
            changed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS filters_data(
            chat_id INTEGER NOT NULL, trigger TEXT NOT NULL, reply TEXT NOT NULL,
            PRIMARY KEY(chat_id,trigger));
        CREATE TABLE IF NOT EXISTS blocklists(
            chat_id INTEGER NOT NULL, trigger TEXT NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY(chat_id,trigger));
        CREATE TABLE IF NOT EXISTS settings(
            chat_id INTEGER NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL,
            PRIMARY KEY(chat_id,name));
        CREATE TABLE IF NOT EXISTS economy(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            coins INTEGER NOT NULL DEFAULT 0, kills INTEGER NOT NULL DEFAULT 0,
            protection_until TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(chat_id,user_id));
        CREATE TABLE IF NOT EXISTS purge_marks(
            chat_id INTEGER NOT NULL, admin_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL, PRIMARY KEY(chat_id,admin_id));
        CREATE TABLE IF NOT EXISTS warnings(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            reason TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS marriages(
            chat_id INTEGER NOT NULL, user1 INTEGER NOT NULL, user2 INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(chat_id, user1, user2));
        CREATE TABLE IF NOT EXISTS waifu_assignments(
            user_id INTEGER PRIMARY KEY,
            waifu_name TEXT NOT NULL,
            photo_url TEXT NOT NULL,
            bond INTEGER NOT NULL,
            assigned_at TEXT NOT NULL);
        """)


def get_setting(chat_id, name, default=""):
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE chat_id=? AND name=?",
                          (chat_id, name)).fetchone()
    return row["value"] if row else default


def set_setting(chat_id, name, value):
    with connect() as con:
        con.execute("""INSERT INTO settings(chat_id,name,value) VALUES(?,?,?)
          ON CONFLICT(chat_id,name) DO UPDATE SET value=excluded.value""",
                    (chat_id, name, str(value)))


def ensure_economy(chat_id, user_id):
    with connect() as con:
        con.execute("INSERT OR IGNORE INTO economy(chat_id,user_id) VALUES(?,?)",
                    (chat_id, user_id))


def balance_of(chat_id, user_id):
    ensure_economy(chat_id, user_id)
    with connect() as con:
        row = con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?",
                          (chat_id, user_id)).fetchone()
    return row["coins"]


def is_owner(user_id):
    return bool(user_id and user_id == OWNER_ID)


# ------------------------------- PERMISSIONS -------------------------------

async def is_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id=None):
    user_id = user_id or update.effective_user.id
    if is_owner(user_id):
        return True
    try:
        member = await context.bot.get_chat_member(update.effective_chat.id, user_id)
        return member.status in ("administrator", "creator")
    except TelegramError:
        return False


async def require_admin(update, context):
    if await is_group_admin(update, context):
        return True
    if get_setting(update.effective_chat.id, "adminerror", "on") == "on":
        await update.effective_message.reply_text("❌ Only group admins can use this command.")
    return False


async def require_owner(update, context):
    if is_owner(update.effective_user.id):
        return True
    await update.effective_message.reply_text("🔒 This command is reserved for the bot owner.")
    return False


async def target_is_safe(update, target_id):
    # Moderation commands cannot target the bot or the bot owner.
    if target_id == update.get_bot().id:
        await update.effective_message.reply_text("🛡️ I cannot moderate myself.")
        return False
    if target_id == OWNER_ID:
        await update.effective_message.reply_text("🛡️ The bot owner is protected from moderation.")
        return False
    return True


async def owner_moderation_guard(update, context, target_id=None):
    # Group admins and the bot owner may moderate regular members.
    if not await is_group_admin(update, context):
        await update.effective_message.reply_text("❌ Only group admins and the bot owner can use moderation commands.")
        return False
    if target_id is not None:
        if not await target_is_safe(update, target_id):
            return False
        if not is_owner(update.effective_user.id):
            try:
                member = await context.bot.get_chat_member(update.effective_chat.id, target_id)
                if member.status in ("administrator", "creator"):
                    await update.effective_message.reply_text("🛡️ Admins cannot moderate other group admins or the bot owner.")
                    return False
            except TelegramError:
                await update.effective_message.reply_text("I cannot verify that user in this group.")
                return False
    return True


# ------------------------------- HELPERS -------------------------------

async def get_target_user(update, context):
    msg = update.effective_message
    if msg.reply_to_message and msg.reply_to_message.from_user:
        return msg.reply_to_message.from_user
    if not context.args:
        return None
    arg = context.args[0]
    if arg.isdigit():
        try:
            return (await context.bot.get_chat_member(update.effective_chat.id, int(arg))).user
        except TelegramError:
            return None
    if arg.startswith("@"):
        with connect() as con:
            row = con.execute("SELECT user_id FROM members WHERE chat_id=? AND LOWER(username)=?",
                              (update.effective_chat.id, arg[1:].lower())).fetchone()
        if row:
            try:
                return (await context.bot.get_chat_member(update.effective_chat.id, row["user_id"])).user
            except TelegramError:
                return None
    return None


def parse_duration(value):
    match = re.fullmatch(r"(\d+)([smhd])", value.lower())
    if not match:
        return None
    return int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]


def parse_yes_no(value):
    value = value.lower()
    if value in ("yes", "on"):
        return "on"
    if value in ("no", "off"):
        return "off"
    return None


async def track_user(update, context):
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or user.is_bot:
        return
    name, username = user.full_name, user.username or ""
    now = datetime.now(timezone.utc).isoformat()
    with connect() as con:
        old = con.execute("SELECT first_name,username FROM members WHERE chat_id=? AND user_id=?",
                          (chat.id, user.id)).fetchone()
        if old and (old["first_name"] != name or old["username"] != username):
            con.execute("INSERT INTO history(chat_id,user_id,first_name,username,changed_at) VALUES(?,?,?,?,?)",
                        (chat.id, user.id, old["first_name"], old["username"], now))
        con.execute("""INSERT INTO members(chat_id,user_id,first_name,username) VALUES(?,?,?,?)
          ON CONFLICT(chat_id,user_id) DO UPDATE SET first_name=excluded.first_name, username=excluded.username""",
                    (chat.id, user.id, name, username))


async def send_moderation_action(context, chat_id, user_id, action, reason=""):
    """Moderation engine; caller must have authorized the action."""
    parts = action.split()
    mode = parts[0].lower() if parts else ""
    duration = parse_duration(parts[1]) if len(parts) > 1 else None
    try:
        if mode == "ban":
            await context.bot.ban_chat_member(chat_id, user_id)
        elif mode == "kick":
            await context.bot.ban_chat_member(chat_id, user_id)
            await context.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
        elif mode == "mute":
            await context.bot.restrict_chat_member(chat_id, user_id,
                ChatPermissions(can_send_messages=False))
        elif mode == "tban" and duration:
            await context.bot.ban_chat_member(chat_id, user_id,
                until_date=datetime.now(timezone.utc) + timedelta(seconds=duration))
        elif mode == "tmute" and duration:
            await context.bot.restrict_chat_member(chat_id, user_id,
                ChatPermissions(can_send_messages=False),
                until_date=datetime.now(timezone.utc) + timedelta(seconds=duration))
        elif mode == "warn":
            with connect() as con:
                con.execute("INSERT INTO warnings VALUES(?,?,?,?)",
                    (chat_id, user_id, reason or "No reason", datetime.now(timezone.utc).isoformat()))
            await context.bot.send_message(chat_id, f"⚠️ User {user_id} warned: {reason or 'No reason'}")
    except TelegramError as exc:
        LOG.warning("Moderation action failed: %s", exc)


# ------------------------------- BASIC -------------------------------

async def start(update, context):
    await update.effective_message.reply_text("Hello! I'm online. Use /help to see commands.")


async def help_command(update, context):
    await update.effective_message.reply_text(
        "📌 PIN: /pinned /pin /permapin /unpin /unpinall /antichannelpin /cleanlinked\n"
        "🧹 PURGE: /purge /spurge /del /purgefrom /purgeto\n"
        "💬 FILTERS: /filter /filters /stop /stopall\n"
        "🚫 BLOCKLIST: /addblocklist /rmblocklist /unblocklistall /blocklist /blocklistmode /blocklistdelete /setblocklistreason /resetblocklistreason\n"
        "🌊 FLOOD: /flood /setflood /setfloodtimer /floodmode /clearflood\n"
        "👮 ADMIN: /promote /demote /adminlist /admincache /anonadmin /adminerror\n"
        "🎮 ECONOMY: /dice /kill /bal /protect /killtop /addcoins (owner only)\n"
        "🌸 SOCIAL: /waifu /marry /marriages\n"
        "👤 HISTORY: /allhistory\n"
        "🛡️ MODERATION: /ban /kick /mute /unmute /unban /warn /warnings (admins + owner)"
    )


async def id_command(update, context):
    await update.effective_message.reply_text(
        f"User ID: {update.effective_user.id}\nChat ID: {update.effective_chat.id}")


# ------------------------------- PIN -------------------------------

async def pinned(update, context):
    try:
        chat = await context.bot.get_chat(update.effective_chat.id)
        msg = chat.pinned_message
        if not msg:
            await update.effective_message.reply_text("No pinned message.")
        else:
            await update.effective_message.reply_text((msg.text or msg.caption or "Pinned media")[:3500])
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Couldn't get pinned message: {exc}")


async def pin(update, context):
    if not await require_admin(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Reply to a message and use /pin [loud|notify]."); return
    loud = bool(context.args and context.args[0].lower() in ("loud", "notify"))
    try:
        await msg.reply_to_message.pin(disable_notification=not loud)
        await msg.reply_text("📌 Pinned.")
    except TelegramError as exc:
        await msg.reply_text(f"Pin failed: {exc}")


async def permapin(update, context):
    if not await require_admin(update, context): return
    text = update.effective_message.text.partition(" ")[2].strip()
    if not text:
        await update.effective_message.reply_text("Usage: /permapin your message"); return
    try:
        sent = await context.bot.send_message(update.effective_chat.id, text)
        await sent.pin()
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Couldn't pin: {exc}")


async def unpin(update, context):
    if not await require_admin(update, context): return
    msg = update.effective_message
    try:
        if msg.reply_to_message:
            await context.bot.unpin_chat_message(update.effective_chat.id, msg.reply_to_message.message_id)
        else:
            await context.bot.unpin_chat_message(update.effective_chat.id)
        await msg.reply_text("📌 Unpinned.")
    except TelegramError as exc:
        await msg.reply_text(f"Unpin failed: {exc}")


async def unpinall(update, context):
    if not await require_admin(update, context): return
    try:
        await context.bot.unpin_all_chat_messages(update.effective_chat.id)
        await update.effective_message.reply_text("All messages unpinned.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Unpin all failed: {exc}")


async def pin_toggle(update, context, key):
    if not await require_admin(update, context): return
    chat_id = update.effective_chat.id
    if not context.args:
        await update.effective_message.reply_text(f"{key}: {get_setting(chat_id, key, 'off')}"); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(chat_id, key, value)
    await update.effective_message.reply_text(f"{key} set to {value}.")


async def antichannelpin(update, context): await pin_toggle(update, context, "antichannelpin")
async def cleanlinked(update, context): await pin_toggle(update, context, "cleanlinked")


# ------------------------------- PURGES -------------------------------

async def delete_range(context, chat_id, start_id, end_id):
    if end_id < start_id: return 0
    deleted = 0
    # Telegram only permits deletion of recent messages; attempt each ID safely.
    for mid in range(start_id, end_id + 1):
        try:
            await context.bot.delete_message(chat_id, mid)
            deleted += 1
        except (BadRequest, Forbidden):
            pass
        except TelegramError:
            pass
    return deleted


async def purge_common(update, context, silent=False):
    if not await require_admin(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Reply to the first message to purge."); return
    start = msg.reply_to_message.message_id
    if context.args:
        try:
            count = int(context.args[0])
            if count < 1: raise ValueError
        except ValueError:
            await msg.reply_text("Usage: /purge or /purge 20"); return
        end = start + count
    else:
        end = msg.message_id - 1
    deleted = await delete_range(context, update.effective_chat.id, start, end)
    if not silent:
        confirmation = await context.bot.send_message(update.effective_chat.id, f"🧹 Deleted {deleted} messages.")
        context.application.create_task(delete_later(context, update.effective_chat.id, confirmation.message_id))


async def delete_later(context, chat_id, message_id):
    await asyncio.sleep(4)
    try: await context.bot.delete_message(chat_id, message_id)
    except TelegramError: pass


async def purge(update, context): await purge_common(update, context, False)
async def spurge(update, context): await purge_common(update, context, True)


async def del_command(update, context):
    if not await require_admin(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Reply to a message and use /del."); return
    try:
        await msg.reply_to_message.delete()
        await msg.delete()
    except TelegramError as exc:
        await msg.reply_text(f"Delete failed: {exc}")


async def purgefrom(update, context):
    if not await require_admin(update, context): return
    if not update.effective_message.reply_to_message:
        await update.effective_message.reply_text("Reply to the starting message."); return
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO purge_marks VALUES(?,?,?)",
            (update.effective_chat.id, update.effective_user.id,
             update.effective_message.reply_to_message.message_id))
    await update.effective_message.reply_text("Starting message marked.")


async def purgeto(update, context):
    if not await require_admin(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Reply to the ending message."); return
    with connect() as con:
        row = con.execute("SELECT message_id FROM purge_marks WHERE chat_id=? AND admin_id=?",
            (update.effective_chat.id, update.effective_user.id)).fetchone()
    if not row:
        await msg.reply_text("Use /purgefrom first."); return
    deleted = await delete_range(context, update.effective_chat.id, row["message_id"], msg.reply_to_message.message_id)
    with connect() as con:
        con.execute("DELETE FROM purge_marks WHERE chat_id=? AND admin_id=?",
            (update.effective_chat.id, update.effective_user.id))
    await msg.reply_text(f"Deleted {deleted} messages.")


# ------------------------------- FILTERS -------------------------------

async def filter_add(update, context):
    if not await require_admin(update, context): return
    raw = update.effective_message.text.partition(" ")[2].strip()
    match = re.match(r'^"(.+?)"\s+(.+)$', raw, re.S)
    if match:
        trigger, reply = match.groups()
    else:
        parts = raw.split(maxsplit=1)
        if len(parts) != 2:
            await update.effective_message.reply_text('Usage: /filter hello Hello!\nMultiword: /filter "hello there" Hi!'); return
        trigger, reply = parts
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO filters_data VALUES(?,?,?)",
            (update.effective_chat.id, trigger.casefold(), reply))
    await update.effective_message.reply_text(f"Filter added: {trigger}")


async def filters_list(update, context):
    with connect() as con:
        rows = con.execute("SELECT trigger,reply FROM filters_data WHERE chat_id=? ORDER BY trigger",
            (update.effective_chat.id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No filters found."); return
    await update.effective_message.reply_text("\n".join(f"• {r['trigger']} → {r['reply']}" for r in rows)[:4000])


async def filter_stop(update, context):
    if not await require_admin(update, context): return
    trigger = " ".join(context.args).strip().strip('"').casefold()
    if not trigger:
        await update.effective_message.reply_text("Usage: /stop trigger"); return
    with connect() as con:
        con.execute("DELETE FROM filters_data WHERE chat_id=? AND trigger=?", (update.effective_chat.id, trigger))
    await update.effective_message.reply_text("Filter removed.")


async def filter_stopall(update, context):
    if not await require_admin(update, context): return
    with connect() as con:
        con.execute("DELETE FROM filters_data WHERE chat_id=?", (update.effective_chat.id,))
    await update.effective_message.reply_text("All filters removed.")


# ------------------------------- BLOCKLIST -------------------------------

def wildcard_regex(trigger):
    out, i = "", 0
    while i < len(trigger):
        if trigger[i:i+2] == "**": out += r"[\s\S]*"; i += 2
        elif trigger[i] == "*": out += r"\S*"; i += 1
        elif trigger[i] == "?": out += r"\S"; i += 1
        else: out += re.escape(trigger[i]); i += 1
    return re.compile(out, re.I)


async def addblocklist(update, context):
    if not await require_admin(update, context): return
    raw = update.effective_message.text.partition(" ")[2].strip()
    match = re.match(r'^"(.+?)"\s+(.+)$', raw, re.S)
    if match: trigger, reason = match.groups()
    else:
        parts = raw.split(maxsplit=1)
        if len(parts) != 2:
            await update.effective_message.reply_text('Usage: /addblocklist word reason\nUse quotes for phrases.'); return
        trigger, reason = parts
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO blocklists VALUES(?,?,?)",
            (update.effective_chat.id, trigger.casefold(), reason))
    await update.effective_message.reply_text("Blocklist trigger added.")


async def rmblocklist(update, context):
    if not await require_admin(update, context): return
    trigger = " ".join(context.args).strip().strip('"').casefold()
    with connect() as con:
        con.execute("DELETE FROM blocklists WHERE chat_id=? AND trigger=?", (update.effective_chat.id, trigger))
    await update.effective_message.reply_text("Blocklist trigger removed.")


async def unblocklistall(update, context):
    if not await require_admin(update, context): return
    member = await context.bot.get_chat_member(update.effective_chat.id, update.effective_user.id)
    if member.status != "creator":
        await update.effective_message.reply_text("Only the group creator can clear all blocklists."); return
    with connect() as con:
        con.execute("DELETE FROM blocklists WHERE chat_id=?", (update.effective_chat.id,))
    await update.effective_message.reply_text("All blocklists removed.")


async def blocklist(update, context):
    with connect() as con:
        rows = con.execute("SELECT trigger,reason FROM blocklists WHERE chat_id=?", (update.effective_chat.id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No blocklist triggers."); return
    await update.effective_message.reply_text("\n".join(f"• {r['trigger']} — {r['reason']}" for r in rows)[:4000])


async def blocklistmode(update, context):
    if not await require_admin(update, context): return
    allowed = {"nothing", "ban", "mute", "kick", "warn", "tban", "tmute"}
    if not context.args:
        await update.effective_message.reply_text("Mode: " + get_setting(update.effective_chat.id, "blocklistmode", "nothing")); return
    mode = context.args[0].lower()
    if mode not in allowed:
        await update.effective_message.reply_text("Choose nothing/ban/mute/kick/warn/tban/tmute."); return
    duration = context.args[1] if len(context.args) > 1 else ""
    if mode in ("tban", "tmute") and not parse_duration(duration):
        await update.effective_message.reply_text("Timed mode needs a duration, e.g. /blocklistmode tmute 1h."); return
    set_setting(update.effective_chat.id, "blocklistmode", f"{mode} {duration}".strip())
    await update.effective_message.reply_text("Blocklist mode updated. Automatic moderation remains owner-only.")


async def blocklistdelete(update, context):
    if not await require_admin(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Delete: " + get_setting(update.effective_chat.id, "blocklistdelete", "on")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "blocklistdelete", value)
    await update.effective_message.reply_text("Blocklist deletion setting updated.")


async def setblocklistreason(update, context):
    if not await require_admin(update, context): return
    reason = update.effective_message.text.partition(" ")[2].strip()
    if not reason:
        await update.effective_message.reply_text("Usage: /setblocklistreason reason"); return
    set_setting(update.effective_chat.id, "blockreason", reason)
    await update.effective_message.reply_text("Default blocklist reason updated.")


async def resetblocklistreason(update, context):
    if not await require_admin(update, context): return
    set_setting(update.effective_chat.id, "blockreason", "Blocklist violation")
    await update.effective_message.reply_text("Default reason reset.")


# ------------------------------- ANTIFLOOD -------------------------------

async def flood(update, context):
    chat = update.effective_chat.id
    await update.effective_message.reply_text(
        f"Flood limit: {get_setting(chat, 'flood', 'off')}\n"
        f"Timed flood: {get_setting(chat, 'floodtimer', 'off')}\n"
        f"Action: {get_setting(chat, 'floodmode', 'mute 1h')}\n"
        f"Clear messages: {get_setting(chat, 'clearflood', 'off')}"
    )


async def setflood(update, context):
    if not await require_admin(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Usage: /setflood 7 or /setflood off"); return
    value = context.args[0].lower()
    if value in ("off", "no", "0"): value = "off"
    elif not value.isdigit() or int(value) < 2:
        await update.effective_message.reply_text("Enter 2 or more, or off."); return
    set_setting(update.effective_chat.id, "flood", value)
    await update.effective_message.reply_text(f"Flood limit set to {value}.")


async def setfloodtimer(update, context):
    if not await require_admin(update, context): return
    if not context.args or context.args[0].lower() in ("off", "no"):
        set_setting(update.effective_chat.id, "floodtimer", "off")
        await update.effective_message.reply_text("Timed flood disabled."); return
    if len(context.args) != 2 or not context.args[0].isdigit() or not parse_duration(context.args[1]):
        await update.effective_message.reply_text("Usage: /setfloodtimer 10 30s"); return
    set_setting(update.effective_chat.id, "floodtimer", f"{int(context.args[0])} {parse_duration(context.args[1])}")
    await update.effective_message.reply_text("Timed flood setting updated.")


async def floodmode(update, context):
    if not await require_admin(update, context): return
    allowed = {"ban", "mute", "kick", "tban", "tmute"}
    if not context.args or context.args[0].lower() not in allowed:
        await update.effective_message.reply_text("Usage: /floodmode ban/mute/kick/tban/tmute [duration]"); return
    mode = context.args[0].lower()
    duration = context.args[1] if len(context.args) > 1 else "1h"
    if mode in ("tban", "tmute") and not parse_duration(duration):
        await update.effective_message.reply_text("Invalid duration, e.g. 3d."); return
    set_setting(update.effective_chat.id, "floodmode", f"{mode} {duration}")
    await update.effective_message.reply_text("Flood action setting updated. Automatic moderation is owner-only.")


async def clearflood(update, context):
    if not await require_admin(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Clear flood: " + get_setting(update.effective_chat.id, "clearflood", "off")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "clearflood", value)
    await update.effective_message.reply_text("Flood deletion setting updated.")


# ------------------------------- ADMIN MANAGEMENT -------------------------------

async def promote(update, context):
    if not await require_owner(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, user.id,
            can_manage_chat=True, can_delete_messages=True, can_restrict_members=True,
            can_invite_users=True, can_pin_messages=True)
        await update.effective_message.reply_text("User promoted.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Promote failed: {exc}")


async def demote(update, context):
    if not await require_owner(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, user.id,
            can_manage_chat=False, can_delete_messages=False, can_manage_video_chats=False,
            can_restrict_members=False, can_promote_members=False, can_change_info=False,
            can_invite_users=False, can_pin_messages=False, can_post_messages=False,
            can_edit_messages=False)
        await update.effective_message.reply_text("User demoted.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Demote failed: {exc}")


async def adminlist(update, context):
    try:
        admins = await context.bot.get_chat_administrators(update.effective_chat.id)
        lines = [f"• {html.escape(a.user.full_name)} — <code>{a.user.id}</code>" for a in admins]
        await update.effective_message.reply_text("👮 Admins:\n" + "\n".join(lines), parse_mode="HTML")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Couldn't get admins: {exc}")


async def admincache(update, context):
    if not await require_admin(update, context): return
    try:
        admins = await context.bot.get_chat_administrators(update.effective_chat.id)
        context.chat_data["admin_cache"] = {a.user.id for a in admins}
        await update.effective_message.reply_text("Admin cache refreshed.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Error: {exc}")


async def anonadmin(update, context):
    if not await require_owner(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Anonymous admin: " + get_setting(update.effective_chat.id, "anonadmin", "off")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "anonadmin", value)
    await update.effective_message.reply_text("Setting saved. Anonymous admin identity cannot be verified through Bot API.")


async def adminerror(update, context):
    if not await require_owner(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Admin errors: " + get_setting(update.effective_chat.id, "adminerror", "on")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "adminerror", value)
    await update.effective_message.reply_text("Setting saved.")


# ------------------------------- DICE / ECONOMY -------------------------------

async def dice(update, context):
    await update.effective_message.reply_text(f"🎲 You rolled: {random.randint(0, 6)}")


async def is_protected(chat_id, user_id):
    ensure_economy(chat_id, user_id)
    with connect() as con:
        row = con.execute("SELECT protection_until FROM economy WHERE chat_id=? AND user_id=?",
                          (chat_id, user_id)).fetchone()
    if not row or not row["protection_until"]: return False
    try:
        return datetime.fromisoformat(row["protection_until"]) > datetime.now(timezone.utc)
    except ValueError:
        return False


async def kill(update, context):
    # A harmless in-chat game command available to group members.
    chat_id, killer = update.effective_chat.id, update.effective_user
    target = await get_target_user(update, context)
    if target is None:
        with connect() as con:
            rows = con.execute(
                "SELECT user_id FROM members WHERE chat_id=? AND user_id!=?",
                (chat_id, killer.id)
            ).fetchall()
        candidates = []
        for row in rows:
            uid = row["user_id"]
            try:
                member = await context.bot.get_chat_member(chat_id, uid)
                if member.status in ("left", "kicked") or member.user.is_bot:
                    continue
                if member.status in ("administrator", "creator") and uid != OWNER_ID:
                    continue
                candidates.append(member.user)
            except TelegramError:
                continue
        # Owner can be selected as a target only if they are not a group admin.
        if not candidates:
            await update.effective_message.reply_text("No eligible tracked players found.")
            return
        target = random.choice(candidates)

    if target.id == killer.id:
        await update.effective_message.reply_text("You cannot target yourself!")
        return
    if target.is_bot:
        await update.effective_message.reply_text("🤖 Bots cannot be targeted.")
        return

    try:
        target_member = await context.bot.get_chat_member(chat_id, target.id)
    except TelegramError:
        await update.effective_message.reply_text("I cannot verify that player in this group.")
        return
    if target_member.status in ("left", "kicked"):
        await update.effective_message.reply_text("That player is not in this group.")
        return
    if target_member.status in ("administrator", "creator") and target.id != OWNER_ID:
        await update.effective_message.reply_text("🛡️ Group admins cannot be targeted by /kill.")
        return
    if await is_protected(chat_id, target.id):
        await update.effective_message.reply_text(f"🛡️ {target.full_name} is protected for now!")
        return

    reward = random.randint(150, 200)
    ensure_economy(chat_id, killer.id)
    with connect() as con:
        con.execute(
            "UPDATE economy SET kills=kills+1, coins=coins+? WHERE chat_id=? AND user_id=?",
            (reward, chat_id, killer.id)
        )
    await update.effective_message.reply_text(
        f"💀 {html.escape(killer.first_name)} knocked out {html.escape(target.first_name)}!\n"
        f"🏆 Reward: +{reward} coins\n💰 Balance: {balance_of(chat_id, killer.id)} coins",
        parse_mode="HTML"
    )


async def protect(update, context):
    chat_id, user_id = update.effective_chat.id, update.effective_user.id
    ensure_economy(chat_id, user_id)
    if await is_protected(chat_id, user_id):
        await update.effective_message.reply_text("🛡️ You are already protected!"); return
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?",
                          (chat_id, user_id)).fetchone()
        if row["coins"] < 500:
            con.rollback()
            await update.effective_message.reply_text(f"You need 500 coins. Your balance: {row['coins']}."); return
        expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
        con.execute("UPDATE economy SET coins=coins-500, protection_until=? WHERE chat_id=? AND user_id=?",
                    (expires, chat_id, user_id))
        con.commit()
    await update.effective_message.reply_text("🛡️ Protection activated for 24 hours. 500 coins deducted.")


async def bal(update, context):
    target = await get_target_user(update, context)
    user = target or update.effective_user
    amount = balance_of(update.effective_chat.id, user.id)
    await update.effective_message.reply_text(f"💰 {user.full_name}: {amount} coins")


async def killtop(update, context):
    with connect() as con:
        rows = con.execute("SELECT user_id,kills FROM economy WHERE chat_id=? ORDER BY kills DESC LIMIT 10",
                           (update.effective_chat.id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No kills recorded yet."); return
    lines = ["🏆 KILL LEADERBOARD"]
    for i, row in enumerate(rows, 1):
        try: name = (await context.bot.get_chat(row["user_id"])).first_name
        except TelegramError: name = str(row["user_id"])
        lines.append(f"{i}. {name} — {row['kills']} kills")
    await update.effective_message.reply_text("\n".join(lines))


# ------------------------------- HISTORY -------------------------------

async def allhistory(update, context):
    target = await get_target_user(update, context)
    if target: user_id = target.id
    elif context.args and context.args[0].isdigit(): user_id = int(context.args[0])
    else: user_id = update.effective_user.id
    with connect() as con:
        current = con.execute("SELECT first_name,username FROM members WHERE user_id=? ORDER BY rowid DESC LIMIT 1",
                              (user_id,)).fetchone()
        rows = con.execute("SELECT first_name,username,changed_at FROM history WHERE user_id=? ORDER BY id DESC LIMIT 25",
                           (user_id,)).fetchall()
    lines = [f"👤 History for ID: {user_id}"]
    if current: lines.append(f"Current: {current['first_name']} | @{current['username'] or 'none'}")
    if rows:
        lines.append("Previous records:")
        lines.extend(f"• {r['first_name']} | @{r['username'] or 'none'} | {r['changed_at'][:10]}" for r in rows)
    else: lines.append("No previous changes recorded.")
    lines.append("\nHistory only covers changes observed after this bot began tracking the user.")
    await update.effective_message.reply_text("\n".join(lines)[:4000])


# ------------------------------- OWNER MODERATION -------------------------------

async def ban(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide ID/@username."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await update.effective_message.reply_text("User banned.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Ban failed: {exc}")


async def kick(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide ID/@username."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await context.bot.unban_chat_member(update.effective_chat.id, user.id, only_if_banned=True)
        await update.effective_message.reply_text("User kicked.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Kick failed: {exc}")


async def mute(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide ID/@username."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.restrict_chat_member(update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=False))
        await update.effective_message.reply_text("User muted.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Mute failed: {exc}")


async def unmute(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide ID/@username."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.restrict_chat_member(update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=True, can_send_audios=True,
                can_send_documents=True, can_send_photos=True, can_send_videos=True,
                can_send_video_notes=True, can_send_voice_notes=True, can_send_polls=True,
                can_send_other_messages=True, can_add_web_page_previews=True))
        await update.effective_message.reply_text("User unmuted.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Unmute failed: {exc}")


async def unban(update, context):
    if not await require_admin(update, context): return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /unban USER_ID"); return
    uid = int(context.args[0])
    if not await target_is_safe(update, uid): return
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, uid, only_if_banned=True)
        await update.effective_message.reply_text("User unbanned.")
    except TelegramError as exc: await update.effective_message.reply_text(f"Unban failed: {exc}")



async def warn(update, context):
    user = await get_target_user(update, context)

    if not user:
        await update.effective_message.reply_text(
            "Reply to a user or provide ID/@username."
        )
        return

    if not await owner_moderation_guard(update, context, user.id):
        return

    reason = " ".join(context.args) or "No reason provided"
    chat_id = update.effective_chat.id

    with connect() as con:
        con.execute(
            "INSERT INTO warnings(chat_id,user_id,reason,created_at) VALUES(?,?,?,?)",
            (chat_id, user.id, reason,
             datetime.now(timezone.utc).isoformat())
        )

        count = con.execute(
            "SELECT COUNT(*) AS total FROM warnings WHERE chat_id=? AND user_id=?",
            (chat_id, user.id)
        ).fetchone()["total"]

    if count >= 3:
        try:
            await context.bot.ban_chat_member(chat_id, user.id)
            await update.effective_message.reply_text(
                f"🚫 {user.full_name} has received {count} warnings and is now banned."
            )
        except TelegramError as exc:
            await update.effective_message.reply_text(
                f"⚠️ Warning {count} saved, but ban failed: {exc}"
            )
    else:
        await update.effective_message.reply_text(
            f"⚠️ {user.full_name} warned!\n"
            f"Warnings: {count}/3\nReason: {reason}"
        )


async def warnings(update, context):
    user = await get_target_user(update, context) or update.effective_user
    with connect() as con:
        rows = con.execute("SELECT reason,created_at FROM warnings WHERE chat_id=? AND user_id=? ORDER BY rowid DESC LIMIT 20",
                           (update.effective_chat.id, user.id)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No warnings found."); return
    await update.effective_message.reply_text("Warnings:\n" + "\n".join(f"• {r['reason']} ({r['created_at'][:10]})" for r in rows))



# ------------------------------- SOCIAL / EXTRA COMMANDS -------------------------------

WAIFU_CHARACTER_POOL = [
    "Rem", "Zero Two", "Hinata Hyuga", "Mikasa Ackerman",
    "Nezuko Kamado", "Nami", "Asuna Yuuki", "Sakura Haruno",
    "Marin Kitagawa", "Mai Sakurajima", "Violet Evergarden",
    "Emilia", "Yor Forger", "Shinobu Kocho", "Chika Fujiwara",
]


def fetch_waifu_data():
    """Fetch a named anime character and their profile image from Jikan."""
    character_query = random.choice(WAIFU_CHARACTER_POOL)
    api_url = f"https://api.jikan.moe/v4/characters?q={quote(character_query)}&limit=1"
    request = Request(api_url, headers={"User-Agent": "AiGroupBot/1.0"})
    with urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))

    results = payload.get("data") or []
    if not results:
        raise ValueError("No character result was returned.")

    character = results[0]
    name = character.get("name") or character_query
    images = character.get("images") or {}
    photo_url = (images.get("webp") or {}).get("image_url") or (images.get("jpg") or {}).get("image_url")
    if not photo_url or not photo_url.startswith("https://"):
        raise ValueError("The character profile image is unavailable.")
    return name, photo_url


async def waifu(update, context):
    user = update.effective_user
    now = datetime.now(timezone.utc)
    assignment = None

    # A user's assignment is shared across groups and stays unchanged for 12 hours.
    with connect() as con:
        assignment = con.execute(
            "SELECT waifu_name,photo_url,bond,assigned_at FROM waifu_assignments WHERE user_id=?",
            (user.id,)
        ).fetchone()

    if assignment:
        try:
            assigned_at = datetime.fromisoformat(assignment["assigned_at"])
            if assigned_at.tzinfo is None:
                assigned_at = assigned_at.replace(tzinfo=timezone.utc)
            if now - assigned_at < timedelta(hours=12):
                waifu_name = assignment["waifu_name"]
                photo_url = assignment["photo_url"]
                bond = assignment["bond"]
            else:
                assignment = None
        except (TypeError, ValueError):
            assignment = None

    if not assignment:
        try:
            waifu_name, photo_url = await asyncio.to_thread(fetch_waifu_data)
            bond = random.randint(1, 100)
            with connect() as con:
                con.execute(
                    """INSERT INTO waifu_assignments(user_id,waifu_name,photo_url,bond,assigned_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(user_id) DO UPDATE SET
                       waifu_name=excluded.waifu_name, photo_url=excluded.photo_url,
                       bond=excluded.bond, assigned_at=excluded.assigned_at""",
                    (user.id, waifu_name, photo_url, bond, now.isoformat())
                )
        except Exception as exc:
            LOG.warning("Waifu request failed: %s", exc)
            await update.effective_message.reply_text(
                "Waifu service is unavailable right now. Please try again later."
            )
            return

    user_tag = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'
    caption = (
        f"🌸 Today your waifu: <b>{html.escape(waifu_name)}</b>\n"
        f"👤 User: {user_tag}\n"
        f"💗 Bond: <b>{bond}/100</b>\n"
        "⏳ Your waifu refreshes in 12 hours."
    )
    try:
        await update.effective_message.reply_photo(
            photo=photo_url,
            caption=caption,
            parse_mode="HTML"
        )
    except TelegramError as exc:
        LOG.warning("Could not send waifu profile photo: %s", exc)
        await update.effective_message.reply_text(
            caption, parse_mode="HTML", disable_web_page_preview=False
        )


async def marry(update, context):
    user1 = update.effective_user
    target = await get_target_user(update, context)
    if not target:
        await update.effective_message.reply_text(
            "Usage: reply to a member with /marry, or use /marry @username."
        )
        return
    if target.id == user1.id:
        await update.effective_message.reply_text("You cannot marry yourself 😅")
        return
    if target.is_bot:
        await update.effective_message.reply_text("Bots cannot be married.")
        return

    chat_id = update.effective_chat.id
    a, b = sorted((user1.id, target.id))
    with connect() as con:
        existing = con.execute(
            "SELECT user1,user2 FROM marriages WHERE chat_id=? AND (user1=? OR user2=? OR user1=? OR user2=?)",
            (chat_id, user1.id, user1.id, target.id, target.id)
        ).fetchone()
        if existing:
            await update.effective_message.reply_text(
                "💍 One of these members is already listed in a group marriage."
            )
            return
        con.execute(
            "INSERT INTO marriages(chat_id,user1,user2,created_at) VALUES(?,?,?,?)",
            (chat_id, a, b, datetime.now(timezone.utc).isoformat())
        )
    await update.effective_message.reply_text(
        f"💍 {user1.full_name} and {target.full_name} are now married in this group's fun marriage list!"
    )


async def marriages(update, context):
    chat_id = update.effective_chat.id
    with connect() as con:
        rows = con.execute(
            "SELECT user1,user2,created_at FROM marriages WHERE chat_id=? ORDER BY created_at DESC LIMIT 50",
            (chat_id,)
        ).fetchall()
    if not rows:
        await update.effective_message.reply_text("💍 No marriages recorded in this group yet.")
        return

    lines = ["💍 **Group Marriages**"]
    for row in rows:
        names = []
        for uid in (row["user1"], row["user2"]):
            with connect() as con:
                member = con.execute(
                    "SELECT first_name,username FROM members WHERE chat_id=? AND user_id=?",
                    (chat_id, uid)
                ).fetchone()
            if member:
                names.append("@" + member["username"] if member["username"] else member["first_name"])
            else:
                names.append(f"User {uid}")
        lines.append(f"• {names[0]} ❤️ {names[1]}")
    await update.effective_message.reply_text("\n".join(lines))


async def addcoins(update, context):
    if not await require_owner(update, context):
        return

    target = await get_target_user(update, context)
    amount_arg = None
    if update.effective_message.reply_to_message:
        if context.args:
            amount_arg = context.args[0]
    elif len(context.args) >= 2:
        amount_arg = context.args[1]

    if not target or not amount_arg or not amount_arg.isdigit():
        await update.effective_message.reply_text(
            "Usage: reply to a user with /addcoins AMOUNT, or /addcoins USER_ID AMOUNT."
        )
        return

    amount = int(amount_arg)
    if amount <= 0 or amount > 1_000_000_000:
        await update.effective_message.reply_text("Amount must be between 1 and 1,000,000,000.")
        return

    chat_id = update.effective_chat.id
    ensure_economy(chat_id, target.id)
    with connect() as con:
        con.execute(
            "UPDATE economy SET coins=coins+? WHERE chat_id=? AND user_id=?",
            (amount, chat_id, target.id)
        )
    await update.effective_message.reply_text(
        f"💰 Added {amount} coins to {target.full_name}. New balance: {balance_of(chat_id, target.id)}."
    )


# ------------------------------- MESSAGE HANDLER -------------------------------

async def process_message(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not user or not chat or user.is_bot: return
    await track_user(update, context)
    text = msg.text or msg.caption or ""
    if not text: return

    # Do not apply text filters to commands.
    if text.startswith("/"): return

    # Per-user rolling flood window (10 seconds).
    now = time.monotonic()
    key = (chat.id, user.id)
    buckets = context.application.bot_data.setdefault("flood_buckets", {})
    times = [t for t in buckets.get(key, []) if now - t <= 10]
    times.append(now)
    buckets[key] = times

    triggered = False
    try:
        limit = int(get_setting(chat.id, "flood", "off"))
        if limit >= 2 and len(times) >= limit: triggered = True
    except ValueError:
        pass
    timer = get_setting(chat.id, "floodtimer", "off")
    if timer != "off":
        parts = timer.split()
        if len(parts) == 2:
            try:
                if len(times) >= int(parts[0]) and int(parts[1]) <= 10: triggered = True
            except ValueError: pass

    if triggered:
        buckets[key] = []
        if get_setting(chat.id, "clearflood", "off") == "on":
            try: await msg.delete()
            except TelegramError: pass
        # Auto-punishments are deliberately disabled: only the bot owner may
        # perform moderation, and a normal member message cannot authorize it.
        if is_owner(user.id):
            mode = get_setting(chat.id, "floodmode", "mute 1h")
            await send_moderation_action(context, chat.id, user.id, mode, "Antiflood")
        else:
            await msg.reply_text("🌊 Flood detected. Messages were counted; owner-only moderation is not enabled automatically.")
        return

    with connect() as con:
        filter_rows = con.execute("SELECT trigger,reply FROM filters_data WHERE chat_id=?", (chat.id,)).fetchall()
    lower = text.casefold()
    for row in filter_rows:
        if row["trigger"].casefold() in lower:
            await msg.reply_text(row["reply"])
            break

    with connect() as con:
        block_rows = con.execute("SELECT trigger,reason FROM blocklists WHERE chat_id=?", (chat.id,)).fetchall()
    for row in block_rows:
        if wildcard_regex(row["trigger"]).search(lower):
            if get_setting(chat.id, "blocklistdelete", "on") == "on":
                try: await msg.delete()
                except TelegramError: pass
            # No automated ban/mute/kick: moderation remains owner-only.
            if get_setting(chat.id, "blocklistmode", "nothing").split()[0] == "warn":
                await context.bot.send_message(chat.id, f"⚠️ Blocklist match: {row['reason'] or get_setting(chat.id, 'blockreason', 'Blocklist violation')}")
            break


# ------------------------------- ERROR HANDLER -------------------------------

async def error_handler(update, context):
    LOG.exception("Unhandled bot error", exc_info=context.error)


# ------------------------------- REGISTRATION -------------------------------

COMMANDS = {
    "start": start, "help": help_command, "id": id_command,
    "pinned": pinned, "pin": pin, "permapin": permapin,
    "unpin": unpin, "unpinall": unpinall,
    "antichannelpin": antichannelpin, "cleanlinked": cleanlinked,
    "purge": purge, "spurge": spurge, "del": del_command,
    "purgefrom": purgefrom, "purgeto": purgeto,
    "filter": filter_add, "filters": filters_list,
    "stop": filter_stop, "stopall": filter_stopall,
    "addblocklist": addblocklist, "rmblocklist": rmblocklist,
    "unblocklistall": unblocklistall, "blocklist": blocklist,
    "blocklistmode": blocklistmode, "blocklistdelete": blocklistdelete,
    "setblocklistreason": setblocklistreason,
    "resetblocklistreason": resetblocklistreason,
    "flood": flood, "setflood": setflood,
    "setfloodtimer": setfloodtimer, "floodmode": floodmode,
    "clearflood": clearflood,
    "promote": promote, "demote": demote, "adminlist": adminlist,
    "admincache": admincache, "anonadmin": anonadmin, "adminerror": adminerror,
    "dice": dice, "kill": kill, "bal": bal, "protect": protect,
    "killtop": killtop, "allhistory": allhistory,
    "ban": ban, "kick": kick, "mute": mute, "unmute": unmute,
    "unban": unban, "warn": warn, "warnings": warnings,
    "waifu": waifu, "marry": marry, "marriages": marriages,
    "addcoins": addcoins,
}




def main():
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    setup_db()

    app = Application.builder().token(TOKEN).build()

    for name, callback in COMMANDS.items():
        app.add_handler(CommandHandler(name, callback))

    app.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND, process_message),
        group=1
    )

    app.add_error_handler(error_handler)

    LOG.info("Bot polling started")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
