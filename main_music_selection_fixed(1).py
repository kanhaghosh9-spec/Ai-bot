"""Telegram group bot - consolidated main.py
Requires: python-telegram-bot>=22.5
Environment: BOT_TOKEN (required), OWNER_ID (default 7782541493)

Implemented here: basic commands, pinning, purges, filters, blocklists,
antiflood detection/settings, admin listing/promotion (owner-only), dice,
kill/economy/protection, tracked name history, owner-only moderation.
"""

import asyncio
import html
import inspect
import json
import logging
import os
import random
import re
import sqlite3
import time
import tempfile
import shutil
from urllib.parse import urlparse, quote

import httpx
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telegram import Update, Bot, Message, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler, ChatMemberHandler, ContextTypes, filters, ApplicationHandlerStop,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "7782541493"))
# Anonymous elevated accounts configured by the bot owner.
ANONYMOUS_MALKIN_IDS = {8644226468, 8906034294}
DB_PATH = os.getenv("DB_PATH") or ("/data/bot_data.db" if os.path.isdir("/data") else "bot_data.db")
LOG = logging.getLogger("groupbot")


def install_bold_output_formatting():
    """Make outgoing bot text bold by default without changing /waifu output."""
    text_methods = {
        Message: {
            "reply_text": "text", "reply_photo": "caption", "reply_video": "caption",
            "reply_animation": "caption", "reply_document": "caption", "reply_audio": "caption",
            "reply_voice": "caption", "edit_text": "text", "edit_caption": "caption",
        },
        Bot: {
            "send_message": "text", "send_photo": "caption", "send_video": "caption",
            "send_animation": "caption", "send_document": "caption", "send_audio": "caption",
            "send_voice": "caption", "edit_message_text": "text", "edit_message_caption": "caption",
        },
    }

    def wrap_method(original, field):
        signature = inspect.signature(original)
        async def wrapped(self, *args, **kwargs):
            # The /waifu output was explicitly requested to remain exactly as before.
            frame = inspect.currentframe().f_back
            in_waifu = False
            while frame:
                if frame.f_code.co_name == "waifu":
                    in_waifu = True
                    break
                frame = frame.f_back
            if not in_waifu:
                bound = signature.bind_partial(self, *args, **kwargs)
                value = bound.arguments.get(field)
                if isinstance(value, str) and value:
                    parse_mode = bound.arguments.get("parse_mode")
                    if parse_mode is None or str(parse_mode).upper().endswith("HTML"):
                        if parse_mode is None:
                            # Treat plain strings as literal text; preserve intentional HTML markup.
                            if not re.search(r"<(?:b|i|u|s|a|code|pre|blockquote|tg-spoiler)(?:\s|>)", value, re.I):
                                value = html.escape(value)
                            bound.arguments["parse_mode"] = "HTML"
                        bound.arguments[field] = f"<b>{value}</b>"
                return await original(*bound.args, **bound.kwargs)
            return await original(self, *args, **kwargs)
        return wrapped

    for cls, methods in text_methods.items():
        for method_name, field in methods.items():
            original = getattr(cls, method_name, None)
            if original is not None and not getattr(original, "_bold_wrapped", False):
                wrapped = wrap_method(original, field)
                wrapped._bold_wrapped = True
                setattr(cls, method_name, wrapped)


install_bold_output_formatting()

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
        CREATE TABLE IF NOT EXISTS pending_marriages(
            proposal_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL,
            proposer_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
            expires_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS pending_kisses(
            proposal_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
            expires_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS guess_events(
            chat_id INTEGER PRIMARY KEY, secret INTEGER NOT NULL, lower_bound INTEGER NOT NULL,
            upper_bound INTEGER NOT NULL, prize INTEGER NOT NULL, expires_at REAL NOT NULL,
            created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS guess_attempts(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(chat_id,user_id));
        CREATE TABLE IF NOT EXISTS guess_stats(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, day TEXT NOT NULL,
            wins INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id,day));
        CREATE TABLE IF NOT EXISTS guess_group_daily(
            chat_id INTEGER NOT NULL, day TEXT NOT NULL, wins INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(chat_id,day));

        CREATE TABLE IF NOT EXISTS waifu_assignments(
            user_id INTEGER PRIMARY KEY,
            waifu_name TEXT NOT NULL,
            photo_url TEXT NOT NULL,
            bond INTEGER NOT NULL,
            assigned_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS group_waifu_assignments(
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            waifu_user_id INTEGER NOT NULL,
            waifu_user_name TEXT NOT NULL,
            bond INTEGER NOT NULL,
            assigned_at TEXT NOT NULL,
            PRIMARY KEY(chat_id, user_id));
        CREATE TABLE IF NOT EXISTS daily_kill_victims(
            chat_id INTEGER NOT NULL,
            victim_id INTEGER NOT NULL,
            killed_on TEXT NOT NULL,
            PRIMARY KEY(chat_id, victim_id, killed_on));
        CREATE TABLE IF NOT EXISTS bot_promoted_admins(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            PRIMARY KEY(chat_id,user_id));
        CREATE TABLE IF NOT EXISTS makda_members(
            user_id INTEGER PRIMARY KEY, granted_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS global_bans(
            user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL DEFAULT '', banned_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS known_chats(
            chat_id INTEGER PRIMARY KEY, chat_type TEXT NOT NULL, title TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS dm_users(
            user_id INTEGER PRIMARY KEY, first_name TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS afk_users(
            user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS truth_dare_used(
            chat_id INTEGER NOT NULL, game TEXT NOT NULL, prompt_id INTEGER NOT NULL,
            PRIMARY KEY(chat_id, game, prompt_id));
        CREATE TABLE IF NOT EXISTS truth_dare_rounds(
            chat_id INTEGER NOT NULL, game TEXT NOT NULL, round_no INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(chat_id, game));
        CREATE TABLE IF NOT EXISTS music_playlists(
            chat_id INTEGER NOT NULL, name TEXT NOT NULL, songs_json TEXT NOT NULL DEFAULT '[]',
            created_by INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(chat_id, name));
        CREATE TABLE IF NOT EXISTS music_likes(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, song_key TEXT NOT NULL,
            song_json TEXT NOT NULL, liked_at TEXT NOT NULL,
            PRIMARY KEY(chat_id, user_id, song_key));
        """)
        # Extend legacy filters without losing any existing text filters.
        existing = {row[1] for row in con.execute("PRAGMA table_info(filters_data)").fetchall()}
        for column, definition in (
            ("reply_type", "TEXT NOT NULL DEFAULT 'text'"),
            ("media_file_id", "TEXT NOT NULL DEFAULT ''"),
            ("added_by", "INTEGER NOT NULL DEFAULT 0"),
            ("added_name", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in existing:
                con.execute(f"ALTER TABLE filters_data ADD COLUMN {column} {definition}")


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


def is_makda(user_id):
    if not user_id or is_owner(user_id):
        return False
    if user_id in ANONYMOUS_MALKIN_IDS:
        return True
    with connect() as con:
        return con.execute("SELECT 1 FROM makda_members WHERE user_id=?", (user_id,)).fetchone() is not None


def is_privileged(user_id):
    return is_owner(user_id) or is_makda(user_id)


def is_globally_banned(user_id):
    if not user_id or is_privileged(user_id):
        return False
    with connect() as con:
        return con.execute("SELECT 1 FROM global_bans WHERE user_id=?", (user_id,)).fetchone() is not None


# ------------------------------- PERMISSIONS -------------------------------

async def is_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id=None):
    user_id = user_id or update.effective_user.id
    if is_privileged(user_id):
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
    # Elevated anonymous accounts have the same command permissions as the bot owner.
    if update.effective_user and is_privileged(update.effective_user.id):
        return True
    await update.effective_message.reply_text("🔒 This command is restricted to authorized accounts.")
    return False


async def require_privileged(update, context):
    if update.effective_user and is_privileged(update.effective_user.id):
        return True
    await update.effective_message.reply_text("🔒 This command is restricted to authorized accounts.")
    return False


async def target_is_safe(update, target_id):
    # Elevated anonymous accounts can target the owner, but remain protected
    # in the configured exception group only.
    chat_id=update.effective_chat.id if update.effective_chat else 0
    actor_id=update.effective_user.id if update.effective_user else 0
    if target_id == update.get_bot().id:
        await update.effective_message.reply_text("🛡️ I cannot moderate myself.")
        return False
    if target_id == OWNER_ID and not is_makda(actor_id):
        await update.effective_message.reply_text("🛡️ The bot owner is protected from moderation.")
        return False
    if is_makda(target_id):
        await update.effective_message.reply_text("🛡️ This account cannot be targeted with that command.")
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
        if not is_privileged(update.effective_user.id):
            try:
                member = await context.bot.get_chat_member(update.effective_chat.id, target_id)
                if member.status in ("administrator", "creator") and not getattr(member.user, "is_bot", False):
                    await update.effective_message.reply_text("🛡️ Admins cannot moderate other group admins or the bot owner.")
                    return False
            except TelegramError:
                await update.effective_message.reply_text("I cannot verify that user in this group.")
                return False
    return True


# ------------------------------- GLOBAL BOT SWITCH / RIGHTS -------------------------------

RIGHT_COMMANDS = {
    "del": "can_delete_messages", "d": "can_delete_messages",
    "purge": "can_delete_messages", "spurge": "can_delete_messages",
    "purgefrom": "can_delete_messages", "purgeto": "can_delete_messages",
    "ban": "can_restrict_members", "kick": "can_restrict_members",
    "mute": "can_restrict_members", "tmute": "can_restrict_members",
    "dmute": "can_restrict_members", "smute": "can_restrict_members",
    "unmute": "can_restrict_members", "unban": "can_restrict_members",
    "warn": "can_restrict_members", "unwarn": "can_restrict_members",
    "dban": "can_restrict_members", "sban": "can_restrict_members", "skick": "can_restrict_members",
    "pin": "can_pin_messages", "permapin": "can_pin_messages",
    "unpin": "can_pin_messages", "unpinall": "can_pin_messages",
    "promote": "can_promote_members", "demote": "can_promote_members",
    "lock": "can_delete_messages", "unlock": "can_delete_messages",
    "demote_all": "can_promote_members", "fullpowerpromote": "can_promote_members",
    "withoutrightspromote": "can_promote_members", "title": "can_promote_members",
}
RIGHT_LABELS = {
    "can_delete_messages": "CanDeleteMessages",
    "can_restrict_members": "CanRestrictMembers",
    "can_pin_messages": "CanPinMessages",
    "can_promote_members": "CanPromoteMembers",
}

async def check_command_right(update, context, command_name):
    right = RIGHT_COMMANDS.get(command_name)
    if not right:
        return True
    chat_id = update.effective_chat.id
    try:
        bot_member = await context.bot.get_chat_member(chat_id, context.bot.id)
    except TelegramError:
        await update.effective_message.reply_text(
            f"❌ You are missing the following rights to use this command:\n• {RIGHT_LABELS[right]}"
        )
        return False
    if bot_member.status not in ("administrator", "creator") or not getattr(bot_member, right, False):
        await update.effective_message.reply_text(
            f"❌ You are missing the following rights to use this command:\n• {RIGHT_LABELS[right]}"
        )
        return False
    actor_id = update.effective_user.id
    if not is_privileged(actor_id):
        try:
            actor = await context.bot.get_chat_member(chat_id, actor_id)
        except TelegramError:
            actor = None
        if not actor or actor.status not in ("administrator", "creator") or not getattr(actor, right, False):
            await update.effective_message.reply_text(
                f"❌ You are missing the following rights to use this command:\n• {RIGHT_LABELS[right]}"
            )
            return False
    return True

async def off_command(update, context):
    if not await require_owner(update, context):
        return
    set_setting(0, "bot_off", "1")
    await update.effective_message.reply_text("🔴 Bot is now OFF. Only the owner can use /on to enable it again.")

async def on_command(update, context):
    if not await require_owner(update, context):
        return
    set_setting(0, "bot_off", "0")
    await update.effective_message.reply_text("🟢 Bot is now ON.")

async def global_off_gate(update, context):
    if get_setting(0, "bot_off", "0") != "1":
        return
    msg = update.effective_message
    text_value = (msg.text or msg.caption or "").strip() if msg else ""
    command = text_value.split()[0].split("@")[0].lower() if text_value.startswith("/") else ""
    if command == "/on" and update.effective_user and is_privileged(update.effective_user.id):
        return
    raise ApplicationHandlerStop

# ------------------------------- HELPERS -------------------------------

async def require_reply_target(update):
    msg = update.effective_message
    if not msg or not msg.reply_to_message or not msg.reply_to_message.from_user:
        if msg:
            await msg.reply_text("Reply Someone To Use This Command")
        return False
    return True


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


MODERATION_ADMIN_IMMUNITY = {
    "warn", "warns", "warnings", "unwarn", "mute", "tmute", "dmute", "smute",
    "unmute", "ban", "dban", "sban", "unban", "kick", "skick"
}

async def protect_group_admin_target(update, context, command_name):
    """Keep Telegram admins immune to the requested moderation command set.
    Elevated anonymous accounts retain the explicit ability to target the bot owner.
    """
    if command_name not in MODERATION_ADMIN_IMMUNITY:
        return False
    target = await get_target_user(update, context)
    if not target:
        return False
    if target.id == OWNER_ID and is_makda(update.effective_user.id):
        return False
    try:
        member = await context.bot.get_chat_member(update.effective_chat.id, target.id)
    except TelegramError:
        return False
    if member.status in ("administrator", "creator"):
        await update.effective_message.reply_text("🛡️ Group admins are protected from this moderation command.")
        return True
    return False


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


async def bot_membership_update(update, context):
    chat=update.effective_chat
    change=update.my_chat_member
    if not chat or not change:
        return
    status=change.new_chat_member.status
    if chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP):
        return
    with connect() as con:
        if status in ("member","administrator","creator"):
            con.execute("INSERT INTO known_chats(chat_id,chat_type,title) VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET chat_type=excluded.chat_type,title=excluded.title",(chat.id,chat.type,chat.title or ""))
        elif status in ("left","kicked"):
            con.execute("DELETE FROM known_chats WHERE chat_id=?",(chat.id,))


async def track_user(update, context):
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or user.is_bot:
        return
    name, username = user.full_name, user.username or ""
    now = datetime.now(timezone.utc).isoformat()
    with connect() as con:
        if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            con.execute("INSERT INTO known_chats(chat_id,chat_type,title) VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET chat_type=excluded.chat_type,title=excluded.title", (chat.id, chat.type, chat.title or ""))
        elif chat.type == ChatType.PRIVATE:
            con.execute("INSERT INTO dm_users(user_id,first_name,username,started_at) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name,username=excluded.username", (user.id, name, username, now))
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


def moderation_confirmation(target, actor, verb):
    return f"{user_tag(target)} {verb} by {command_command_user_tag(actor)}"


# ------------------------------- BASIC -------------------------------

async def start(update, context):
    await update.effective_message.reply_text("Hello! I'm online. Use /help to see commands.")


HELP_CATEGORIES = {
    "general": ("『GENERAL』", " /start /help /id /admins /report /font /voice /ping"),
    "music": ("『VC MUSIC』", " /play /vplay /playforce /pause /resume /skip /end /queue /volume /seek /shuffle /clear /remove /playnext /autoplay /playlist"),
    "admin": ("『ADMINS』", " /promote /demote /demote_all /title /adminlist /warn /warns /unwarn /mute /tmute /dmute /smute /unmute /ban /dban /sban /unban /kick /skick"),
    "economy": ("『ECONOMY』", " /dice /kill /revive /rob /bal /protect /killtop /allhistory"),
    "social": ("『SOCIAL』", " /afk /waifu /marry /divorce /marriages /kiss /hug /slap /punch /bite /murder /love /crush /look /brain /stupid_meter /kickk /pat /setmedia /deletemedia /medialists"),
    "group": ("『GROUP TOOLS』", " /pinned /pin /permapin /unpin /unpinall /antichannelpin /cleanlinked /purge /spurge /del /purgefrom /purgeto /filter /filters /stop /stopall /addblocklist /rmblocklist /unblocklistall /blocklist /blocklistmode /blocklistdelete /flood /setflood /setfloodtimer /floodmode /clearflood /locktypes /lock /unlock /locks"),
    "welcome": ("『WELCOME』", " /welcome /goodbye /setwelcome /resetwelcome /setgoodbye /resetgoodbye /cleanwelcome /cstickrmv /gstickrmv"),
     "games": ("『GAMES』", " /truth /dare /g /atlas /joinatlas /startatlas /imposter /joinimposter /startimposter /clue /guessword"),
    "extra": ("『EXTRA』", " /allhistory /admins /report /id")
}

def help_keyboard():
    rows=[]
    keys=list(HELP_CATEGORIES)
    for i in range(0,len(keys),2):
        rows.append([InlineKeyboardButton(HELP_CATEGORIES[k][0], callback_data=f"help:{k}", style="primary") for k in keys[i:i+2]])
    rows.append([InlineKeyboardButton("✖️ CLOSE", callback_data="help:close", style="danger")])
    return InlineKeyboardMarkup(rows)

async def help_command(update, context):
    await update.effective_message.reply_text(
        "📚 <b>BOT HELP MENU</b>\nSelect a command category below.",
        parse_mode="HTML", reply_markup=help_keyboard())

async def help_callback(update, context):
    query=update.callback_query
    await query.answer()
    key=(query.data or "").split(":",1)[-1]
    if key=="close":
        await query.message.delete(); return
    if key=="home":
        await query.edit_message_text("📚 <b>BOT HELP MENU</b>\nSelect a command category below.",parse_mode="HTML",reply_markup=help_keyboard()); return
    item=HELP_CATEGORIES.get(key)
    if not item: return
    title, commands=item
    keyboard=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ BACK",callback_data="help:home",style="primary"),InlineKeyboardButton("✖️ CLOSE",callback_data="help:close",style="danger")]])
    command_lines = "\n".join(html.escape(part) for part in commands.split() if part.startswith("/"))
    await query.edit_message_text(f"<b>{html.escape(title)}</b>\n\n{command_lines}",parse_mode="HTML",reply_markup=keyboard)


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
        await msg.reply_text(f"📌 Message pinned by {user_tag(update.effective_user)}", parse_mode="HTML")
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
        await msg.reply_text(f"📌 Message unpinned by {user_tag(update.effective_user)}", parse_mode="HTML")
    except TelegramError as exc:
        await msg.reply_text(f"Unpin failed: {exc}")


async def unpinall(update, context):
    if not await require_admin(update, context): return
    try:
        await context.bot.unpin_all_chat_messages(update.effective_chat.id)
        await update.effective_message.reply_text(f"📌 All messages unpinned by {user_tag(update.effective_user)}", parse_mode="HTML")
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
        await context.bot.send_message(update.effective_chat.id,
            f"🗑️ Message deleted by {user_tag(update.effective_user)}", parse_mode="HTML")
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
    msg = update.effective_message
    actor = update.effective_user
    raw = (msg.text or "").partition(" ")[2].strip()
    reply_type, reply_text, media_file_id = "text", "", ""

    # Reply-based form: reply to text/photo/video/GIF, then /filter <trigger>.
    if msg.reply_to_message:
        trigger = raw.strip().strip('"').casefold()
        if not trigger:
            await msg.reply_text("Usage: reply to a message and send /filter keyword")
            return
        target = msg.reply_to_message
        if target.animation:
            reply_type, media_file_id = "animation", target.animation.file_id
            reply_text = target.caption or ""
        elif target.photo:
            reply_type, media_file_id = "photo", target.photo[-1].file_id
            reply_text = target.caption or ""
        elif target.video:
            reply_type, media_file_id = "video", target.video.file_id
            reply_text = target.caption or ""
        elif target.text:
            reply_text = target.text
        elif target.caption:
            reply_text = target.caption
        else:
            await msg.reply_text("Supported filter replies: text, photo, video and GIF.")
            return
    else:
        # Keep the original text syntax: /filter keyword response
        match = re.match(r'^"(.+?)"\s+(.+)$', raw, re.S)
        if match:
            trigger, reply_text = match.groups()
        else:
            parts = raw.split(maxsplit=1)
            if len(parts) != 2:
                await msg.reply_text('Usage: /filter hello Hello!\nMultiword: /filter "hello there" Hi!\nOr reply to text/photo/video/GIF with /filter keyword')
                return
            trigger, reply_text = parts
        trigger = trigger.casefold()

    display_name = actor.full_name or str(actor.id)
    with connect() as con:
        con.execute("""INSERT INTO filters_data
            (chat_id,trigger,reply,reply_type,media_file_id,added_by,added_name)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(chat_id,trigger) DO UPDATE SET
              reply=excluded.reply, reply_type=excluded.reply_type,
              media_file_id=excluded.media_file_id, added_by=excluded.added_by,
              added_name=excluded.added_name""",
            (update.effective_chat.id, trigger, reply_text, reply_type,
             media_file_id, actor.id, display_name))
    await msg.reply_text(f"Filter added: {trigger}")


async def filters_list(update, context):
    with connect() as con:
        rows = con.execute("""SELECT trigger,reply,reply_type,added_by,added_name
            FROM filters_data WHERE chat_id=? ORDER BY trigger""",
            (update.effective_chat.id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No filters found.")
        return
    lines = ["<b>Saved filters:</b>"]
    for row in rows:
        kind = row["reply_type"] or "text"
        kind_label = {"text": "Text", "photo": "Photo", "video": "Video", "animation": "GIF"}.get(kind, kind.title())
        added_name = row["added_name"] or "Unknown"
        added_by = row["added_by"]
        if added_by:
            who = f'<a href="tg://user?id={added_by}">{html.escape(added_name)}</a>'
        else:
            who = html.escape(added_name)
        lines.append(f"\n<b>• {html.escape(row['trigger'])}</b> — {kind_label}\nAdded by: {who}")
    await update.effective_message.reply_text("\n".join(lines)[:4000], parse_mode="HTML", disable_web_page_preview=True)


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
    if not await require_privileged(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, user.id,
            can_manage_chat=True, can_delete_messages=True, can_restrict_members=True,
            can_invite_users=True, can_pin_messages=True, can_promote_members=False,
            can_change_info=False, can_manage_video_chats=False, is_anonymous=False)
        with connect() as con:
            con.execute("INSERT OR IGNORE INTO bot_promoted_admins(chat_id,user_id) VALUES(?,?)",
                        (update.effective_chat.id, user.id))
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "promoted"), parse_mode="HTML")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Promote failed: {exc}")


async def demote(update, context):
    if not await require_privileged(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, user.id,
            can_manage_chat=False, can_delete_messages=False, can_manage_video_chats=False,
            can_restrict_members=False, can_promote_members=False, can_change_info=False,
            can_invite_users=False, can_pin_messages=False, can_post_messages=False,
            can_edit_messages=False, is_anonymous=False)
        with connect() as con:
            con.execute("DELETE FROM bot_promoted_admins WHERE chat_id=? AND user_id=?",
                        (update.effective_chat.id, user.id))
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "demoted"), parse_mode="HTML")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Demote failed: {exc}")


async def fullpowerpromote(update, context):
    if not await require_privileged(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, user.id,
            can_manage_chat=True, can_delete_messages=True, can_restrict_members=True,
            can_invite_users=True, can_pin_messages=True, can_promote_members=True,
            can_change_info=True, can_manage_video_chats=True,
            can_post_stories=True, can_edit_stories=True, can_delete_stories=True,
            can_manage_direct_messages=True, is_anonymous=False)
        with connect() as con:
            con.execute("INSERT OR IGNORE INTO bot_promoted_admins(chat_id,user_id) VALUES(?,?)",
                        (update.effective_chat.id, user.id))
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "promoted to full admin"), parse_mode="HTML")
    except (TelegramError, TypeError) as exc:
        await update.effective_message.reply_text(f"Full-power promotion failed: {exc}")


async def without_rights_promote(update, context):
    if not await require_privileged(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, user.id,
            can_manage_chat=True, can_delete_messages=False, can_restrict_members=False,
            can_invite_users=False, can_pin_messages=False, can_promote_members=False,
            can_change_info=False, can_manage_video_chats=False, is_anonymous=False)
        with connect() as con:
            con.execute("INSERT OR IGNORE INTO bot_promoted_admins(chat_id,user_id) VALUES(?,?)",
                        (update.effective_chat.id, user.id))
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "promoted with no action rights"), parse_mode="HTML")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Promotion failed: {exc}")


async def demote_all(update, context):
    if not await require_privileged(update, context): return
    chat_id = update.effective_chat.id
    with connect() as con:
        ids = [r["user_id"] for r in con.execute(
            "SELECT user_id FROM bot_promoted_admins WHERE chat_id=?", (chat_id,)).fetchall()]
    done, failed = 0, 0
    for uid in ids:
        try:
            member = await context.bot.get_chat_member(chat_id, uid)
            if member.status == "administrator":
                await context.bot.promote_chat_member(chat_id, uid,
                    can_manage_chat=False, can_delete_messages=False, can_restrict_members=False,
                    can_invite_users=False, can_pin_messages=False, can_promote_members=False,
                    can_change_info=False, can_manage_video_chats=False, is_anonymous=False)
                done += 1
        except TelegramError:
            failed += 1
    with connect() as con:
        con.execute("DELETE FROM bot_promoted_admins WHERE chat_id=?", (chat_id,))
    await update.effective_message.reply_text(f"Demoted {done} bot-tracked promoted admin(s). Failed: {failed}.")


async def set_title(update, context):
    if not await require_privileged(update, context): return
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Usage: .title <reply/@username/userid> <title>"); return
    title = " ".join(context.args[1:] if not update.effective_message.reply_to_message else context.args).strip()
    if not title:
        await update.effective_message.reply_text("Add a title after the user. Example: .title @name Captain"); return
    if not await target_is_safe(update, user.id): return
    try:
        await context.bot.set_chat_administrator_custom_title(update.effective_chat.id, user.id, title[:16])
        await update.effective_message.reply_text("Custom admin title updated.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Title update failed: {exc}")


async def adminlist(update, context):
    try:
        admins = await context.bot.get_chat_administrators(update.effective_chat.id)
        lines = [f"• {html.escape(a.user.full_name)} — <code>{a.user.id}</code>" for a in admins if not is_makda(a.user.id)]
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
    if not await require_privileged(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Admin privacy: " + get_setting(update.effective_chat.id, "anonadmin", "off")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "anonadmin", value)
    await update.effective_message.reply_text("Setting saved. Telegram does not expose admin identity details through the Bot API.")


async def adminerror(update, context):
    if not await require_privileged(update, context): return
    if not context.args:
        await update.effective_message.reply_text("Admin errors: " + get_setting(update.effective_chat.id, "adminerror", "on")); return
    value = parse_yes_no(context.args[0])
    if value is None:
        await update.effective_message.reply_text("Use yes/no/on/off."); return
    set_setting(update.effective_chat.id, "adminerror", value)
    await update.effective_message.reply_text("Setting saved.")


# ------------------------------- AFK -------------------------------

async def afk_command(update, context):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    reason = " ".join(context.args).strip() or "No reason"
    started = datetime.now(timezone.utc).isoformat()
    with connect() as con:
        con.execute(
            "INSERT INTO afk_users(user_id,reason,started_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET reason=excluded.reason,started_at=excluded.started_at",
            (user.id, reason[:300], started),
        )
    await msg.reply_text(f"💤 {command_user_tag(user)} is now AFK.\nReason: {html.escape(reason[:300])}", parse_mode="HTML")


def get_afk_record(user_id):
    with connect() as con:
        return con.execute("SELECT reason,started_at FROM afk_users WHERE user_id=?", (user_id,)).fetchone()


async def delete_afk_notice(context, chat_id, message_id):
    await asyncio.sleep(30)
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError:
        pass


async def afk_message_handler(update, context):
    """Clear sender AFK globally and notify when an AFK member is mentioned."""
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not user or user.is_bot or not chat:
        return
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    # Any group message from the AFK user clears their global AFK status.
    # Announce the return only when an AFK record actually existed.
    with connect() as con:
        was_afk = con.execute(
            "SELECT 1 FROM afk_users WHERE user_id=?", (user.id,)
        ).fetchone()
        if was_afk:
            con.execute("DELETE FROM afk_users WHERE user_id=?", (user.id,))

    if was_afk:
        online_mention = (
            f'<a href="tg://user?id={user.id}">'
            f'{html.escape(user.full_name or "User")}</a>'
        )
        await msg.reply_text(
            f"🟢 {online_mention} is now online",
            parse_mode="HTML",
        )

    targets = {}
    if msg.reply_to_message and msg.reply_to_message.from_user:
        replied = msg.reply_to_message.from_user
        if replied.id != user.id:
            targets[replied.id] = replied

    # Parse text and caption entities with the PTB Message helpers.
    # MessageEntity itself has no .extract() method in python-telegram-bot.
    entity_sources = [
        (msg.entities or [], msg.parse_entity),
        (msg.caption_entities or [], msg.parse_caption_entity),
    ]
    for entities, parse_entity in entity_sources:
        for entity in entities:
            if entity.type == "text_mention" and entity.user:
                targets[entity.user.id] = entity.user
            elif entity.type == "mention":
                username = parse_entity(entity).lstrip("@").lower()
                if username:
                    with connect() as con:
                        rows = con.execute("SELECT user_id,first_name,username FROM members WHERE LOWER(username)=? ORDER BY rowid DESC", (username,)).fetchall()
                    for row in rows:
                        targets.setdefault(row["user_id"], type("MentionedUser", (), {"id": row["user_id"], "full_name": row["first_name"] or row["username"] or "User"})())

    for target_id, target in targets.items():
        record = get_afk_record(target_id)
        if not record:
            continue
        try:
            started = datetime.fromisoformat(record["started_at"])
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            seconds = max(0, int((datetime.now(timezone.utc) - started).total_seconds()))
        except (TypeError, ValueError):
            seconds = 0
        if seconds < 60:
            duration = f"{seconds} seconds"
        elif seconds < 3600:
            duration = f"{seconds // 60} minutes"
        elif seconds < 86400:
            duration = f"{seconds // 3600} hours"
            if seconds % 3600 >= 60:
                duration += f" {seconds % 3600 // 60} minutes"
        else:
            duration = f"{seconds // 86400} days"
            if seconds % 86400 >= 3600:
                duration += f" {seconds % 86400 // 3600} hours"
        display_name = getattr(target, "full_name", None) or "User"
        mention = f'<a href="tg://user?id={target_id}">{html.escape(display_name)}</a>'
        reason = html.escape(record["reason"] or "No reason")
        notice = await msg.reply_text(
            f"💤 {mention} is AFK\nReason: {reason}\nDuration: {duration}",
            parse_mode="HTML",
        )
        asyncio.create_task(delete_afk_notice(context, chat.id, notice.message_id))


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


def user_tag(user):
    """Return a clickable Telegram mention without exposing internal Malkin rights."""
    if not user or not getattr(user, "id", None):
        return "<b>Unknown user</b>"
    label = user.full_name or "User"
    return f'<a href="tg://user?id={user.id}">{html.escape(label)}</a>'


def command_user_tag(user):
    """Return the same normal clickable mention for every user, including Malkins."""
    if not user or not getattr(user, "id", None):
        return ""
    label = user.full_name or "User"
    return f'<a href="tg://user?id={user.id}">{html.escape(label)}</a>'


# Backwards-compatible helper name used by moderation confirmation messages.
command_command_user_tag = command_user_tag


async def kill(update, context):
    """Record a playful knockout immediately; consent is used for /kiss, not /kill."""
    chat_id, killer = update.effective_chat.id, update.effective_user
    msg = update.effective_message
    if not await require_reply_target(update): return
    target = await get_target_user(update, context)
    if not target:
        await msg.reply_text("Reply to a member or use /kill @username or /kill USER_ID.")
        return
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
    with connect() as con:
        killer_dead = con.execute("SELECT 1 FROM daily_kill_victims WHERE chat_id=? AND victim_id=? AND killed_on=?", (chat_id, killer.id, today)).fetchone()
    if killer_dead:
        await msg.reply_text("💀 You are knocked out. Get revived before using /kill.")
        return
    if target.id == killer.id:
        await msg.reply_text("You cannot target yourself!"); return
    if target.is_bot:
        await msg.reply_text("🤖 Bots cannot be targeted."); return
    try:
        target_member = await context.bot.get_chat_member(chat_id, target.id)
    except TelegramError:
        await msg.reply_text("I cannot verify that player in this group."); return
    if target_member.status in ("left", "kicked") or target_member.user.is_bot:
        await msg.reply_text("That player cannot be targeted here."); return
    if (target.id == OWNER_ID and not is_makda(killer.id)
            and get_setting(chat_id, "owner_protection", "on") == "on"):
        await msg.reply_text("🛡️ The bot owner is protected while owner protection is ON."); return
    if await is_protected(chat_id, target.id):
        if is_makda(target.id):
            await msg.reply_text("🛡️ This account is protected and cannot be targeted right now.")
        else:
            await msg.reply_text(f"🛡️ {user_tag(target)} is protected for now!", parse_mode="HTML")
        return
    with connect() as con:
        already = con.execute("SELECT 1 FROM daily_kill_victims WHERE chat_id=? AND victim_id=? AND killed_on=?", (chat_id, target.id, today)).fetchone()
        if already:
            await msg.reply_text("Victim already dead 💀"); return
        con.execute("INSERT INTO daily_kill_victims(chat_id,victim_id,killed_on) VALUES(?,?,?)", (chat_id, target.id, today))
        reward = random.randint(150, 200)
        con.execute("INSERT OR IGNORE INTO economy(chat_id,user_id) VALUES(?,?)", (chat_id, killer.id))
        con.execute("UPDATE economy SET kills=kills+1, coins=coins+? WHERE chat_id=? AND user_id=?", (reward, chat_id, killer.id))
    await msg.reply_text(
        f"💀 {command_user_tag(killer)} knocked out {user_tag(target)}!\n"
        f"🏆 Reward: +{reward} coins\n💰 Balance: {balance_of(chat_id, killer.id)} coins",
        parse_mode="HTML")


async def revive(update, context):
    msg=update.effective_message; chat_id=update.effective_chat.id; reviver=update.effective_user
    target=await get_target_user(update,context)
    if not target:
        await msg.reply_text("Reply to the knocked-out member or use /revive @username or /revive USER_ID."); return
    if target.is_bot or target.id==reviver.id:
        await msg.reply_text("You must target another group member, not yourself or a bot."); return
    today=datetime.now(timezone(timedelta(hours=5,minutes=30))).date().isoformat()
    ensure_economy(chat_id,reviver.id)
    free_owner=(target.id==OWNER_ID or is_privileged(reviver.id))
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        dead=con.execute("SELECT 1 FROM daily_kill_victims WHERE chat_id=? AND victim_id=? AND killed_on=?",(chat_id,target.id,today)).fetchone()
        if not dead:
            con.rollback(); await msg.reply_text(f"💚 {user_tag(target)} is not currently knocked out today.",parse_mode="HTML"); return
        row=con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?",(chat_id,reviver.id)).fetchone()
        coins=row["coins"] if row else 0
        if not free_owner and coins<666:
            con.rollback(); await msg.reply_text(f"❌ You need 666 coins to revive {user_tag(target)}. Balance: {coins}.",parse_mode="HTML"); return
        if not free_owner:
            con.execute("UPDATE economy SET coins=coins-666 WHERE chat_id=? AND user_id=?",(chat_id,reviver.id))
        con.execute("DELETE FROM daily_kill_victims WHERE chat_id=? AND victim_id=? AND killed_on=?",(chat_id,target.id,today))
        con.commit()
    cost="Free" if free_owner else "666 coins"
    await msg.reply_text(f"💚 {command_user_tag(reviver)} revived {user_tag(target)}!\n🪙 Cost: {cost}\n💰 Your balance: {balance_of(chat_id,reviver.id)} coins",parse_mode="HTML")


async def rob(update, context):
    """Attempt to rob the specified amount from a replied-to or named member."""
    msg = update.effective_message
    chat_id = update.effective_chat.id
    robber = update.effective_user
    args = list(context.args or [])
    if not args or not args[0].isdigit() or int(args[0]) <= 0:
        await msg.reply_text("Usage: /rob <amount> (reply to a member) — e.g. /rob 100, /rob 1000, /rob 10000")
        return
    requested_amount = int(args[0])
    # Keep reply targeting; optional second argument can identify a target by @username/user ID.
    original_args = context.args
    context.args = args[1:]
    target = await get_target_user(update, context)
    context.args = original_args
    if not target:
        await msg.reply_text("Reply to a member or use /rob <amount> @username / USER_ID.")
        return
    today=datetime.now(timezone(timedelta(hours=5,minutes=30))).date().isoformat()
    with connect() as con:
        robber_dead=con.execute("SELECT 1 FROM daily_kill_victims WHERE chat_id=? AND victim_id=? AND killed_on=?",(chat_id,robber.id,today)).fetchone()
    if robber_dead:
        await msg.reply_text("💀 You are knocked out. Get revived before robbing anyone."); return
    if target.id == robber.id:
        await msg.reply_text("You cannot rob yourself."); return
    if target.is_bot:
        await msg.reply_text("🤖 Bots cannot be robbed."); return
    if target.id == OWNER_ID and not is_makda(robber.id):
        await msg.reply_text("🛡️ The bot owner is always protected."); return
    if await is_protected(chat_id, target.id):
        if is_makda(target.id):
            await msg.reply_text("🛡️ This account is protected and cannot be targeted right now.")
        else:
            await msg.reply_text(f"🛡️ {user_tag(target)} is protected and cannot be robbed.", parse_mode="HTML")
        return
    ensure_economy(chat_id, robber.id)
    ensure_economy(chat_id, target.id)
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?", (chat_id, target.id)).fetchone()
        target_coins = row["coins"] if row else 0
        if target_coins <= 0:
            con.rollback()
            await msg.reply_text(f"💸 {user_tag(target)} has no coins to steal.", parse_mode="HTML"); return
        amount = min(target_coins, requested_amount)
        con.execute("UPDATE economy SET coins=coins-? WHERE chat_id=? AND user_id=?", (amount, chat_id, target.id))
        con.execute("UPDATE economy SET coins=coins+? WHERE chat_id=? AND user_id=?", (amount, chat_id, robber.id))
        con.commit()
    await msg.reply_text(
        f"🦹 {command_user_tag(robber)} robbed {user_tag(target)}!\n"
        f"💰 Requested: {requested_amount} coins\n💸 Stolen: {amount} coins\n"
        f"💳 {user_tag(target)}'s remaining balance: {balance_of(chat_id, target.id)} coins",
        parse_mode="HTML")


async def tax(update, context):
    if not await require_privileged(update, context):
        return
    msg = update.effective_message
    if not msg.reply_to_message or not msg.reply_to_message.from_user:
        await msg.reply_text("Reply to a member's message: /tax <amount>")
        return
    if len(context.args) != 1 or not context.args[0].isdigit() or int(context.args[0]) <= 0:
        await msg.reply_text("Usage: /tax <positive_amount>")
        return

    target = msg.reply_to_message.from_user
    if is_makda(target.id):
        await msg.reply_text("🛡️ This account cannot be targeted with that command."); return
    if target.id == OWNER_ID and not is_makda(update.effective_user.id):
        await msg.reply_text("🛡️ The bot owner is protected.")
        return
    if target.is_bot or target.id == context.bot.id:
        await msg.reply_text("🤖 Bots cannot be taxed.")
        return
    amount = int(context.args[0])
    chat_id = update.effective_chat.id
    ensure_economy(chat_id, target.id)
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?", (chat_id, target.id)).fetchone()
        current = row["coins"] if row else 0
        if current < amount:
            con.rollback()
            await msg.reply_text(f"❌ {user_tag(target)} has only {current} coins.", parse_mode="HTML")
            return
        con.execute("UPDATE economy SET coins=coins-? WHERE chat_id=? AND user_id=?", (amount, chat_id, target.id))
        con.commit()
    await msg.reply_text(
        f"🧾 Tax collected from {user_tag(target)}: {amount} coins\n"
        f"💰 Remaining balance: {current - amount} coins",
        parse_mode="HTML"
    )


async def protection(update, context):
    """Bot-owner-only switch controlling whether /kill can target the owner."""
    if not await require_privileged(update, context):
        return

    chat_id = update.effective_chat.id
    if not context.args:
        current = get_setting(chat_id, "owner_protection", "on")
        await update.effective_message.reply_text(
            f"🛡️ Bot owner protection is {current.upper()}.\\n"
            "Use /protection on or /protection off."
        )
        return

    value = parse_yes_no(context.args[0])
    if value is None or len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /protection on OR /protection off")
        return

    set_setting(chat_id, "owner_protection", value)
    status = "enabled" if value == "on" else "disabled"
    await update.effective_message.reply_text(
        f"🛡️ Bot owner protection {status}. "
        + ("You cannot be targeted by /kill." if value == "on"
           else "You can now be targeted by /kill.")
    )


async def protect(update, context):
    chat_id, user_id = update.effective_chat.id, update.effective_user.id
    ensure_economy(chat_id, user_id)
    if await is_protected(chat_id, user_id):
        with connect() as con:
            row = con.execute("SELECT protection_until FROM economy WHERE chat_id=? AND user_id=?", (chat_id, user_id)).fetchone()
        try:
            expires = datetime.fromisoformat(row["protection_until"])
            seconds = max(0, int((expires - datetime.now(timezone.utc)).total_seconds()))
            hours, rem = divmod(seconds, 3600)
            minutes, secs = divmod(rem, 60)
            remaining = f"{hours}h {minutes}m {secs}s" if hours else f"{minutes}m {secs}s"
        except (TypeError, ValueError):
            remaining = "a short time"
        await update.effective_message.reply_text(f"🛡️ You are already protected. Remaining time: {remaining}.")
        return
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?",
                          (chat_id, user_id)).fetchone()
        if row["coins"] < 555:
            con.rollback()
            await update.effective_message.reply_text(f"You need 555 coins. Your balance: {row['coins']}."); return
        expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
        con.execute("UPDATE economy SET coins=coins-555, protection_until=? WHERE chat_id=? AND user_id=?",
                    (expires, chat_id, user_id))
        con.commit()
    await update.effective_message.reply_text(
        f"🛡️ {user_tag(update.effective_user)} activated protection for 24 hours. 555 coins deducted.",
        parse_mode="HTML"
    )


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


async def ping_command(update, context):
    started = time.perf_counter()
    message = await update.effective_message.reply_text("🏓 Checking bot status…")
    latency = (time.perf_counter() - started) * 1000
    try:
        import resource
        memory_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 if os.name != "darwin" else 1024*1024)
    except Exception:
        memory_mb = 0.0
    await message.edit_text(f"🏓 <b>PONG!</b>\n⚡ Response: <code>{latency:.0f} ms</code>\n🧠 RAM: <code>{memory_mb:.1f} MB</code>\n✅ Status: Online", parse_mode="HTML")


# ------------------------------- HISTORY -------------------------------

async def allhistory(update, context):
    """Show one row per distinct observed name/username/date record."""
    msg = update.effective_message
    target = await get_target_user(update, context)
    user_id = target.id if target else None
    arg = (context.args[0].strip() if context.args else "")
    if user_id is None and arg.isdigit():
        user_id = int(arg)
    elif user_id is None and arg.startswith("@"):
        username = arg[1:].lower()
        with connect() as con:
            row = con.execute("SELECT user_id FROM members WHERE LOWER(username)=? ORDER BY rowid DESC LIMIT 1", (username,)).fetchone()
            if not row:
                row = con.execute("SELECT user_id FROM history WHERE LOWER(username)=? ORDER BY id DESC LIMIT 1", (username,)).fetchone()
        if row: user_id = int(row["user_id"])
    if user_id is None:
        user_id = update.effective_user.id
    with connect() as con:
        current = con.execute("SELECT first_name,username FROM members WHERE user_id=? ORDER BY rowid DESC LIMIT 1", (user_id,)).fetchone()
        raw_rows = con.execute("SELECT first_name,username,changed_at FROM history WHERE user_id=? ORDER BY id DESC LIMIT 100", (user_id,)).fetchall()
    # Duplicate tracker events can be written several times on one update; collapse identical records.
    rows=[]; seen=set()
    for r in raw_rows:
        date=(r["changed_at"] or "")[:10]
        key=((r["first_name"] or ""), (r["username"] or "").lower(), date)
        if key in seen: continue
        seen.add(key); rows.append((r["first_name"],r["username"],date))
        if len(rows)>=25: break
    lines = [f"👤 History for ID: {user_id}"]
    if current: lines.append(f"Current: {current['first_name']} | @{current['username'] or 'none'}")
    if rows:
        lines.append("Previous records:")
        lines.extend(f"• {name or 'Unknown'} | @{username or 'none'} | {date}" for name,username,date in rows)
    else: lines.append("No previous changes recorded.")
    lines.append("\nHistory only covers changes observed after this bot began tracking the user.")
    await msg.reply_text("\n".join(lines)[:4000])


# ------------------------------- OWNER MODERATION -------------------------------

async def ban(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "banned"), parse_mode="HTML")
    except TelegramError as exc: await update.effective_message.reply_text(f"Ban failed: {exc}")


async def kick(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await context.bot.unban_chat_member(update.effective_chat.id, user.id, only_if_banned=True)
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "kicked"), parse_mode="HTML")
    except TelegramError as exc: await update.effective_message.reply_text(f"Kick failed: {exc}")


async def mute(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await owner_moderation_guard(update, context, user.id): return
    duration = parse_duration(context.args[1]) if context.args and not update.effective_message.reply_to_message and len(context.args)>1 else (parse_duration(context.args[0]) if context.args else None)
    try:
        kwargs = {}
        if duration: kwargs["until_date"] = datetime.now(timezone.utc) + timedelta(seconds=duration)
        await context.bot.restrict_chat_member(update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=False), **kwargs)
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "muted") + (f" for {context.args[-1]}." if duration else " permanently."), parse_mode="HTML")
    except TelegramError as exc: await update.effective_message.reply_text(f"Mute failed: {exc}")


async def unmute(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.restrict_chat_member(update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=True, can_send_audios=True,
                can_send_documents=True, can_send_photos=True, can_send_videos=True,
                can_send_video_notes=True, can_send_voice_notes=True, can_send_polls=True,
                can_send_other_messages=True, can_add_web_page_previews=True))
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "unmuted"), parse_mode="HTML")
    except TelegramError as exc: await update.effective_message.reply_text(f"Unmute failed: {exc}")


async def unban(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, user.id, only_if_banned=True)
        await update.effective_message.reply_text(moderation_confirmation(user, update.effective_user, "unbanned"), parse_mode="HTML")
    except TelegramError as exc: await update.effective_message.reply_text(f"Unban failed: {exc}")


async def silent_moderation(update, context, action):
    msg = update.effective_message
    user = await get_target_user(update, context)
    if not user:
        if msg.reply_to_message and msg.reply_to_message.from_user:
            user = msg.reply_to_message.from_user
        else:
            await msg.reply_text("Reply to a user or provide @username/user ID."); return
    if not await owner_moderation_guard(update, context, user.id): return
    try:
        if action == "sban":
            await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        elif action == "skick":
            await context.bot.ban_chat_member(update.effective_chat.id, user.id)
            await context.bot.unban_chat_member(update.effective_chat.id, user.id, only_if_banned=True)
        elif action == "smute":
            await context.bot.restrict_chat_member(update.effective_chat.id, user.id,
                ChatPermissions(can_send_messages=False))
        elif action == "dban":
            if msg.reply_to_message: await msg.reply_to_message.delete()
            await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        elif action == "dmute":
            duration = parse_duration(context.args[0]) if context.args else None
            kwargs = {"until_date": datetime.now(timezone.utc)+timedelta(seconds=duration)} if duration else {}
            if msg.reply_to_message: await msg.reply_to_message.delete()
            await context.bot.restrict_chat_member(update.effective_chat.id, user.id,
                ChatPermissions(can_send_messages=False), **kwargs)
        if action in ("dban", "dmute"):
            try: await msg.delete()
            except TelegramError: pass
        verb = {"sban": "banned", "dban": "banned", "skick": "kicked", "smute": "muted", "dmute": "muted"}.get(action, action)
        await context.bot.send_message(update.effective_chat.id,
            moderation_confirmation(user, update.effective_user, verb), parse_mode="HTML")
    except TelegramError as exc:
        await msg.reply_text(f"Action failed: {exc}")


async def delete_message_command(update, context):
    msg = update.effective_message
    if not await require_admin(update, context): return
    if not msg.reply_to_message:
        await msg.reply_text("Reply to a message with .d to delete it."); return
    try:
        await msg.reply_to_message.delete()
        await msg.delete()
        await context.bot.send_message(update.effective_chat.id,
            f"🗑️ Message deleted by {user_tag(update.effective_user)}", parse_mode="HTML")
    except TelegramError as exc:
        await msg.reply_text(f"Delete failed: {exc}")


async def tmute(update, context):
    """Temporary mute; accepts reply + duration or username/ID + duration."""
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or use .tmute @username 30m / .tmute USER_ID 30m.")
        return
    if not await owner_moderation_guard(update, context, user.id):
        return
    duration_arg = None
    if update.effective_message.reply_to_message:
        duration_arg = context.args[0] if context.args else None
    else:
        duration_arg = context.args[1] if len(context.args) > 1 else None
    seconds = parse_duration(duration_arg) if duration_arg else None
    if not seconds:
        await update.effective_message.reply_text("Usage: .tmute @username 30m (or reply to a user with .tmute 30m).")
        return
    try:
        until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        await context.bot.restrict_chat_member(
            update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=False), until_date=until
        )
        await update.effective_message.reply_text(f"⏳ {moderation_confirmation(user, update.effective_user, 'muted')} for {duration_arg}.", parse_mode="HTML")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Temporary mute failed: {exc}")


async def dmute(update, context): await silent_moderation(update, context, "dmute")
async def dban(update, context): await silent_moderation(update, context, "dban")
async def sban(update, context): await silent_moderation(update, context, "sban")
async def smute(update, context): await silent_moderation(update, context, "smute")
async def skick(update, context): await silent_moderation(update, context, "skick")


async def warn(update, context):
    user = await get_target_user(update, context)

    if not user:
        await update.effective_message.reply_text(
            "Reply to a user or provide ID/@username."
        )
        return

    if not await owner_moderation_guard(update, context, user.id):
        return

    reason = " ".join(context.args[1:] if not update.effective_message.reply_to_message and context.args else context.args) or "No reason provided"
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
                f"🚫 {moderation_confirmation(user, update.effective_user, 'banned after warnings')}\nWarnings: {count}",
                parse_mode="HTML"
            )
        except TelegramError as exc:
            await update.effective_message.reply_text(
                f"⚠️ Warning {count} saved, but ban failed: {exc}"
            )
    else:
        await update.effective_message.reply_text(
            f"⚠️ {moderation_confirmation(user, update.effective_user, 'warned')}\n"
            f"Warnings: {count}/3\nReason: {html.escape(reason)}",
            parse_mode="HTML"
        )


async def warnings(update, context):
    if not await require_admin(update, context): return
    user = await get_target_user(update, context) or update.effective_user
    with connect() as con:
        rows = con.execute("SELECT reason,created_at FROM warnings WHERE chat_id=? AND user_id=? ORDER BY rowid DESC LIMIT 20",
                           (update.effective_chat.id, user.id)).fetchall()
    if not rows:
        await update.effective_message.reply_text("No warnings found."); return
    await update.effective_message.reply_text("Warnings:\n" + "\n".join(f"• {r['reason']} ({r['created_at'][:10]})" for r in rows))



async def unwarn(update, context):
    user = await get_target_user(update, context)
    if not user:
        await update.effective_message.reply_text("Reply to a user or provide @username/user ID."); return
    if not await owner_moderation_guard(update, context, user.id): return
    with connect() as con:
        row = con.execute("SELECT rowid FROM warnings WHERE chat_id=? AND user_id=? ORDER BY rowid DESC LIMIT 1",
                          (update.effective_chat.id, user.id)).fetchone()
        if row:
            con.execute("DELETE FROM warnings WHERE rowid=?", (row["rowid"],))
    await update.effective_message.reply_text((moderation_confirmation(user, update.effective_user, "had one warning removed") if row else "No warnings to remove."), parse_mode="HTML")


# ------------------------------- SOCIAL / EXTRA COMMANDS -------------------------------

async def setwaifuimage(update, context):
    """Owner sets the shared waifu image by replying to a Telegram photo."""
    if not await require_admin(update, context):
        return
    if update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.effective_message.reply_text("Use this command in a group where you are an admin.")
        return

    message = update.effective_message
    source = message.reply_to_message
    if not source or not source.photo:
        await message.reply_text(
            "Reply to a photo with [name].\n"
            "Example: reply to your image and send Rem"
        )
        return

    # Telegram file_id is stored by the bot and can be reused without external APIs.
    photo_file_id = source.photo[-1].file_id
    waifu_name = " ".join(context.args).strip() or "Custom Waifu"
    set_setting(0, "waifu_image", photo_file_id)
    set_setting(0, "waifu_name", waifu_name)

    # Apply the new shared image/name to existing assignments without resetting
    # each user's 12-hour timer or bond score.
    with connect() as con:
        con.execute(
            "UPDATE waifu_assignments SET waifu_name=?, photo_url=?",
            (waifu_name, photo_file_id),
        )

    await message.reply_text(
        f"✅ Waifu image saved!\nName: {html.escape(waifu_name)}\n"
        "This image is now global and will be used in every group. Existing timers and bond scores stay unchanged."
    )


async def waifu(update, context):
    """Assign a random tracked group member as the caller's waifu for 12 hours."""
    user = update.effective_message.reply_to_message.from_user if update.effective_message.reply_to_message else update.effective_user
    chat = update.effective_chat
    message = update.effective_message

    if not chat or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.reply_text("🌸 /waifu command group chat mein use karo.")
        return

    photo_file_id = get_setting(0, "waifu_image", "")

    now = datetime.now(timezone.utc)
    assignment = None
    with connect() as con:
        assignment = con.execute(
            "SELECT waifu_user_id, waifu_user_name, bond, assigned_at "
            "FROM group_waifu_assignments WHERE chat_id=? AND user_id=?",
            (chat.id, user.id),
        ).fetchone()

        if assignment and is_makda(assignment["waifu_user_id"]):
            assignment = None
        if assignment:
            try:
                assigned_at = datetime.fromisoformat(assignment["assigned_at"])
                if assigned_at.tzinfo is None:
                    assigned_at = assigned_at.replace(tzinfo=timezone.utc)
                if now - assigned_at >= timedelta(hours=12):
                    assignment = None
            except (TypeError, ValueError):
                assignment = None

        if not assignment:
            candidates = con.execute(
                "SELECT user_id, first_name, username FROM members "
                "WHERE chat_id=? AND user_id<>?",
                (chat.id, user.id),
            ).fetchall()
            candidates = [c for c in candidates if not is_makda(c["user_id"])]
            if not candidates:
                await message.reply_text(
                    "🌸 Abhi group ke aur members ka record nahi mila. Pehle kuch members group mein message bhejein, phir /waifu try karo."
                )
                return

            chosen = random.choice(candidates)
            waifu_user_id = chosen["user_id"]
            waifu_user_name = chosen["first_name"] or chosen["username"] or "Group Member"
            bond = random.randint(1, 100)
            con.execute(
                """INSERT INTO group_waifu_assignments
                   (chat_id, user_id, waifu_user_id, waifu_user_name, bond, assigned_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(chat_id,user_id) DO UPDATE SET
                   waifu_user_id=excluded.waifu_user_id,
                   waifu_user_name=excluded.waifu_user_name,
                   bond=excluded.bond, assigned_at=excluded.assigned_at""",
                (chat.id, user.id, waifu_user_id, waifu_user_name, bond, now.isoformat()),
            )
        else:
            waifu_user_id = assignment["waifu_user_id"]
            waifu_user_name = assignment["waifu_user_name"]
            bond = assignment["bond"]

    caller_tag = command_user_tag(user)
    waifu_tag = f'<a href="tg://user?id={waifu_user_id}">{html.escape(waifu_user_name)}</a>'
    caption = (
        f"🌸 {caller_tag}'s waifu today is {waifu_tag}!\n"
        f"💗 Bond: <b>{bond}/100</b>\n"
        "⏳ New waifu after 12 hours."
    )
    if photo_file_id:
        await message.reply_photo(photo=photo_file_id, caption=caption, parse_mode="HTML")
    else:
        await message.reply_text(caption, parse_mode="HTML")


async def marry(update, context):
    """Send a one-minute marriage proposal; only the tagged user can answer."""
    if not await require_reply_target(update): return
    user1 = update.effective_user
    msg = update.effective_message
    chat = update.effective_chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await msg.reply_text("Use /marry in a group to propose 💍")
        return

    target = await get_target_user(update, context)
    if not target:
        await msg.reply_text(
            "Usage: reply to a member with /marry, or use /marry @username."
        )
        return
    if target.id == user1.id:
        await msg.reply_text("You cannot marry yourself 😅")
        return
    if target.is_bot:
        await msg.reply_text("Bots cannot be married.")
        return

    a, b = sorted((user1.id, target.id))
    with connect() as con:
        existing = con.execute(
            "SELECT user1,user2 FROM marriages WHERE chat_id=? AND (user1=? OR user2=? OR user1=? OR user2=?)",
            (chat.id, user1.id, user1.id, target.id, target.id)
        ).fetchone()
        if existing:
            await msg.reply_text(
                "💍 One of these members is already listed in a group marriage."
            )
            return
        pending = con.execute(
            "SELECT 1 FROM pending_marriages WHERE chat_id=? AND ((proposer_id=? AND target_id=?) OR (proposer_id=? AND target_id=?)) AND expires_at>?",
            (chat.id, user1.id, target.id, target.id, user1.id, time.time())
        ).fetchone()
        if pending:
            await msg.reply_text("A proposal between these members is already waiting for an answer.")
            return

    import secrets
    proposal_id = secrets.token_urlsafe(8)
    expires_at = time.time() + 60
    with connect() as con:
        con.execute(
            "INSERT INTO pending_marriages(proposal_id,chat_id,proposer_id,target_id,expires_at) VALUES(?,?,?,?,?)",
            (proposal_id, chat.id, user1.id, target.id, expires_at)
        )

    proposer_tag = user_tag(user1)
    target_tag = user_tag(target)
    proposal_text = (
        f"💍 — {proposer_tag} proposed to {target_tag}.\n"
        "Only they can answer. The proposal expires in one minute.\n"
        + random.choice(["💐 Will this be a yes-story?", "🦋 A little group-chat fairytale begins.", "💌 Waiting for the big answer!"])
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("💚 Yes", callback_data=f"marry_yes:{proposal_id}"),
        InlineKeyboardButton("💔 No", callback_data=f"marry_no:{proposal_id}"),
    ]])
    await msg.reply_text(proposal_text, parse_mode="HTML", reply_markup=keyboard)


async def marriage_proposal_callback(update, context):
    query = update.callback_query
    action, proposal_id = query.data.split(":", 1)
    with connect() as con:
        row = con.execute(
            "SELECT chat_id,proposer_id,target_id,expires_at FROM pending_marriages WHERE proposal_id=?",
            (proposal_id,)
        ).fetchone()

    if not row:
        await query.answer("This proposal is no longer available.", show_alert=True)
        return
    if query.from_user.id != row["target_id"]:
        await query.answer("This proposal is only for the tagged user.", show_alert=True)
        return
    if time.time() > row["expires_at"]:
        with connect() as con:
            con.execute("DELETE FROM pending_marriages WHERE proposal_id=?", (proposal_id,))
        try:
            await query.edit_message_text("⌛ This marriage proposal has expired.")
        except TelegramError:
            pass
        await query.answer("Proposal expired.", show_alert=True)
        return

    if action == "marry_no":
        with connect() as con:
            con.execute("DELETE FROM pending_marriages WHERE proposal_id=?", (proposal_id,))
        await query.edit_message_text("💔 The marriage proposal was declined.")
        await query.answer("You declined the proposal.")
        return

    a, b = sorted((row["proposer_id"], row["target_id"]))
    with connect() as con:
        existing = con.execute(
            "SELECT 1 FROM marriages WHERE chat_id=? AND (user1=? OR user2=? OR user1=? OR user2=?)",
            (row["chat_id"], a, a, b, b)
        ).fetchone()
        if existing:
            con.execute("DELETE FROM pending_marriages WHERE proposal_id=?", (proposal_id,))
            await query.edit_message_text("💍 One of these members is already married in this group.")
            await query.answer("Proposal cannot be accepted.", show_alert=True)
            return
        con.execute(
            "INSERT INTO marriages(chat_id,user1,user2,created_at) VALUES(?,?,?,?)",
            (row["chat_id"], a, b, datetime.now(timezone.utc).isoformat())
        )
        con.execute("DELETE FROM pending_marriages WHERE proposal_id=?", (proposal_id,))

    try:
        proposer = await context.bot.get_chat(row["proposer_id"])
        recipient = await context.bot.get_chat(row["target_id"])
        marriage_text = (
            f"💍 {user_tag(proposer)} and {user_tag(recipient)} are now married "
            "in this group's fun marriage list!\n"
            + random.choice(["🎉 Wedding bells in the group chat!", "💐 A new duo unlocked!", "✨ Group lore just got a new chapter."])
        )
        media_items = social_media_list("marry")
        media = random.choice(media_items) if media_items else ""
        await query.edit_message_text(marriage_text, parse_mode="HTML")
        if media.startswith("photo:"):
            await context.bot.send_photo(row["chat_id"], media[6:], caption=marriage_text, parse_mode="HTML")
        elif media.startswith("video:"):
            await context.bot.send_video(row["chat_id"], media[6:], caption=marriage_text, parse_mode="HTML")
        elif media.startswith("animation:"):
            await context.bot.send_animation(row["chat_id"], media[10:], caption=marriage_text, parse_mode="HTML")
    except TelegramError:
        try:
            await query.edit_message_text("💍 Proposal accepted! They are now married in this group's fun marriage list.")
        except TelegramError:
            pass
    await query.answer("You said yes! 💍")


async def divorce(update, context):
    """End the caller's marriage; optionally reply to their spouse's message."""
    if not await require_reply_target(update): return
    msg = update.effective_message
    chat_id = update.effective_chat.id
    caller = update.effective_user
    spouse = msg.reply_to_message.from_user if msg.reply_to_message else None

    with connect() as con:
        if spouse:
            if spouse.id == caller.id or spouse.is_bot:
                await msg.reply_text("Reply to your spouse's message to divorce.")
                return
            a, b = sorted((caller.id, spouse.id))
            row = con.execute(
                "SELECT user1,user2 FROM marriages WHERE chat_id=? AND user1=? AND user2=?",
                (chat_id, a, b)
            ).fetchone()
        else:
            row = con.execute(
                "SELECT user1,user2 FROM marriages WHERE chat_id=? AND (user1=? OR user2=?)",
                (chat_id, caller.id, caller.id)
            ).fetchone()

        if not row:
            await msg.reply_text("💔 No matching marriage found. Reply to your spouse with /divorce, or use /divorce to end your own marriage.")
            return
        a, b = row["user1"], row["user2"]
        con.execute("DELETE FROM marriages WHERE chat_id=? AND user1=? AND user2=?", (chat_id, a, b))

    spouse_id = b if a == caller.id else a
    try:
        spouse_user = await context.bot.get_chat(spouse_id)
        spouse_tag = user_tag(spouse_user)
    except TelegramError:
        spouse_tag = f'<a href="tg://user?id={spouse_id}">your spouse</a>'
    divorce_caption = (f"💔 {user_tag(caller)} and {spouse_tag} are no longer married in this group's list.\n" +
                       random.choice(["📖 Another chapter closes.", "🌱 New beginnings unlocked.", "🎭 Group lore updated!"]))
    divorce_items = social_media_list("divorce")
    divorce_media = random.choice(divorce_items) if divorce_items else ""
    try:
        if divorce_media.startswith("photo:"):
            await msg.reply_photo(divorce_media[6:], caption=divorce_caption, parse_mode="HTML")
        elif divorce_media.startswith("video:"):
            await msg.reply_video(divorce_media[6:], caption=divorce_caption, parse_mode="HTML")
        elif divorce_media.startswith("animation:"):
            await msg.reply_animation(divorce_media[10:], caption=divorce_caption, parse_mode="HTML")
        else:
            await msg.reply_text(divorce_caption, parse_mode="HTML")
    except TelegramError:
        await msg.reply_text(divorce_caption, parse_mode="HTML")


async def marriages(update, context):
    if not await require_reply_target(update): return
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
                try: names.append((await context.bot.get_chat(uid)).full_name)
                except TelegramError: names.append(f"User {uid}")
        lines.append(f"• {names[0]} ❤️ {names[1]}")
    lines.append(random.choice(["💐 Love stories are part of the group lore.", "✨ More chapters may be added soon.", "💍 Keep the group romance fictional and fun!"]))
    await update.effective_message.reply_text("\n".join(lines))


async def addcoins(update, context):
    if not await require_privileged(update, context):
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
        f"💰 Added {amount} coins to {user_tag(target)}. New balance: {balance_of(chat_id, target.id)}.", parse_mode="HTML"
    )


# ------------------------------- AI MENTION REPLIES -------------------------------

AI_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "llama-3.3-70b-versatile").strip()
AI_ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"

AI_SYSTEM_PROMPT = (
    "You are a context-aware Telegram group assistant. Respond only when explicitly mentioned or replied to. "
    "with a fitting style chosen from humorous, inspirational, informative, casual, witty, "
    "enthusiastic, empathetic, convincing, and playful teasing. Understand Hindi, Hinglish, "
    "and English. Reply to light profanity with a clever, non-escalating comeback when suitable. "
    "Never produce explicit sexual content, threats, hateful abuse, or targeted harassment. "
    "If someone is upset or discussing something sensitive, be empathetic; answer questions "
    "accurately and admit uncertainty. Keep replies concise, varied, relevant, and in the "
    "language used. Do not claim to be human."
)

def message_mentions_bot(msg, bot_id, bot_username):
    """Only trigger on an explicit bot mention or a reply to the bot."""
    if msg.reply_to_message and msg.reply_to_message.from_user:
        if msg.reply_to_message.from_user.id == bot_id:
            return True
    body = msg.text or msg.caption or ""
    entities = list(msg.entities or []) + list(msg.caption_entities or [])
    for entity in entities:
        if entity.type == "text_mention" and entity.user and entity.user.id == bot_id:
            return True
        if entity.type == "mention" and bot_username:
            # Telegram entity offsets are UTF-16 units; regex fallback below also
            # handles mentions appearing after emoji/non-BMP characters.
            try:
                raw = body.encode("utf-16-le")[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le")
            except (UnicodeError, IndexError):
                raw = ""
            if raw.lstrip("@").casefold() == bot_username.casefold():
                return True
    if bot_username and re.search(rf"(?<![A-Za-z0-9_])@{re.escape(bot_username)}(?![A-Za-z0-9_])", body, re.IGNORECASE):
        return True
    return False

async def ai_reply(update, context, user_text):
    # Fail silently: no key/API response must never create a fallback message.
    if not AI_API_KEY:
        return
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    histories = context.application.bot_data.setdefault("ai_histories", {})
    history_key = (chat.id, user.id)
    history = histories.setdefault(history_key, [])
    context_text = ""
    replied = msg.reply_to_message
    if replied and replied.from_user and replied.from_user.id != context.bot.id:
        replied_text = replied.text or replied.caption or ""
        if replied_text:
            context_text = f"Message being replied to: {replied_text[:1200]}\n"
    visible_user_name = user.full_name
    user_content = context_text + f"{visible_user_name}: {user_text[:2500]}"
    messages = [{"role": "system", "content": AI_SYSTEM_PROMPT}]
    messages.extend(history[-8:])
    messages.append({"role": "user", "content": user_content})
    try:
        async with httpx.AsyncClient(timeout=35.0) as client:
            response = await client.post(
                AI_ENDPOINT,
                headers={"Authorization": f"Bearer {AI_API_KEY}", "Content-Type": "application/json"},
                json={"model": AI_MODEL, "messages": messages, "temperature": 0.85, "max_tokens": 220},
            )
            if response.is_error:
                # Log Groq's response body (without request headers/API key) so
                # hosting-side 404/401/400 errors can be diagnosed accurately.
                LOG.warning(
                    "Groq API returned HTTP %s. Response body: %s",
                    response.status_code, response.text[:1200]
                )
                response.raise_for_status()
            answer = response.json()["choices"][0]["message"]["content"].strip()
        if not answer:
            raise ValueError("AI returned an empty response")
        history.extend([{"role": "user", "content": user_content}, {"role": "assistant", "content": answer}])
        histories[history_key] = history[-12:]
        await msg.reply_text(answer[:4000])
    except Exception as exc:
        # Keep the group quiet if the AI provider is unavailable or returns bad data.
        LOG.warning("AI reply failed silently: %s", exc)
        return




async def endgame_command(update, context):
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user:
        return
    bd = context.application.bot_data
    atlas_state = bd.setdefault("atlas_games", {}).get(chat.id)
    imposter_state = bd.setdefault("imposter_games", {}).get(chat.id)
    state = atlas_state or imposter_state
    if not state:
        await update.effective_message.reply_text("There is no active game to end.")
        return
    if user.id != state.get("host") and not is_privileged(user.id):
        await update.effective_message.reply_text("Only the match host or an authorized account can end this match.")
        return
    if atlas_state:
        bd["atlas_games"].pop(chat.id, None)
    if imposter_state:
        bd["imposter_games"].pop(chat.id, None)
    await update.effective_message.reply_text("🛑 The game has been ended.")


# ------------------------------- EXTRA COMMANDS -------------------------------

def _font_map(src, dst):
    return str.maketrans(src, dst)

_LATIN = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
FONT_STYLES = {
    # Existing selected grid styles, represented with Unicode characters.
    "Serif": _font_map(_LATIN, "𝐚𝐛𝐜𝐝𝐞𝐟𝐠𝐡𝐢𝐣𝐤𝐥𝐦𝐧𝐨𝐩𝐪𝐫𝐬𝐭𝐮𝐯𝐰𝐱𝐲𝐳𝐀𝐁𝐂𝐃𝐄𝐅𝐆𝐇𝐈𝐉𝐊𝐋𝐌𝐍𝐎𝐏𝐐𝐑𝐒𝐓𝐔𝐕𝐖𝐗𝐘𝐙"),
    "Serif Italic": _font_map(_LATIN, "𝑎𝑏𝑐𝑑𝑒𝑓𝑔ℎ𝑖𝑗𝑘𝑙𝑚𝑛𝑜𝑝𝑞𝑟𝑠𝑡𝑢𝑣𝑤𝑥𝑦𝑧𝐴𝐵𝐶𝐷𝐸𝐹𝐺𝐻𝐼𝐽𝐾𝐿𝑀𝑁𝑂𝑃𝑄𝑅𝑆𝑇𝑈𝑉𝑊𝑋𝑌𝑍"),
    "Serif Bold": _font_map(_LATIN, "𝐚𝐛𝐜𝐝𝐞𝐟𝐠𝐡𝐢𝐣𝐤𝐥𝐦𝐧𝐨𝐩𝐪𝐫𝐬𝐭𝐮𝐯𝐰𝐱𝐲𝐳𝐀𝐁𝐂𝐃𝐄𝐅𝐆𝐇𝐈𝐉𝐊𝐋𝐌𝐍𝐎𝐏𝐐𝐑𝐒𝐓𝐔𝐕𝐖𝐗𝐘𝐙"),
    "Small Caps": _font_map(_LATIN, "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢABCDEFGHIJKLMNOPQRSTUVWXYZ"),
    "Sans": _font_map(_LATIN, "𝖺𝖻𝖼𝖽𝖾𝖿𝗀𝗁𝗂𝗃𝗄𝗅𝗆𝗇𝗈𝗉𝗊𝗋𝗌𝗍𝗎𝗏𝗐𝗑𝗒𝗓𝖠𝖡𝖢𝖣𝖤𝖥𝖦𝖧𝖨𝖩𝖪𝖫𝖬𝖭𝖮𝖯𝖰𝖱𝖲𝖳𝖴𝖵𝖶𝖷𝖸𝖹"),
    "Sans Bold": _font_map(_LATIN, "𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭"),
    # Canva-font approximations that work as normal Telegram text.
    "Lemon Milk": _font_map(_LATIN, "𝖠𝖡𝖢𝖣𝖤𝖥𝖦𝖧𝖨𝖩𝖪𝖫𝖬𝖭𝖮𝖯𝖰𝖱𝖲𝖳𝖴𝖵𝖶𝖷𝖸𝖹𝖠𝖡𝖢𝖣𝖤𝖥𝖦𝖧𝖨𝖩𝖪𝖫𝖬𝖭𝖮𝖯𝖰𝖱𝖲𝖳𝖴𝖵𝖶𝖷𝖸𝖹"),
    "Allura": _font_map(_LATIN, "𝒶𝒷𝒸𝒹ℯ𝒻ℊ𝒽𝒾𝒿𝓀𝓁𝓂𝓃ℴ𝓅𝓆𝓇𝓈𝓉𝓊𝓋𝓌𝓍𝓎𝓏𝒜ℬ𝒞𝒟ℰℱ𝒢ℋℐ𝒥𝒦ℒℳ𝒩𝒪𝒫𝒬ℛ𝒮𝒯𝒰𝒱𝒲𝒳𝒴𝒵"),
    "Lora": _font_map(_LATIN, "𝖺𝖻𝖼𝖽𝖾𝖿𝗀𝗁𝗂𝗃𝗄𝗅𝗆𝗇𝗈𝗉𝗊𝗋𝗌𝗍𝗎𝗏𝗐𝗑𝗒𝗓𝖠𝖡𝖢𝖣𝖤𝖥𝖦𝖧𝖨𝖩𝖪𝖫𝖬𝖭𝖮𝖯𝖰𝖱𝖲𝖳𝖴𝖵𝖶𝖷𝖸𝖹"),
    "Hallelujah": _font_map(_LATIN, "𝓪𝓫𝓬𝓭𝓮𝓯𝓰𝓱𝓲𝓳𝓴𝓵𝓶𝓷𝓸𝓹𝓺𝓻𝓼𝓽𝓾𝓿𝔀𝔁𝔂𝔃𝓐𝓑𝓒𝓓𝓔𝓕𝓖𝓗𝓘𝓙𝓚𝓛𝓜𝓝𝓞𝓟𝓠𝓡𝓢𝓣𝓤𝓥𝓦𝓧𝓨𝓩"),
    "Tan Pearl": _font_map(_LATIN, "𝒶𝒷𝒸𝒹ℯ𝒻ℊ𝒽𝒾𝒿𝓀𝓁𝓂𝓃ℴ𝓅𝓆𝓇𝓈𝓉𝓊𝓋𝓌𝓍𝓎𝓏𝒜ℬ𝒞𝒟ℰℱ𝒢ℋℐ𝒥𝒦ℒℳ𝒩𝒪𝒫𝒬ℛ𝒮𝒯𝒰𝒱𝒲𝒳𝒴𝒵"),
    "Brittany Signature": _font_map(_LATIN, "𝓪𝓫𝓬𝓭𝓮𝓯𝓰𝓱𝓲𝓳𝓴𝓵𝓶𝓷𝓸𝓹𝓺𝓻𝓼𝓽𝓾𝓿𝔀𝔁𝔂𝔃𝓐𝓑𝓒𝓓𝓔𝓕𝓖𝓗𝓘𝓙𝓚𝓛𝓜𝓝𝓞𝓟𝓠𝓡𝓢𝓣𝓤𝓥𝓦𝓧𝓨𝓩"),
}

async def font_command(update, context):
    msg = update.effective_message
    match = re.match(r"^/font(?:@[A-Za-z0-9_]+)?\s*\((.*)\)\s*$", msg.text or "", re.S)
    if not match or not match.group(1).strip():
        await msg.reply_text("Usage: /font(Your Name)")
        return
    text_value = match.group(1).strip()
    context.user_data["font_pending_text"] = text_value
    names = list(FONT_STYLES)
    rows = []
    for i in range(0, len(names), 2):
        rows.append([InlineKeyboardButton(name, callback_data=f"font:{update.effective_user.id}:{i+j}")
                     for j, name in enumerate(names[i:i+2])])
    await msg.reply_text("Choose a font style:", reply_markup=InlineKeyboardMarkup(rows))

async def font_callback(update, context):
    query = update.callback_query
    try:
        _, owner_id, style_index = query.data.split(":", 2)
        if query.from_user.id != int(owner_id):
            await query.answer("This font menu belongs to another user.", show_alert=True)
            return
        text_value = context.user_data.get("font_pending_text")
        index = int(style_index)
        style_name = list(FONT_STYLES)[index]
        if not text_value:
            await query.answer("Please run /font again.", show_alert=True)
            return
        await query.answer()
        await query.message.reply_text(text_value.translate(FONT_STYLES[style_name]))
        await query.message.delete()
    except (ValueError, IndexError, KeyError):
        await query.answer("This font menu has expired. Run /font again.", show_alert=True)

async def voice_command(update, context):
    msg = update.effective_message
    source = msg.reply_to_message
    text_value = " ".join(context.args).strip() or ((source.text or source.caption or "") if source else "")
    if not text_value:
        await msg.reply_text("Reply to text with /voice, or use /voice your text.")
        return
    try:
        from gtts import gTTS
        import io
        audio = io.BytesIO()
        gTTS(text_value[:3500], lang="en").write_to_fp(audio)
        audio.seek(0)
        await msg.reply_voice(voice=audio, filename="voice.mp3")
    except Exception as exc:
        LOG.warning("TTS failed: %s", exc)
        await msg.reply_text("Voice service unavailable. Install gTTS and check hosting internet access.")

async def translate_command(update, context):
    msg = update.effective_message
    target_lang = context.args[0].lower() if context.args else ""
    source = msg.reply_to_message
    text_value = " ".join(context.args[1:]).strip() or ((source.text or source.caption or "") if source else "")
    if not target_lang or not text_value:
        await msg.reply_text("Usage: reply to text with /tr hi, or /tr hi text to translate.")
        return
    try:
        from deep_translator import GoogleTranslator
        translated = await asyncio.to_thread(GoogleTranslator(source="auto", target=target_lang).translate, text_value[:4500])
        await msg.reply_text(translated[:4000])
    except Exception as exc:
        LOG.warning("Translation failed: %s", exc)
        await msg.reply_text("Translation failed. Check the language code (e.g. en, hi, fr, es) and try again.")

async def quote_command(update, context):
    msg = update.effective_message
    target = msg.reply_to_message
    if not target:
        await msg.reply_text("Reply to someone's message with /q. Use /q r or /q reply to show the original message.")
        return

    if context.args and context.args[0].lower() in ("r", "reply"):
        body = target.text or target.caption or "[Media message]"
        sender_name = target.from_user.full_name if target.from_user else (target.sender_chat.title if target.sender_chat else "Unknown")
        await msg.reply_text(f"↪️ {sender_name}:\n{body[:3500]}")
        return

    # Render a profile-and-name quote card as a Telegram static WEBP sticker.
    try:
        import io
        import math
        from PIL import Image, ImageDraw, ImageFont, ImageOps

        W = H = 512
        canvas = Image.new("RGB", (W, H), (25, 18, 39))
        pixels = canvas.load()

        # Purple gradient background.
        for y in range(H):
            for x in range(W):
                t = (x + y) / (W + H)
                pixels[x, y] = (
                    int(39 + 48 * t),
                    int(25 + 20 * t),
                    int(57 + 70 * t),
                )

        draw = ImageDraw.Draw(canvas)
        # Soft decorative snowflakes / sparkles.
        for cx, cy, radius in [
            (54, 62, 17), (444, 74, 20), (465, 286, 14),
            (62, 420, 13), (350, 455, 18), (270, 48, 10),
            (250, 350, 12), (115, 300, 9)
        ]:
            for angle in range(0, 180, 60):
                a = math.radians(angle)
                dx, dy = math.cos(a) * radius, math.sin(a) * radius
                draw.line((cx-dx, cy-dy, cx+dx, cy+dy), fill=(157, 139, 178), width=3)
            draw.ellipse((cx-3, cy-3, cx+3, cy+3), fill=(205, 190, 218))

        try:
            title_font = ImageFont.truetype("DejaVuSans-Bold.ttf", 29)
            body_font = ImageFont.truetype("DejaVuSans.ttf", 25)
            small_font = ImageFont.truetype("DejaVuSans.ttf", 17)
        except OSError:
            title_font = body_font = small_font = ImageFont.load_default()

        sender = target.from_user
        sender_name = sender.full_name if sender else (
            target.sender_chat.title if target.sender_chat else "Unknown"
        )
        sender_name = sender_name[:28]

        # Main quote panel.
        panel = Image.new("RGBA", (440, 330), (48, 36, 58, 235))
        panel_draw = ImageDraw.Draw(panel)
        panel_draw.rounded_rectangle((0, 0, 439, 329), radius=34, fill=(48, 36, 58, 238))
        panel_draw.rounded_rectangle((0, 0, 11, 329), radius=5, fill=(245, 240, 250, 255))
        canvas_rgba = canvas.convert("RGBA")
        canvas_rgba.alpha_composite(panel, (36, 112))
        canvas = canvas_rgba.convert("RGB")
        draw = ImageDraw.Draw(canvas)

        # Fetch the replied-to user's Telegram profile photo when available.
        avatar = None
        if sender:
            try:
                photos = await context.bot.get_user_profile_photos(sender.id, limit=1)
                if photos.total_count and photos.photos:
                    photo_file = await context.bot.get_file(photos.photos[0][-1].file_id)
                    avatar_bytes = io.BytesIO()
                    await photo_file.download_to_memory(avatar_bytes)
                    avatar_bytes.seek(0)
                    avatar = Image.open(avatar_bytes).convert("RGB")
            except Exception as avatar_error:
                LOG.info("Could not fetch quote avatar: %s", avatar_error)

        avatar_size = 82
        if avatar:
            avatar = ImageOps.fit(avatar, (avatar_size, avatar_size), centering=(0.5, 0.35))
        else:
            avatar = Image.new("RGB", (avatar_size, avatar_size), (112, 88, 143))
            ad = ImageDraw.Draw(avatar)
            initials = "".join(part[0] for part in sender_name.split()[:2]).upper() or "?"
            try:
                initials_font = ImageFont.truetype("DejaVuSans-Bold.ttf", 30)
            except OSError:
                initials_font = ImageFont.load_default()
            bb = ad.textbbox((0, 0), initials, font=initials_font)
            ad.text(((avatar_size-(bb[2]-bb[0]))//2, (avatar_size-(bb[3]-bb[1]))//2-2),
                    initials, font=initials_font, fill=(255, 255, 255))

        # Circular avatar with a light border.
        mask = Image.new("L", (avatar_size, avatar_size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, avatar_size-1, avatar_size-1), fill=255)
        canvas.paste(avatar, (57, 137), mask)
        draw = ImageDraw.Draw(canvas)
        draw.ellipse((55, 135, 141, 221), outline=(238, 225, 250), width=4)

        # Name line.
        name_x = 157
        name_y = 157
        max_name_width = 285
        while draw.textbbox((0, 0), sender_name, font=title_font)[2] > max_name_width:
            if title_font.size <= 16:
                break
            title_font = ImageFont.truetype("DejaVuSans-Bold.ttf", title_font.size - 1)
        draw.text((name_x, name_y), sender_name, font=title_font, fill=(220, 244, 168))
        draw.text((name_x, name_y + 43), "♡", font=title_font, fill=(210, 198, 220))

        # Quote text.
        quote_text = (target.text or target.caption or "").strip()
        if not quote_text:
            if target.photo:
                quote_text = "📷 Photo"
            elif target.video:
                quote_text = "🎬 Video"
            elif target.animation:
                quote_text = "GIF"
            elif target.voice:
                quote_text = "🎤 Voice message"
            elif target.sticker:
                quote_text = "✨ Sticker"
            else:
                quote_text = "✨"

        quote_text = quote_text[:420]
        max_width = 365
        wrapped = []
        current = ""
        for word in quote_text.split():
            trial = (current + " " + word).strip()
            if draw.textbbox((0, 0), trial, font=body_font)[2] <= max_width or not current:
                current = trial
            else:
                wrapped.append(current)
                current = word
        if current:
            wrapped.append(current)

        # Fit longer messages into the card.
        while len(wrapped) > 6 and body_font.size > 16:
            body_font = ImageFont.truetype("DejaVuSans.ttf", body_font.size - 1)
            wrapped = []
            current = ""
            for word in quote_text.split():
                trial = (current + " " + word).strip()
                if draw.textbbox((0, 0), trial, font=body_font)[2] <= max_width or not current:
                    current = trial
                else:
                    wrapped.append(current)
                    current = word
            if current:
                wrapped.append(current)
        wrapped = wrapped[:6]

        y = 257
        for line in wrapped:
            draw.text((76, y), line, font=body_font, fill=(250, 246, 252))
            y += max(29, body_font.size + 7)

        draw.text((76, 405), "❝", font=title_font, fill=(192, 171, 207))
        draw.text((76, 452), "QUOTED MESSAGE", font=small_font, fill=(195, 180, 207))

        sticker = io.BytesIO()
        canvas.save(sticker, format="WEBP", quality=88, method=6)
        sticker.seek(0)
        await msg.reply_sticker(sticker, connect_timeout=20, read_timeout=20)
    except Exception as exc:
        LOG.warning("Quote sticker render failed: %s", exc)
        body = target.text or target.caption
        sender_name = target.from_user.full_name if target.from_user else "User"
        if body:
            await msg.reply_text(f"❝ {sender_name} ❞\n{body[:3500]}")
        else:
            await msg.reply_text("Couldn't create the quote sticker for this message. Try /q r to show the original message.")

async def admins_command(update, context):
    admins = await context.bot.get_chat_administrators(update.effective_chat.id)
    lines = ["👮 Group admins:"]
    for a in admins:
        if not is_makda(a.user.id):
            lines.append(f"• {html.escape(a.user.full_name)} — <code>{a.user.id}</code>")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")

async def report_command(update, context):
    msg = update.effective_message
    target = msg.reply_to_message.from_user if msg.reply_to_message else None
    if not target:
        await msg.reply_text("Reply to the user's message with /report [reason].")
        return
    reason = " ".join(context.args[1:] if not update.effective_message.reply_to_message and context.args else context.args) or "No reason provided"
    report_text = (f"🚨 <b>Member report</b>\n"
                   f"Reported: {user_tag(target)}\n"
                   f"Reported by: {user_tag(update.effective_user)}\n"
                   f"Chat: {html.escape(update.effective_chat.title or str(update.effective_chat.id))}\n"
                   f"Reason: {html.escape(reason)}")
    admins = await context.bot.get_chat_administrators(update.effective_chat.id)
    sent = 0
    for admin in admins:
        if admin.user.is_bot:
            continue
        try:
            await context.bot.send_message(admin.user.id, report_text, parse_mode="HTML")
            sent += 1
        except TelegramError:
            pass
    await msg.reply_text("✅ Report sent to admins." if sent else "Report noted, but admins must start the bot in private to receive DMs.")

async def owner_command(update, context):
    try:
        chat = await context.bot.get_chat(update.effective_chat.id)
        owner = chat.get_member if False else None
        admins = await context.bot.get_chat_administrators(update.effective_chat.id)
        creator = next((a.user for a in admins if a.status == "creator"), None)
        if creator:
            await update.effective_message.reply_text(f"👑 Group owner: {user_tag(creator)}", parse_mode="HTML")
        else:
            await update.effective_message.reply_text("Could not identify the group owner.")
    except TelegramError as exc:
        await update.effective_message.reply_text(f"Could not find group owner: {exc}")

async def id_command(update, context):
    msg = update.effective_message
    target = await get_target_user(update, context) if (msg.reply_to_message or context.args) else update.effective_user
    if not target:
        await msg.reply_text("User not found. Reply to them or use a known @username/user ID.")
        return
    await msg.reply_text(f"User ID: {target.id}\\nChat ID: {update.effective_chat.id}")


async def intro_command(update, context):
    msg = update.effective_message
    if not msg.reply_to_message or not msg.reply_to_message.from_user:
        await msg.reply_text("Reply to a member's message with /intro. The bot can only show an intro if one has been saved.")
        return
    uid = msg.reply_to_message.from_user.id
    intro = get_setting(update.effective_chat.id, f"intro:{uid}", "")
    await msg.reply_text(intro or "No intro saved for this member.")

async def isdeleted_command(update, context):
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /isdeleted USER_ID")
        return
    uid = int(context.args[0])
    try:
        user = await context.bot.get_chat(uid)
        await update.effective_message.reply_text(f"Telegram returned an account for ID {uid}: {user.first_name or 'User'}.")
    except TelegramError:
        await update.effective_message.reply_text("Telegram could not resolve this ID. This does not prove the account is deleted; privacy or API limits can cause this too.")

# 2,500+ distinct, age-appropriate prompts per game, generated from curated
# combinations. Used prompt IDs are stored per group and game in SQLite.
TRUTH_TOPICS = [
    "a small achievement", "a funny childhood memory", "a skill you want to learn", "a book or story you enjoyed",
    "a movie that surprised you", "a song that lifts your mood", "a food combination you like", "a place you would like to visit",
    "a hobby you might try", "a subject you find interesting", "a moment you felt proud", "a time you helped someone",
    "a kind thing someone did for you", "a harmless habit you have", "a talent people may not expect", "a funny misunderstanding",
    "a game you enjoy", "a character you admire", "a fictional world you would explore", "a useful thing you learned recently",
    "a goal for this year", "a skill you are improving", "a tradition you enjoy", "a celebration you remember",
    "a memorable school moment", "a funny group-chat moment", "a harmless unpopular opinion", "a tiny thing that annoys you",
    "something that makes you laugh", "a sound you find relaxing", "your favourite kind of weather", "an ideal weekend activity",
    "a creative idea you have had", "a gadget you find useful", "a sport you enjoy watching", "a team activity you like",
    "a language you would like to learn", "a question you wish people asked", "a compliment you remember", "a lesson from a mistake",
    "a time you changed your mind", "a fictional character you relate to", "a simple thing you are grateful for", "a dream project",
    "a memory from a trip", "a fun fact you know", "a small fear you have overcome", "a topic you could discuss for hours",
    "a personal rule you try to follow", "something new you want to experience",
]
TRUTH_FRAMES = [
    "What is one thing you genuinely enjoy about {topic}?", "What is the funniest detail you remember about {topic}?",
    "When did you last think about {topic}?", "What would you change about {topic}, if anything?",
    "Who first introduced you to {topic}?", "What is one detail about {topic} that people might not guess?",
    "How has your opinion of {topic} changed over time?", "What is the best advice you have heard about {topic}?",
    "What is one question you have about {topic}?", "Which part of {topic} matters most to you?",
    "What would your younger self think about {topic}?", "What is a funny story connected to {topic}?",
    "What is something you would like to learn about {topic}?", "What is one misconception people have about {topic}?",
    "If you could improve one part of {topic}, what would it be?", "What makes {topic} memorable for you?",
    "What is the most unexpected thing about {topic}?", "What is one word you associate with {topic}, and why?",
    "Would you rather do more or less of {topic}? Why?", "What is a simple way to make {topic} better?",
    "What is one harmless secret opinion you have about {topic}?", "What is the first thing that comes to mind about {topic}?",
    "What would you tell a friend who is curious about {topic}?", "What is one small detail about {topic} you appreciate?",
    "Which memory involving {topic} would you happily relive?", "What is something about {topic} that makes you curious?",
    "What is the most creative use you can imagine for {topic}?", "How would you explain {topic} in one sentence?",
    "What is one thing you would like to try related to {topic}?", "What is a positive surprise you had involving {topic}?",
    "Which fictional character would be best at {topic}?", "What would make {topic} more fun for everyone?",
    "What is one thing you used to misunderstand about {topic}?", "What is a light-hearted debate you have about {topic}?",
    "If {topic} had a theme song, what would it be?", "What is one thing you would keep exactly the same about {topic}?",
    "What is the most useful thing {topic} has taught you?", "What is a funny nickname you could give {topic}?",
    "What would you rate your interest in {topic}, and why?", "What is one way {topic} brings people together?",
    "What is a small challenge connected to {topic} that you would enjoy?", "What is the most unusual fact you know about {topic}?",
    "What would you ask an expert about {topic}?", "What is one positive memory that {topic} brings back?",
    "How would you make a beginner enjoy {topic}?", "What is one thing about {topic} you have never tried?",
    "Which season best matches {topic}, in your opinion?", "What is a harmless myth you once believed about {topic}?",
    "What would you put in a beginner's guide to {topic}?", "What is one new perspective you gained from {topic}?",
]
DARE_TOPICS = [
    "your favourite hobby", "a made-up superhero", "a rainy afternoon", "your favourite snack", "a talking animal",
    "a trip to the moon", "a school subject", "a friendly robot", "a sports commentary", "a mystery story",
    "a dream holiday", "a fantasy kingdom", "a new invention", "a cartoon character", "a cooking show",
    "a space adventure", "a detective", "a music festival", "a video game", "a time machine",
    "a tiny dragon", "a comedy scene", "a weather report", "a travel guide", "a sports team",
    "a magical library", "a famous landmark", "a secret garden", "a talking tree", "a silly advertisement",
    "a future city", "a friendly alien", "a treasure map", "a superhero school", "a wildlife documentary",
    "a fictional restaurant", "a helpful app", "a day without phones", "a dream job", "a new holiday",
    "a book cover", "a movie trailer", "a dance routine", "a funny news headline", "a pet with a job",
    "an underwater city", "a mountain adventure", "a festival", "a time-travelling chef", "a talking bicycle",
]
DARE_FRAMES = [
    "Describe {topic} in exactly five words.", "Give a 10-second imaginary news report about {topic}.",
    "Invent a cheerful slogan for {topic}.", "Explain {topic} as if you are a sports commentator.",
    "Tell a 20-second completely fictional story about {topic}.", "Make three sound effects for {topic} using only your voice.",
    "Create a two-line rhyme about {topic}.", "Make a tiny text-art version of {topic} in the group chat.",
    "Use three emojis to represent {topic}, then explain them.", "Give {topic} a funny but friendly nickname.",
    "Describe {topic} without saying its name; let the group guess.", "Make up a 5-second theme tune for {topic}.",
    "Pretend to host a cooking show featuring {topic}.", "Give {topic} an award and explain why it won.",
    "Act out a silent 5-second scene about {topic}.", "Create a one-sentence movie tagline for {topic}.",
    "Explain {topic} using only simple words.", "Invent a fictional backstory for {topic}.",
    "Say one kind, encouraging sentence inspired by {topic}.", "Make a harmless tongue-twister involving {topic}.",
    "Describe {topic} like a museum tour guide.", "Give a weather forecast for {topic}.",
    "Create a three-item bucket list for {topic}.", "Make up a new rule for a game about {topic}.",
    "Describe {topic} in a dramatic documentary voice.", "Write a tiny poem about {topic} in the chat.",
    "Invent a mascot for {topic} and describe it.", "Give {topic} a rating out of ten with a funny reason.",
    "Explain why {topic} deserves its own celebration.", "Make a friendly advertisement for {topic}.",
    "Describe {topic} as if it were a person arriving at a party.", "Create a short quiz question about {topic}.",
    "Name a fictional theme-park ride based on {topic}.", "Give {topic} a superhero power and a weakness.",
    "Make a three-step beginner guide to {topic}.", "Describe {topic} using only questions for 15 seconds.",
    "Invent a funny headline about {topic}.", "Give a 10-second acceptance speech on behalf of {topic}.",
    "Compare {topic} to an everyday object in a playful way.", "Create a fictional review of {topic} in two sentences.",
    "Explain {topic} as if you are speaking to a friendly alien.", "Make up a new word that would suit {topic} and define it.",
    "Describe {topic} with a beginning, middle, and ending in 20 seconds.", "Give {topic} a colour, a sound, and a smell—imaginary only.",
    "Create a friendly debate topic about {topic}.", "Invent a mascot chant for {topic}.",
    "Tell the group one surprising fictional fact about {topic}.", "Turn {topic} into the title of a comedy movie.",
    "Describe {topic} like a sports final commentary.", "Give {topic} a motto that is no more than six words.",
]
TRUTHS = [frame.format(topic=topic) for topic in TRUTH_TOPICS for frame in TRUTH_FRAMES]
DARES = [frame.format(topic=topic) for topic in DARE_TOPICS for frame in DARE_FRAMES]


def next_truth_dare_prompt(chat_id, game, prompts):
    """Pick without repeats per chat/game; automatically begin a fresh round on exhaustion."""
    with connect() as con:
        con.execute("INSERT OR IGNORE INTO truth_dare_rounds(chat_id,game,round_no) VALUES(?,?,1)", (chat_id, game))
        row = con.execute("SELECT round_no FROM truth_dare_rounds WHERE chat_id=? AND game=?", (chat_id, game)).fetchone()
        used = {r[0] for r in con.execute("SELECT prompt_id FROM truth_dare_used WHERE chat_id=? AND game=?", (chat_id, game)).fetchall()}
        if len(used) >= len(prompts):
            con.execute("DELETE FROM truth_dare_used WHERE chat_id=? AND game=?", (chat_id, game))
            round_no = row["round_no"] + 1
            con.execute("UPDATE truth_dare_rounds SET round_no=? WHERE chat_id=? AND game=?", (round_no, chat_id, game))
            used = set()
        else:
            round_no = row["round_no"]
        available = list(set(range(len(prompts))) - used)
        prompt_id = random.choice(available)
        con.execute("INSERT INTO truth_dare_used(chat_id,game,prompt_id) VALUES(?,?,?)", (chat_id, game, prompt_id))
    return prompts[prompt_id], round_no, len(prompts) - len(used) - 1


async def truth_command(update, context):
    prompt, _, _ = next_truth_dare_prompt(update.effective_chat.id, "truth", TRUTHS)
    await update.effective_message.reply_text(f"💬 TRUTH\n\n{prompt}")


async def dare_command(update, context):
    prompt, _, _ = next_truth_dare_prompt(update.effective_chat.id, "dare", DARES)
    await update.effective_message.reply_text(f"🎯 DARE\n\n{prompt}")

# Global media keys live in settings.chat_id=0 and are shared across all groups.
SOCIAL_MEDIA_KEYS = {
    "kiss":"kissmedia", "hug":"hugmedia", "slap":"slapmedia", "punch":"punchmedia",
    "bite":"bitemedia", "murder":"murdermedia", "marry":"marrymedia", "divorce":"divorcemedia",
    "love":"social_media_love", "crush":"social_media_crush", "look":"social_media_look",
    "brain":"social_media_brain", "stupid_meter":"social_media_stupid_meter",
    "kickk":"social_media_kickk", "pat":"social_media_pat"
}

def social_media_list(action):
    raw = get_setting(0, SOCIAL_MEDIA_KEYS[action], "")
    if not raw: return []
    try:
        data = json.loads(raw)
        if isinstance(data, list): return [x for x in data if isinstance(x, str)]
    except Exception:
        pass
    return [raw]
SOCIAL_LINES = {
    "kiss":"💋 {a} sends a friendly kiss to {b}.", "hug":"🫂 {a} gives {b} a hug.",
    "slap":"🖐️ {a} playfully slaps {b}.", "punch":"🥊 {a} playfully punches {b}.",
    "bite":"🦷 {a} gives {b} a playful nibble.", "murder":"🎭 {a} defeats {b} in a fictional game scene.",
    "love":"❤️ {a} sends love to {b}.", "crush":"💘 {a}, your fictional crush check is {n}%!",
    "look":"✨ {b}'s style rating: {n}/100 (just for fun).", "brain":"🧠 {b}'s brain-power score: {n}/100 (just for fun).",
    "stupid_meter":"🤪 {b}'s silly-meter: {n}/100 (just for fun).",
    "kickk":"🦵 {a} kicked {b}.", "pat":"🫳 {a} patted {b}."
}

# Short, rotating captions keep every social interaction fresh.
SOCIAL_CAPTIONS = {
    "kiss": ["💌 A little affection delivered!", "✨ Certified sweet moment.", "💗 Cupid has entered the chat."],
    "hug": ["🧸 +100 comfort points unlocked!", "☁️ Sending a little warmth.", "💞 Hug successfully delivered."],
    "slap": ["🎬 Plot twist of the day!", "😵 That came out of nowhere.", "🫢 The group chat witnessed everything."],
    "punch": ["🥊 Combo move completed!", "🎮 Respawn and try again.", "💥 What a dramatic entrance!"],
    "bite": ["🍪 Someone looked snackable.", "🐾 Tiny chaos, maximum cuteness.", "😋 Snack attack complete!"],
    "murder": ["🎭 Fictional scene complete — everyone respawned.", "🕹️ Just a game moment; no real harm.", "🎬 Dramatic plot twist unlocked."],
    "love": ["💖 Wholesome energy detected.", "🌷 Keep spreading kindness.", "✨ The vibe is immaculate."],
    "crush": ["💌 Secret admirer alert!", "🦋 Butterflies spotted.", "🤫 Keep this little secret safe."],
    "look": ["🪞 The style committee has spoken.", "✨ Main-character energy check.", "🌟 Rating is purely for fun!"],
    "brain": ["🧠 Big-brain moment?", "📚 Knowledge loading...", "⚡ Brainpower scan complete."],
    "stupid_meter": ["🤪 Certified silly moment.", "🎪 Chaos level: adorable.", "😂 Just for laughs, of course."],
    "kickk": ["🚀 Direct flight to the next dimension!", "🛫 One-way ticket to timeout island.", "🎮 Respawn at the group lobby!"],
    "pat": ["✨ +100 comfort points unlocked!", "🐾 Gentle pat successfully delivered.", "🌼 Good vibes restored."]
}
async def social_action(update, context, action):
    msg = update.effective_message
    if not await require_reply_target(update): return
    target = msg.reply_to_message.from_user
    actor = update.effective_user
    if action == "kiss":
        if target.id == actor.id:
            await msg.reply_text("You cannot send a kiss request to yourself!"); return
        if target.is_bot:
            await msg.reply_text("🤖 Bots cannot accept kiss requests."); return
        try:
            member = await context.bot.get_chat_member(update.effective_chat.id, target.id)
            if member.status in ("left", "kicked"):
                await msg.reply_text("That member is no longer in this group."); return
        except TelegramError:
            await msg.reply_text("I cannot verify that member in this group."); return
        import secrets
        proposal_id = secrets.token_urlsafe(8)
        with connect() as con:
            con.execute("DELETE FROM pending_kisses WHERE expires_at<=?", (time.time(),))
            existing = con.execute("SELECT 1 FROM pending_kisses WHERE chat_id=? AND sender_id=? AND target_id=? AND expires_at>?", (update.effective_chat.id, actor.id, target.id, time.time())).fetchone()
            if existing:
                await msg.reply_text("A kiss request is already waiting for this member."); return
            con.execute("INSERT INTO pending_kisses(proposal_id,chat_id,sender_id,target_id,expires_at) VALUES(?,?,?,?,?)", (proposal_id, update.effective_chat.id, actor.id, target.id, time.time()+60))
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("💗 Accept", callback_data=f"kiss_yes:{proposal_id}"),
            InlineKeyboardButton("❌ Decline", callback_data=f"kiss_no:{proposal_id}")
        ]])
        await msg.reply_text(
            f"💌 {command_user_tag(actor)} sent a kiss request to {user_tag(target)}.\n"
            "Only the tagged member can accept or decline. This request expires in one minute.",
            parse_mode="HTML", reply_markup=keyboard)
        return
    if is_makda(target.id) and action in ("slap", "kickk"):
        await msg.reply_text("🛡️ This account cannot be targeted with that command."); return
    if target.is_bot and (target.username or "").lower() != "yoursturlyai":
        await msg.reply_text("🤖 Bots cannot be targeted."); return
    if target.is_bot and (target.username or "").lower() == "yoursturlyai":
        owner_name=html.escape(os.getenv("OWNER_NAME", "the bot owner"))
        if action=="love":
            line=f"❤️ Loyal For {owner_name}"
        elif action=="crush":
            line=f"💘 Bot's secret crush is {owner_name}."
        else:
            await msg.reply_text("🤖 This bot is only available for /love and /crush."); return
    elif action=="love":
        score=random.randint(55,100)
        line=(f"<b>Love Meter Report ❤️</b>\n— {command_user_tag(actor)} ♡ {user_tag(target)} ❤️\n"
              f"Love Compatibility - {score}%")
    elif action=="crush":
        with connect() as con:
            candidates = con.execute(
                "SELECT user_id, first_name, username FROM members WHERE chat_id=? AND user_id<>?",
                (update.effective_chat.id, target.id)
            ).fetchall()
        candidates = [c for c in candidates if not is_makda(c["user_id"])]
        if not candidates:
            await msg.reply_text("Not enough known group members to choose a random crush yet.")
            return
        chosen = random.choice(candidates)
        crush_name = chosen["first_name"] or chosen["username"] or "Group Member"
        crush_tag = f'<a href="tg://user?id={chosen["user_id"]}">{html.escape(crush_name)}</a>'
        score=random.randint(0,100)
        line=f"💘 ‐ {user_tag(target)}'s secret crush is {crush_tag}\nCrush Level - {score}%"
    else:
        line = SOCIAL_LINES[action].format(a=command_user_tag(actor), b=user_tag(target), n=random.randint(1,100))
    caption = random.choice(SOCIAL_CAPTIONS.get(action, ["✨ Social moment unlocked!"]))
    line = f"{line}\n{caption}"
    media_items = social_media_list(action) if action in SOCIAL_MEDIA_KEYS else []
    media = random.choice(media_items) if media_items else ""
    try:
        if media:
            if media.startswith("photo:"): await msg.reply_photo(media[6:], caption=line, parse_mode="HTML")
            elif media.startswith("video:"): await msg.reply_video(media[6:], caption=line, parse_mode="HTML")
            elif media.startswith("animation:"): await msg.reply_animation(media[10:], caption=line, parse_mode="HTML")
            else: await msg.reply_text(line, parse_mode="HTML")
        else:
            await msg.reply_text(line, parse_mode="HTML")
    except TelegramError:
        await msg.reply_text(line, parse_mode="HTML")


async def kiss_consent_callback(update, context):
    query = update.callback_query
    action, proposal_id = query.data.split(":", 1)
    with connect() as con:
        row = con.execute("SELECT chat_id,sender_id,target_id,expires_at FROM pending_kisses WHERE proposal_id=?", (proposal_id,)).fetchone()
    if not row:
        await query.answer("This request is no longer available.", show_alert=True); return
    if query.from_user.id != row["target_id"]:
        await query.answer("Only the tagged member can answer this request.", show_alert=True); return
    if time.time() > row["expires_at"]:
        with connect() as con: con.execute("DELETE FROM pending_kisses WHERE proposal_id=?", (proposal_id,))
        await query.edit_message_text("⌛ The kiss request has expired.")
        await query.answer("Request expired.", show_alert=True); return
    with connect() as con:
        con.execute("DELETE FROM pending_kisses WHERE proposal_id=?", (proposal_id,))
    if action == "kiss_no":
        await query.edit_message_text("❌ The kiss request was declined.")
        await query.answer("You declined the request."); return
    try:
        sender = await context.bot.get_chat(row["sender_id"])
        target = await context.bot.get_chat(row["target_id"])
    except TelegramError:
        await query.edit_message_text("💗 Kiss request accepted!")
        await query.answer("Accepted."); return
    line = f"💋 {command_user_tag(sender)} sends a friendly kiss to {user_tag(target)}\n{random.choice(SOCIAL_CAPTIONS['kiss'])}"
    media_items = social_media_list("kiss")
    media = random.choice(media_items) if media_items else ""
    try:
        if media.startswith("photo:"):
            await query.message.reply_photo(media[6:], caption=line, parse_mode="HTML")
        elif media.startswith("video:"):
            await query.message.reply_video(media[6:], caption=line, parse_mode="HTML")
        elif media.startswith("animation:"):
            await query.message.reply_animation(media[10:], caption=line, parse_mode="HTML")
        else:
            await query.message.reply_text(line, parse_mode="HTML")
        await query.edit_message_text("💗 Kiss request accepted!")
    except TelegramError:
        await query.edit_message_text("💗 Kiss request accepted!")
    await query.answer("You accepted the request.")

async def setmedia_command(update, context):
    """Global social media setter for the bot owner and elevated account."""
    msg = update.effective_message
    if not update.effective_user or not is_privileged(update.effective_user.id):
        await msg.reply_text("🔒 This command is restricted.")
        return
    if update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await msg.reply_text("Use /setmedia in a group.")
        return
    if not context.args:
        await msg.reply_text(
            "Reply to a photo, video, or GIF with /setmedia <action>\n"
            "Actions: waifu, kiss, hug, slap, punch, bite, murder, marry, divorce, love, crush, look, brain, stupid_meter, kickk, pat."
        )
        return
    action = context.args[0].lower().lstrip("/")
    if action not in SOCIAL_MEDIA_KEYS and action != "waifu":
        await msg.reply_text("Unknown social action.")
        return
    source = msg.reply_to_message
    if not source:
        await msg.reply_text(f"Reply to a photo, video, or GIF with /setmedia {action}.")
        return
    if source.photo:
        value = "photo:" + source.photo[-1].file_id
    elif source.video:
        value = "video:" + source.video.file_id
    elif source.animation:
        value = "animation:" + source.animation.file_id
    else:
        await msg.reply_text("Supported media: photo, video, or GIF.")
        return
    if action == "waifu":
        if not value.startswith("photo:"):
            await msg.reply_text("Waifu media must be a photo.")
            return
        set_setting(0, "waifu_image", value[6:])
        total = 1
    else:
        items = social_media_list(action)
        items.append(value)
        set_setting(0, SOCIAL_MEDIA_KEYS[action], json.dumps(items))
        total = len(items)
    await msg.reply_text(f"✅ {action.title()} media saved globally. Total: {total}.")


async def medialists_command(update, context):
    if not update.effective_user or not is_privileged(update.effective_user.id):
        await update.effective_message.reply_text("🔒 This command is restricted to authorized accounts.")
        return
    lines = ["<b>Saved social media</b>"]
    for action in SOCIAL_MEDIA_KEYS:
        items = social_media_list(action)
        if items:
            lines.append(f"\n<b>{html.escape(action)}</b>")
            lines.extend(f"<code>{action}_{i}</code> — {html.escape(item.split(':', 1)[0])}" for i, item in enumerate(items, 1))
    waifu_image = get_setting(0, "waifu_image", "")
    if waifu_image:
        lines.append("\n<b>waifu</b>\n<code>waifu_1</code> — photo")
    if len(lines) == 1:
        lines.append("No social media saved.")
    lines.append("\nRemove one item with /deletemedia pat_2, or clear a command with /deletemedia pat.")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


async def deletemedia_command(update, context):
    if not update.effective_user or not is_privileged(update.effective_user.id):
        await update.effective_message.reply_text("🔒 This command is restricted to authorized accounts.")
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /deletemedia <command_item|command|all> — e.g. /deletemedia pat_2")
        return
    selector = context.args[0].lower().lstrip("/")
    if selector == "all":
        for key in SOCIAL_MEDIA_KEYS.values():
            set_setting(0, key, "")
        set_setting(0, "waifu_image", "")
        await update.effective_message.reply_text("✅ All social media deleted.")
        return
    if selector == "waifu_1":
        set_setting(0, "waifu_image", "")
        await update.effective_message.reply_text("✅ waifu_1 deleted." if get_setting(0, "waifu_image", "") == "" else "Nothing changed.")
        return
    match = re.fullmatch(r"([a-z0-9_]+)_(\d+)", selector)
    if match:
        action, index_text = match.groups()
        if action not in SOCIAL_MEDIA_KEYS:
            await update.effective_message.reply_text("Unknown social command. Use /medialists.")
            return
        items = social_media_list(action)
        index = int(index_text)
        if index < 1 or index > len(items):
            await update.effective_message.reply_text(f"{selector} does not exist. Use /medialists.")
            return
        items.pop(index - 1)
        set_setting(0, SOCIAL_MEDIA_KEYS[action], json.dumps(items) if items else "")
        await update.effective_message.reply_text(f"✅ {selector} deleted.")
        return
    if selector not in SOCIAL_MEDIA_KEYS:
        await update.effective_message.reply_text("Unknown social command or item. Use /medialists.")
        return
    set_setting(0, SOCIAL_MEDIA_KEYS[selector], "")
    await update.effective_message.reply_text(f"✅ All {selector} media deleted.")


async def set_social_media(update, context, action):
    if update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.effective_message.reply_text("Use this command in a group where you are an admin.")
        return
    if not await require_admin(update, context): return
    msg = update.effective_message
    source = msg.reply_to_message
    if not source:
        await msg.reply_text(f"Reply to a photo, video, or GIF with /set{action}media.")
        return
    if source.photo: value = "photo:" + source.photo[-1].file_id
    elif source.video: value = "video:" + source.video.file_id
    elif source.animation: value = "animation:" + source.animation.file_id
    else:
        await msg.reply_text("Supported media: photo, video, or GIF.")
        return
    if action == "waifu":
        if not value.startswith("photo:"):
            await msg.reply_text("Waifu media must be a photo.")
            return
        set_setting(0, "waifu_image", value[6:])
    else:
        items = social_media_list(action)
        items.append(value)
        set_setting(0, SOCIAL_MEDIA_KEYS[action], json.dumps(items))
    await msg.reply_text(f"✅ {action.title()} media saved globally. Total: {len(social_media_list(action)) if action in SOCIAL_MEDIA_KEYS else 1}.")

async def own_command(update, context):
    msg = update.effective_message
    if not msg.reply_to_message or not (msg.reply_to_message.sticker or msg.reply_to_message.photo):
        await msg.reply_text("Reply to a sticker or photo with /own. This starter version sends the pack-creation link workflow; full pack creation needs a supported sticker file.")
        return
    await msg.reply_text("To create a personal pack, open @Stickers and choose /newpack. The bot cannot create a pack from a Telegram photo without converting and uploading a sticker file.")




# ------------------------------- MAKDA / BROADCAST -------------------------------

async def makda_command(update, context):
    if not await require_owner(update, context):
        return
    msg = update.effective_message
    target = msg.reply_to_message.from_user if msg.reply_to_message else await get_target_user(update, context)
    if not target:
        await msg.reply_text("Reply to a user's message with /makda to grant elevated access.")
        return
    if target.id == OWNER_ID or target.is_bot:
        await msg.reply_text("❌ This user cannot be granted elevated access.")
        return
    with connect() as con:
        con.execute("INSERT OR IGNORE INTO makda_members(user_id,granted_at) VALUES(?,?)", (target.id, datetime.now(timezone.utc).isoformat()))
    await msg.reply_text("✅ Elevated access granted.")


async def rmmakda_command(update, context):
    if not await require_owner(update, context):
        return
    msg = update.effective_message
    target = msg.reply_to_message.from_user if msg.reply_to_message else await get_target_user(update, context)
    if not target:
        await msg.reply_text("Reply to the user's message with /rmmakda to revoke elevated access.")
        return
    with connect() as con:
        cur = con.execute("DELETE FROM makda_members WHERE user_id=?", (target.id,))
    await msg.reply_text("✅ Elevated access removed." if cur.rowcount else "No matching access record.")


async def makdalist_command(update, context):
    if not await require_owner(update, context): return
    with connect() as con:
        count=con.execute("SELECT COUNT(*) FROM makda_members").fetchone()[0]
    await update.effective_message.reply_text(f"👑 Elevated accounts: {count}\nNo account names, usernames, mentions, or Telegram IDs are displayed.")


async def global_banuser_command(update, context):
    if not await require_owner(update, context):
        return
    msg=update.effective_message
    target_id=None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_id=msg.reply_to_message.from_user.id
    elif context.args:
        arg=context.args[0].strip()
        if arg.isdigit():
            target_id=int(arg)
        elif arg.startswith("@"):
            with connect() as con:
                row=con.execute("SELECT user_id FROM members WHERE LOWER(username)=? ORDER BY rowid DESC LIMIT 1", (arg[1:].lower(),)).fetchone()
            if row: target_id=row["user_id"]
    if not target_id:
        await msg.reply_text("Usage: reply to a user with /banuser, or use /banuser USER_ID / @username.")
        return
    if target_id in (OWNER_ID, context.bot.id):
        await msg.reply_text("🛡️ The bot owner and bot account cannot be globally banned.")
        return
    if msg.reply_to_message and msg.reply_to_message.from_user:
        reason=" ".join(context.args).strip()
    elif context.args and (context.args[0].isdigit() or context.args[0].startswith("@")):
        reason=" ".join(context.args[1:]).strip()
    else:
        reason=""
    with connect() as con:
        con.execute("INSERT INTO global_bans(user_id,reason,banned_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET reason=excluded.reason,banned_at=excluded.banned_at", (target_id,reason,datetime.now(timezone.utc).isoformat()))
    await msg.reply_text(f"🚫 User <a href=\"tg://user?id={target_id}\">{target_id}</a> is now globally banned from using this bot.", parse_mode="HTML")


async def global_unbanuser_command(update, context):
    if not await require_owner(update, context):
        return
    msg = update.effective_message
    target_id = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_id = msg.reply_to_message.from_user.id
    elif context.args:
        arg = context.args[0].strip()
        if arg.isdigit():
            target_id = int(arg)
        elif arg.startswith("@"):
            with connect() as con:
                row = con.execute(
                    "SELECT user_id FROM members WHERE LOWER(username)=? ORDER BY rowid DESC LIMIT 1",
                    (arg[1:].lower(),)
                ).fetchone()
            if row:
                target_id = row["user_id"]
    if not target_id:
        await msg.reply_text("Usage: reply to a user with /unbanuser, or use /unbanuser USER_ID / @username.")
        return
    with connect() as con:
        cur = con.execute("DELETE FROM global_bans WHERE user_id=?", (target_id,))
    if cur.rowcount:
        if is_makda(target_id):
            await msg.reply_text(f"✅ User <a href=\"tg://user?id={target_id}\">{target_id}</a> globally unbanned.", parse_mode="HTML")
        else:
            await msg.reply_text(
                f"✅ User <a href=\"tg://user?id={target_id}\">{target_id}</a> is globally unbanned.",
                parse_mode="HTML"
            )
    else:
        await msg.reply_text("ℹ️ This user is not on the global ban list.")


async def global_banlist_command(update, context):
    if not await require_owner(update, context):
        return
    with connect() as con:
        rows=con.execute("SELECT user_id,reason,banned_at FROM global_bans ORDER BY banned_at DESC").fetchall()
    if not rows:
        await update.effective_message.reply_text("✅ Global ban list is empty.")
        return
    lines=[]
    for row in rows:
        reason=f" — {html.escape(row['reason'])}" if row['reason'] else ""
        lines.append(f"• <a href=\"tg://user?id={row['user_id']}\">{row['user_id']}</a>"+reason)
    await update.effective_message.reply_text("🚫 <b>Global Ban List</b>\n"+"\n".join(lines),parse_mode="HTML",disable_web_page_preview=True)


async def broadcast_command(update, context):
    if not await require_owner(update, context):
        return
    msg=update.effective_message
    payload=msg.reply_to_message
    text_arg=" ".join(context.args).strip()
    if not payload and not text_arg:
        await msg.reply_text("Reply to a message/media with /broadcast, or use /broadcast your message.")
        return
    with connect() as con:
        groups=[r[0] for r in con.execute("SELECT chat_id FROM known_chats WHERE chat_type IN ('group','supergroup')").fetchall()]
        users=[r[0] for r in con.execute("SELECT user_id FROM dm_users").fetchall()]
    destinations=[("group",x) for x in groups]+[("dm",x) for x in users]
    sent=failed=0
    status=await msg.reply_text(f"📢 Broadcasting to {len(groups)} groups and {len(users)} opted-in DMs...")
    for kind, dest in destinations:
        try:
            if payload:
                await context.bot.copy_message(chat_id=dest, from_chat_id=payload.chat_id, message_id=payload.message_id)
            else:
                await context.bot.send_message(chat_id=dest, text=text_arg, disable_web_page_preview=True)
            sent+=1
        except TelegramError as exc:
            failed+=1
            LOG.info("Broadcast delivery failed (%s, %s): %s", kind, dest, exc)
        await asyncio.sleep(0.04)
    await status.edit_text(f"📢 <b>Broadcast completed</b>\n\n✅ Delivered: {sent}\n❌ Failed: {failed}\n👥 Groups: {len(groups)}\n💬 DM recipients: {len(users)}", parse_mode="HTML")

# ------------------------------- AUTO VIDEO DOWNLOADER -------------------------------

VIDEO_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
VIDEO_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
    "instagram.com", "www.instagram.com",
    "pinterest.com", "www.pinterest.com", "pin.it",
    "x.com", "www.x.com", "twitter.com", "www.twitter.com",
}
MAX_DOWNLOAD_BYTES = 45 * 1024 * 1024  # leave room for Telegram upload overhead

def supported_video_link(text):
    for raw in VIDEO_URL_RE.findall(text or ""):
        url = raw.rstrip(".,!?;:)]}>")
        try:
            host = (urlparse(url).hostname or "").lower()
        except ValueError:
            continue
        if host in VIDEO_HOSTS:
            return url
    return None

def _download_with_ytdlp(url, folder):
    """Download a stream that contains audio; merge separate streams only when needed."""
    import yt_dlp

    base = {
        "outtmpl": str(Path(folder) / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "restrictfilenames": True,
        "overwrites": True,
    }
    # Prefer a progressive file (audio + video in one file). If the site only
    # offers split streams, yt-dlp merges them with FFmpeg into one MP4.
    options = dict(base, **{
        "format": (
            "best[acodec!=none][vcodec!=none][height<=720]/"
            "best[acodec!=none][vcodec!=none]/"
            "bestvideo[height<=720]+bestaudio/bestvideo+bestaudio"
        ),
        "merge_output_format": "mp4",
    })
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)
    except Exception as exc:
        # If FFmpeg is unavailable, retry with an audio+video progressive
        # format only. Never silently send a video-only stream.
        if "ffmpeg" not in str(exc).lower():
            raise
        for old in Path(folder).glob("*"):
            if old.is_file():
                try:
                    old.unlink()
                except OSError:
                    pass
        progressive = dict(base, **{
            "format": "best[acodec!=none][vcodec!=none][height<=720]/best[acodec!=none][vcodec!=none]"
        })
        with yt_dlp.YoutubeDL(progressive) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)

    root = Path(folder)
    # After a merge prepare_filename can still point at the pre-merge extension.
    candidates = [x for x in root.rglob("*") if x.is_file() and not x.name.endswith(".part")]
    if not candidates:
        raise RuntimeError("The platform did not provide a downloadable media file.")
    mp4s = [x for x in candidates if x.suffix.lower() == ".mp4"]
    path = max(mp4s or candidates, key=lambda x: x.stat().st_size)
    if path.stat().st_size > MAX_DOWNLOAD_BYTES:
        raise RuntimeError("This video is too large to send through the bot (45 MB limit).")
    # Reject obvious video-only downloads where yt-dlp exposes codec metadata.
    requested = info.get("requested_downloads") or []
    if requested and len(requested) == 1:
        acodec = requested[0].get("acodec")
        if acodec == "none":
            raise RuntimeError("The downloaded video has no audio track; refusing to send a silent video.")
    return [str(path)], str(info.get("title") or "Video")


def _download_instagram_gallery(url, folder):
    """Fallback downloader for Instagram photo posts and carousels."""
    import subprocess
    import sys
    command = [sys.executable, "-m", "gallery_dl", "--directory", folder, "--no-mtime", url]
    result = subprocess.run(command, capture_output=True, text=True, timeout=240)
    files = [x for x in Path(folder).rglob('*') if x.is_file() and x.suffix.lower() in {
        '.jpg', '.jpeg', '.png', '.webp', '.mp4', '.m4v', '.mov'
    } and not x.name.endswith('.part')]
    if result.returncode != 0 and not files:
        detail = (result.stderr or result.stdout or "Instagram image downloader could not access this post.").strip()
        raise RuntimeError(detail[-500:])
    if not files:
        raise RuntimeError("No downloadable photo or video was found in this Instagram post.")
    for path in files:
        if path.stat().st_size > MAX_DOWNLOAD_BYTES:
            raise RuntimeError("One of the Instagram media files is too large to send (45 MB limit).")
    return [str(x) for x in sorted(files)], "Instagram post"


def _download_media(url, folder):
    host = (urlparse(url).hostname or "").lower()
    path = (urlparse(url).path or "").lower()
    is_instagram = "instagram.com" in host

    # Instagram /p/ links commonly contain photos or carousels. gallery-dl
    # handles those directly; if the post is a video, fall back to yt-dlp.
    if is_instagram and ("/p/" in path or "/stories/" in path):
        try:
            return _download_instagram_gallery(url, folder)
        except Exception:
            for old in Path(folder).rglob("*"):
                if old.is_file():
                    try:
                        old.unlink()
                    except OSError:
                        pass

    try:
        return _download_with_ytdlp(url, folder)
    except Exception:
        if is_instagram:
            return _download_instagram_gallery(url, folder)
        raise


def _is_photo(path):
    return Path(path).suffix.lower() in {'.jpg', '.jpeg', '.png', '.webp'}


async def auto_download_video(update, context, url):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return False
    active = context.application.bot_data.setdefault("video_downloads_active", set())
    key = (chat.id, msg.message_id)
    if key in active:
        return True
    active.add(key)
    status = None
    folder = tempfile.mkdtemp(prefix="tg_media_")
    try:
        status = await msg.reply_text("⏬ Link detected! Downloading media... please wait.")
        paths, title = await asyncio.to_thread(_download_media, url, folder)
        mention = user_tag(user)
        caption = (
            f"🎬 <b>{html.escape(title[:180])}</b>\n\n"
            f"👤 <b>Share By:</b> {mention}\n"
            f'🔗 <b>Source:</b> <a href="{html.escape(url, quote=True)}">Open original link</a>'
        )
        keyboard = None

        # Telegram albums accept up to 10 items. Put the caption on the first item;
        # add the share button as a follow-up message because send_media_group has no reply_markup.
        if len(paths) == 1:
            path = paths[0]
            with open(path, 'rb') as media_file:
                if _is_photo(path):
                    await context.bot.send_photo(
                        chat_id=chat.id, photo=media_file, caption=caption, parse_mode="HTML",
                        reply_to_message_id=msg.message_id, reply_markup=keyboard,
                        read_timeout=180, write_timeout=180, connect_timeout=30,
                    )
                elif Path(path).suffix.lower() in {'.mp4', '.m4v', '.mov'}:
                    await context.bot.send_video(
                        chat_id=chat.id, video=media_file, caption=caption, parse_mode="HTML",
                        supports_streaming=True, reply_to_message_id=msg.message_id, reply_markup=keyboard,
                        read_timeout=180, write_timeout=180, connect_timeout=30,
                    )
                else:
                    await context.bot.send_document(
                        chat_id=chat.id, document=media_file, caption=caption, parse_mode="HTML",
                        reply_to_message_id=msg.message_id, reply_markup=keyboard,
                        read_timeout=180, write_timeout=180, connect_timeout=30,
                    )
        else:
            for offset in range(0, len(paths), 10):
                batch = paths[offset:offset + 10]
                media = []
                opened = []
                try:
                    for index, path in enumerate(batch):
                        handle = open(path, 'rb')
                        opened.append(handle)
                        item_caption = caption if offset == 0 and index == 0 else None
                        if _is_photo(path):
                            media.append(InputMediaPhoto(media=handle, caption=item_caption, parse_mode="HTML" if item_caption else None))
                        elif Path(path).suffix.lower() in {'.mp4', '.m4v', '.mov'}:
                            media.append(InputMediaVideo(media=handle, caption=item_caption, parse_mode="HTML" if item_caption else None, supports_streaming=True))
                    if media:
                        await context.bot.send_media_group(
                            chat_id=chat.id, media=media,
                            reply_to_message_id=msg.message_id if offset == 0 else None,
                            read_timeout=180, write_timeout=180, connect_timeout=30,
                        )
                finally:
                    for handle in opened:
                        handle.close()
        if status:
            try: await status.delete()
            except TelegramError: pass
    except Exception as exc:
        LOG.warning("Automatic media download failed for %s: %s", url, exc)
        message = str(exc)
        if "No module named 'yt_dlp'" in message or "No module named 'yt-dlp'" in message:
            message = "Downloader dependency missing. Install yt-dlp and gallery-dl from requirements.txt and redeploy."
        elif "No module named 'gallery_dl'" in message or "gallery-dl'" in message:
            message = "Instagram photo support needs gallery-dl. Install the updated requirements.txt and redeploy."
        elif len(message) > 220:
            message = "This link could not be downloaded. It may be private, restricted, or unsupported right now."
        if status:
            try: await status.edit_text("❌ Download failed: " + message[:300])
            except TelegramError: pass
        else:
            await msg.reply_text("❌ Download failed: " + message[:300])
    finally:
        active.discard(key)
        shutil.rmtree(folder, ignore_errors=True)
    return True

# ------------------------------- MESSAGE HANDLER -------------------------------

async def process_message(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not user or not chat or user.is_bot: return
    if is_globally_banned(user.id): return
    await track_user(update, context)
    text = msg.text or msg.caption or ""
    if not text: return
    # Auto-download supported public video links in groups; no command required.
    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        video_url = supported_video_link(text)
        if video_url:
            await auto_download_video(update, context, video_url)
            return
    if text.startswith((".", "!")):
        return
    # Do not apply text filters to commands.
    if text.startswith("/"): return

    # AI only answers explicit bot mentions or replies to the bot. It is fully
    # disabled while Atlas World or Guess the Imposter is running.
    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        bd = context.application.bot_data
        active_game = (
            chat.id in bd.get("atlas_games", {})
            or chat.id in bd.get("imposter_games", {})
        )
        if not active_game:
            try:
                bot_user = context.bot_data.get("bot_user")
                if bot_user is None:
                    bot_user = await context.bot.get_me()
                    context.bot_data["bot_user"] = bot_user
                if message_mentions_bot(msg, bot_user.id, bot_user.username or ""):
                    await ai_reply(update, context, text)
                    return
            except Exception as exc:
                LOG.warning("Could not check AI mention: %s", exc)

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
        if is_privileged(user.id):
            mode = get_setting(chat.id, "floodmode", "mute 1h")
            await send_moderation_action(context, chat.id, user.id, mode, "Antiflood")
        else:
            await msg.reply_text("🌊 Flood detected. Messages were counted; owner-only moderation is not enabled automatically.")
        return

    with connect() as con:
        filter_rows = con.execute("""SELECT trigger,reply,reply_type,media_file_id
            FROM filters_data WHERE chat_id=?""", (chat.id,)).fetchall()
    lower = text.casefold()
    for row in filter_rows:
        if row["trigger"].casefold() in lower:
            kind = row["reply_type"] or "text"
            file_id = row["media_file_id"] or ""
            caption = row["reply"] or None
            if kind == "animation" and file_id:
                await msg.reply_animation(file_id, caption=caption)
            elif kind == "photo" and file_id:
                await msg.reply_photo(file_id, caption=caption)
            elif kind == "video" and file_id:
                await msg.reply_video(file_id, caption=caption)
            else:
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


# ------------------------------- GREETINGS / LOCKS / EVENTS -------------------------------

LOCK_TYPES = [
    "all", "album", "anonchannel", "audio", "bot", "botlink", "button", "cashtag",
    "checklist", "cjk", "collage", "command", "comment", "contact", "cyrillic",
    "document", "email", "emoji", "emojicustom", "emojigame", "emojionly",
    "externalreply", "forward", "forwardbot", "forwardchannel", "forwardstory",
    "forwarduser", "game", "gif", "guestbot", "inline", "invitelink", "location",
    "outsidereaction", "phone", "photo", "poll", "reaction", "richmessage", "rtl",
    "slideshow", "spoiler", "sticker", "stickeranimated", "stickerpremium", "text",
    "url", "video", "videonote", "voice", "widget", "zalgo"
]
LOCK_PAGE_SIZE = 12


def lock_is_on(chat_id, lock_name):
    default = "on" if lock_name == "anonchannel" else "off"
    return get_setting(chat_id, "lock_" + lock_name, default) == "on"


async def locktypes(update, context):
    await show_locktypes(update.effective_message, update.effective_chat.id, 0)


async def show_locktypes(message, chat_id, page):
    pages = (len(LOCK_TYPES) + LOCK_PAGE_SIZE - 1) // LOCK_PAGE_SIZE
    page = max(0, min(page, pages - 1))
    chunk = LOCK_TYPES[page * LOCK_PAGE_SIZE:(page + 1) * LOCK_PAGE_SIZE]
    rows = []
    for i in range(0, len(chunk), 2):
        row = []
        for name in chunk[i:i+2]:
            mark = "🔒" if lock_is_on(chat_id, name) else "🔓"
            row.append(InlineKeyboardButton(f"{mark} {name}", callback_data=f"locktoggle:{name}:{page}"))
        rows.append(row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"lockpage:{page-1}"))
    nav.append(InlineKeyboardButton(f"{page+1}/{pages}", callback_data="lockpage:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"lockpage:{page+1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data=f"lockpage:{page}")])
    await message.reply_text("🔐 Available lock types\nTap a type to toggle its lock status.",
                             reply_markup=InlineKeyboardMarkup(rows))


async def lock_callback(update, context):
    q = update.callback_query
    if not await is_group_admin(update, context, q.from_user.id):
        await q.answer("Only group admins can change locks.", show_alert=True); return
    if q.data.startswith("lockpage:"):
        part = q.data.split(":", 1)[1]
        await q.answer()
        if part != "noop":
            await show_locktypes_edit(q, q.message.chat_id, int(part))
        return
    _, name, page = q.data.split(":")
    if name not in LOCK_TYPES:
        await q.answer("Unknown lock type.", show_alert=True); return
    new = "off" if lock_is_on(q.message.chat_id, name) else "on"
    set_setting(q.message.chat_id, "lock_" + name, new)
    await q.answer(f"{name}: {'locked' if new == 'on' else 'unlocked'}")
    await show_locktypes_edit(q, q.message.chat_id, int(page))


async def show_locktypes_edit(query, chat_id, page):
    pages = (len(LOCK_TYPES) + LOCK_PAGE_SIZE - 1) // LOCK_PAGE_SIZE
    page = max(0, min(page, pages - 1))
    chunk = LOCK_TYPES[page * LOCK_PAGE_SIZE:(page + 1) * LOCK_PAGE_SIZE]
    rows=[]
    for i in range(0,len(chunk),2):
        row=[]
        for name in chunk[i:i+2]:
            row.append(InlineKeyboardButton(("🔒 " if lock_is_on(chat_id,name) else "🔓 ")+name,
                                            callback_data=f"locktoggle:{name}:{page}"))
        rows.append(row)
    nav=[]
    if page>0: nav.append(InlineKeyboardButton("⬅️ Previous",callback_data=f"lockpage:{page-1}"))
    nav.append(InlineKeyboardButton(f"{page+1}/{pages}",callback_data="lockpage:noop"))
    if page+1<pages: nav.append(InlineKeyboardButton("Next ➡️",callback_data=f"lockpage:{page+1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("🔄 Refresh",callback_data=f"lockpage:{page}")])
    await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(rows))


async def lock_command(update, context):
    if not await require_admin(update, context): return
    name = context.args[0].lower() if context.args else ""
    if name not in LOCK_TYPES:
        await update.effective_message.reply_text("Usage: /lock <type> — see /locktypes")
        return
    names = LOCK_TYPES if name == "all" else [name]
    for item in names: set_setting(update.effective_chat.id, "lock_"+item, "on")
    await update.effective_message.reply_text(f"🔒 Locked: {name}")


async def unlock_command(update, context):
    if not await require_admin(update, context): return
    name = context.args[0].lower() if context.args else ""
    if name not in LOCK_TYPES:
        await update.effective_message.reply_text("Usage: /unlock <type> — see /locktypes")
        return
    names = LOCK_TYPES if name == "all" else [name]
    for item in names: set_setting(update.effective_chat.id, "lock_"+item, "off")
    await update.effective_message.reply_text(f"🔓 Unlocked: {name}")


async def locks_command(update, context):
    chat_id=update.effective_chat.id
    active=[x for x in LOCK_TYPES if lock_is_on(chat_id,x)]
    await update.effective_message.reply_text("🔐 Locked types:\n" + (", ".join(active) if active else "None"))


def detect_message_locks(msg, chat=None):
    found=[]
    text_value=(msg.text or msg.caption or "")
    if getattr(msg, "sender_chat", None) and chat and chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        found.append("anonchannel")
    if getattr(msg, "media_group_id", None): found += ["album", "collage", "slideshow"]
    if getattr(msg, "reply_markup", None): found += ["button", "inline"]
    if getattr(msg, "is_topic_message", False): found.append("comment")
    if getattr(msg, "external_reply", None): found.append("externalreply")
    if getattr(msg, "web_app_data", None): found.append("widget")
    if text_value:
        found.append("text")
        if re.search(r"https?://|t\.me/|www\.",text_value,re.I): found += ["url","inline"]
        if re.search(r"@[A-Za-z0-9_]{4,}",text_value): found.append("botlink")
        if re.search(r"\$[A-Za-z]{2,}",text_value): found.append("cashtag")
        if re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",text_value): found.append("email")
        if re.search(r"\+?\d[\d ()-]{7,}\d",text_value): found.append("phone")
        if re.fullmatch(r"[\W_]*[\U0001F000-\U0001FAFF\u2600-\u27BF\s]+",text_value): found += ["emoji","emojionly"]
        if re.search(r"[\u4e00-\u9fff]",text_value): found.append("cjk")
        if re.search(r"[\u0400-\u04ff]",text_value): found.append("cyrillic")
        if re.search(r"[\u0590-\u08ff]",text_value): found.append("rtl")
        if re.search(r"(.)\1{5,}",text_value): found.append("zalgo")
        if re.search(r"t\.me/(?:\+|joinchat/)",text_value,re.I): found.append("invitelink")
        if getattr(msg, "entities", None) or getattr(msg, "caption_entities", None): found.append("richmessage")
        for entity in list(getattr(msg, "entities", None) or []) + list(getattr(msg, "caption_entities", None) or []):
            if getattr(entity,"type","") == "spoiler": found.append("spoiler")
            if getattr(entity,"type","") == "custom_emoji": found.append("emojicustom")
    if msg.sticker:
        found.append("sticker")
        if getattr(msg.sticker,"is_animated",False): found.append("stickeranimated")
        if getattr(msg.sticker,"is_video",False): found.append("stickerpremium")
    if msg.photo: found.append("photo")
    if msg.video: found.append("video")
    if msg.video_note: found.append("videonote")
    if msg.voice: found.append("voice")
    if msg.audio: found.append("audio")
    if msg.document: found.append("document")
    if msg.animation: found += ["gif","video"]
    if msg.contact: found.append("contact")
    if msg.location or msg.venue: found.append("location")
    if msg.poll: found.append("poll")
    if msg.game: found += ["game", "emojigame"]
    if getattr(msg, "checklist", None): found.append("checklist")
    if msg.forward_origin:
        found.append("forward")
        if getattr(msg.forward_origin,"type","") == "channel": found.append("forwardchannel")
        if getattr(msg.forward_origin,"type","") == "user": found.append("forwarduser")
        if getattr(msg.forward_origin,"type","") == "hidden_user": found.append("forwarduser")
    if msg.reply_to_message and msg.reply_to_message.from_user and msg.reply_to_message.from_user.is_bot:
        found.append("forwardbot")
    if msg.caption and msg.caption_entities:
        found.append("album")
    return set(found)


async def enforce_locks(update, context):
    msg=update.effective_message; chat=update.effective_chat; user=update.effective_user
    if not msg or not chat or chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP,ChatType.CHANNEL): return False
    if user and await is_group_admin(update,context,user.id): return False
    found=detect_message_locks(msg,chat)
    if user and user.is_bot: found.update(["bot", "guestbot"])
    if msg.text and msg.text.startswith("/"): found.add("command")
    locked=[x for x in found if lock_is_on(chat.id,x)]
    if lock_is_on(chat.id,"all"): locked.append("all")
    if not locked: return False
    try:
        bot_member=await context.bot.get_chat_member(chat.id,context.bot.id)
        if bot_member.status=="administrator" and getattr(bot_member,"can_delete_messages",False):
            await msg.delete()
    except TelegramError: pass
    return True


async def greetings_toggle(update, context, key, label):
    if not await require_admin(update,context): return
    value=parse_yes_no(context.args[0]) if context.args else None
    if value is None:
        await update.effective_message.reply_text(f"Usage: /{key} <yes/no/on/off>"); return
    set_setting(update.effective_chat.id,key,value)
    await update.effective_message.reply_text(f"✅ {label} {'enabled' if value=='on' else 'disabled'}.")

async def welcome_cmd(update,context): await greetings_toggle(update,context,"welcome","Welcome messages")
async def goodbye_cmd(update,context): await greetings_toggle(update,context,"goodbye","Goodbye messages")
async def cleanwelcome_cmd(update,context): await greetings_toggle(update,context,"cleanwelcome","Clean welcome")

async def set_greeting(update,context,key):
    if not await require_admin(update,context): return
    raw=(update.effective_message.text or "").split(None,1)
    if len(raw)<2:
        await update.effective_message.reply_text("Please provide the greeting text after the command."); return
    set_setting(update.effective_chat.id,key,raw[1])
    await update.effective_message.reply_text("✅ Greeting text saved.")

async def setwelcome_cmd(update,context): await set_greeting(update,context,"welcome_text")
async def setgoodbye_cmd(update,context): await set_greeting(update,context,"goodbye_text")
async def resetwelcome_cmd(update,context):
    if not await require_admin(update,context): return
    set_setting(update.effective_chat.id,"welcome_text","")
    await update.effective_message.reply_text("✅ Welcome message reset.")
async def resetgoodbye_cmd(update,context):
    if not await require_admin(update,context): return
    set_setting(update.effective_chat.id,"goodbye_text","")
    await update.effective_message.reply_text("✅ Goodbye message reset.")


def render_greeting(template,user,chat,count,bot=None):
    visible_name = user.full_name or "member"
    visible_username = "@"+user.username if user.username else ""
    safe_name = re.sub(r'([_*`\[\]])', r'\\\1', visible_name)
    mention = f'[{safe_name}](tg://user?id={user.id})'
    values={"mention":mention,"first_name":user.first_name or "",
            "last_name":user.last_name or "","username":visible_username,
            "user_id":str(user.id),"chat_title":chat.title or "Group","chat_id":str(chat.id),
            "count":str(count),"members":str(count),"bot_name":getattr(bot,"first_name","Bot") if bot else "Bot",
            "bot_username":("@"+bot.username) if bot and getattr(bot,"username",None) else "",
            "bot_mention":(f"[{getattr(bot,'first_name','Bot')}](tg://user?id={bot.id})" if bot else "")}
    result=template or "👋 Welcome {mention} to {chat_title}!"
    for k,v in values.items(): result=result.replace("{"+k+"}",v)
    # Markdown links become inline buttons; remove link markup from visible text.
    buttons=[]
    for label,url in re.findall(r"\[([^\]]+)\]\((https?://[^)]+)\)",result):
        buttons.append(InlineKeyboardButton(label,url=url))
    result=re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)",r"\1",result)
    keyboard=InlineKeyboardMarkup([buttons]) if buttons else None
    return result,keyboard

async def greeting_member_update(update,context):
    msg=update.effective_message; chat=update.effective_chat
    if not msg or not chat: return
    # Remove the previous welcome when the next member arrives.
    if get_setting(chat.id,"cleanwelcome","off")=="on":
        old=get_setting(chat.id,"last_welcome_message","")
        if old:
            try: await context.bot.delete_message(chat.id,int(old))
            except TelegramError: pass
            set_setting(chat.id,"last_welcome_message","")
    for user in (msg.new_chat_members or []):
        if user.is_bot: continue
        with connect() as con:
            count=con.execute("SELECT COUNT(*) AS n FROM members WHERE chat_id=?",(chat.id,)).fetchone()["n"]+1
        if get_setting(chat.id,"welcome","off")=="on":
            body,kb=render_greeting(get_setting(chat.id,"welcome_text",""),user,chat,count,context.bot)
            sent=await msg.reply_text(body,parse_mode="Markdown",reply_markup=kb,disable_web_page_preview=True)
            if get_setting(chat.id,"cleanwelcome","off")=="on":
                set_setting(chat.id,"last_welcome_message",str(sent.message_id))
                context.application.create_task(delete_welcome_later(context,chat.id,sent.message_id))
    if msg.left_chat_member and get_setting(chat.id,"goodbye","off")=="on":
        user=msg.left_chat_member
        body,kb=render_greeting(get_setting(chat.id,"goodbye_text","" ) or "😢 Goodbye {mention}!",user,chat,0,context.bot)
        await msg.reply_text(body,parse_mode="Markdown",reply_markup=kb)

async def delete_welcome_later(context,chat_id,message_id):
    await asyncio.sleep(300)
    try: await context.bot.delete_message(chat_id,message_id)
    except TelegramError: pass
    if get_setting(chat_id,"last_welcome_message","")==str(message_id):
        set_setting(chat_id,"last_welcome_message","")

async def cstickrmv_cmd(update,context):
    """Owner-only channel setting. In private, pass a channel ID: /cstickrmv on -100..."""
    if not update.effective_user or not is_privileged(update.effective_user.id):
        await update.effective_message.reply_text("🔒 This command is restricted to authorized accounts.")
        return
    if not context.args or parse_yes_no(context.args[0]) is None:
        await update.effective_message.reply_text("Usage: /cstickrmv on/off [channel_id]")
        return
    value=parse_yes_no(context.args[0])
    chat=update.effective_chat
    target_id=None
    if chat.type == ChatType.PRIVATE and len(context.args)>1:
        try: target_id=int(context.args[1])
        except ValueError: target_id=None
    if target_id is None:
        await update.effective_message.reply_text("Use this owner-only command in bot DM: /cstickrmv on -100CHANNEL_ID (or off).")
        return
    try:
        target=await context.bot.get_chat(target_id)
        if target.type != ChatType.CHANNEL:
            await update.effective_message.reply_text("That ID is not a channel.")
            return
        admins=await context.bot.get_chat_administrators(target_id)
        if not any(is_privileged(a.user.id) for a in admins):
            await update.effective_message.reply_text("The bot owner must be a channel administrator to configure channel sticker removal.")
            return
        bot_member=await context.bot.get_chat_member(target_id,context.bot.id)
        if bot_member.status not in ("administrator","creator") or not getattr(bot_member,"can_delete_messages",False):
            await update.effective_message.reply_text("❌ Bot must be a channel admin with CanDeleteMessages permission.")
            return
    except TelegramError:
        await update.effective_message.reply_text("❌ I cannot access that channel. Check its ID and bot admin rights.")
        return
    set_setting(target_id,"cstickrmv",value)
    await update.effective_message.reply_text(f"✅ Channel sticker removal {'enabled' if value=='on' else 'disabled'} for {html.escape(target.title or str(target_id))}.")


async def gstickrmv_cmd(update,context):
    if not await require_owner(update,context): return
    chat=update.effective_chat
    if chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP):
        await update.effective_message.reply_text("Use /Gstickrmv on/off in a group.")
        return
    value=parse_yes_no(context.args[0]) if context.args else None
    if value is None:
        await update.effective_message.reply_text("Usage: /Gstickrmv on/off"); return
    set_setting(chat.id,"gstickrmv",value)
    await update.effective_message.reply_text("✅ Group sticker removal "+("enabled" if value=="on" else "disabled"))


async def sticker_remover(update,context):
    msg=update.effective_message; chat=update.effective_chat
    if not msg or not chat or not (msg.sticker or msg.animation): return
    if chat.type == ChatType.CHANNEL:
        enabled=get_setting(chat.id,"cstickrmv","off")=="on"
    elif chat.type in (ChatType.GROUP,ChatType.SUPERGROUP):
        enabled=get_setting(chat.id,"gstickrmv","off")=="on"
    else:
        return
    if not enabled: return
    try:
        await msg.delete()
    except TelegramError as exc:
        LOG.warning("Could not remove sticker/GIF in chat %s: %s",chat.id,exc)


async def check_command_spam(update,context):
    user=update.effective_user; chat=update.effective_chat
    if not user or not chat or is_privileged(user.id): return True
    raw = ((update.effective_message.text or "").split() or [""])[0].split("@")[0].lower()
    if raw == "/g":
        with connect() as con:
            active = con.execute("SELECT 1 FROM guess_events WHERE chat_id=? AND expires_at>?",
                                 (chat.id, time.time())).fetchone()
        if active:
            return True
    now=time.monotonic(); key=(chat.id,user.id)
    data=context.application.bot_data.setdefault("command_spam",{})
    blocked=data.get(("blocked",)+key,0)
    if now<blocked:
        return False
    times=[t for t in data.get(key,[]) if now-t<60]
    times.append(now); data[key]=times
    if len(times)>=10:
        data[key]=[]; data[("blocked",)+key]=now+120
        try: await update.effective_message.reply_text("🚫 Command spam detected. Your commands are disabled for 2 minutes.")
        except TelegramError: pass
        return False
    return True


async def setgeventmedia(update, context):
    if not await require_owner(update,context): return
    msg=update.effective_message; source=msg.reply_to_message
    if not source:
        await msg.reply_text("Reply to a photo, video, or GIF with /setgeventmedia."); return
    if source.photo: value="photo:"+source.photo[-1].file_id
    elif source.video: value="video:"+source.video.file_id
    elif source.animation: value="animation:"+source.animation.file_id
    else:
        await msg.reply_text("Supported media: photo, video, or GIF."); return
    set_setting(0,"guess_event_media",value)
    await msg.reply_text("✅ Guess event media saved globally.")

async def guess_event_drop(context,chat_id):
    with connect() as con:
        row=con.execute("SELECT expires_at FROM guess_events WHERE chat_id=?",(chat_id,)).fetchone()
        if row and row["expires_at"]>time.time(): return
        con.execute("DELETE FROM guess_events WHERE chat_id=?",(chat_id,))
        con.execute("DELETE FROM guess_attempts WHERE chat_id=?",(chat_id,))
        secret=random.randint(100,500); prize=random.randint(1000,2000)
        con.execute("INSERT INTO guess_events(chat_id,secret,lower_bound,upper_bound,prize,expires_at,created_at) VALUES(?,?,?,?,?,?,?)",
                    (chat_id,secret,100,500,prize,time.time()+3600,datetime.now(timezone.utc).isoformat()))
    caption=("📦 *New event dropped: Guess the secret 3-digit number to win coins.*\n\n"
        f"💰 Prize: {prize:,} coins\n🎯 Range: 100 ──── 500\n"
        "🕹️ Guess using: /g <number>\n⏳ Time limit: 60 minutes\n\nFirst person to guess the right number wins!")
    media=get_setting(0,"guess_event_media","")
    if media.startswith("photo:"): await context.bot.send_photo(chat_id,media[6:],caption=caption,parse_mode="Markdown")
    elif media.startswith("video:"): await context.bot.send_video(chat_id,media[6:],caption=caption,parse_mode="Markdown")
    elif media.startswith("animation:"): await context.bot.send_animation(chat_id,media[10:],caption=caption,parse_mode="Markdown")
    else: await context.bot.send_message(chat_id,caption,parse_mode="Markdown")

# ------------------------------- VC MUSIC PLAYER -------------------------------
MUSIC_CLIENT = None
MUSIC_CALLS = None
MUSIC_ASSISTANT_USERNAME = "SereneAssistant"
MUSIC_QUEUES = {}       # chat_id -> list of song dictionaries
MUSIC_CURRENT = {}      # chat_id -> song dictionary
MUSIC_MESSAGES = {}     # chat_id -> message_id
MUSIC_LOCKS = {}
MUSIC_VOLUMES = {}
MUSIC_IS_VIDEO = {}
MUSIC_HISTORY = {}
MUSIC_SUPPRESS_END = set()
MUSIC_PAUSED = {}
MUSIC_END_TASKS = {}  # chat_id -> duration watchdog task

# KDMusic source: the logged-in assistant account searches and receives MP3s.
MUSIC_SOURCE_BOT = os.getenv("MUSIC_SOURCE_BOT", "KDMusic_Bot").lstrip("@").lower()
MUSIC_SOURCE_TIMEOUT = float(os.getenv("MUSIC_SOURCE_TIMEOUT", "18"))
_MUSIC_SOURCE_LOCK = asyncio.Lock()
_MUSIC_SOURCE_PENDING = None
_MUSIC_SOURCE_READY = None
_MUSIC_SOURCE_MEDIA = None


def _music_normalize_match(value):
    value = str(value or "").casefold()
    value = re.sub(r"https?://\S+", " ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def _music_button_score(query, label):
    """Score a KDMusic result label against the requested song title."""
    from difflib import SequenceMatcher
    q = _music_normalize_match(query)
    candidate = _music_normalize_match(label)
    if not q or not candidate:
        return 0.0
    q_tokens, c_tokens = set(q.split()), set(candidate.split())
    overlap = len(q_tokens & c_tokens) / max(1, len(q_tokens))
    prefix = 1.0 if candidate.startswith(q) else 0.0
    exact_phrase = 1.0 if q in candidate else 0.0
    similarity = SequenceMatcher(None, q, candidate).ratio()
    return 0.50 * overlap + 0.25 * prefix + 0.15 * exact_phrase + 0.10 * similarity


async def _music_source_message_handler(client, message):
    """Collect only messages from the configured music source bot in assistant DM."""
    global _MUSIC_SOURCE_PENDING, _MUSIC_SOURCE_READY, _MUSIC_SOURCE_MEDIA
    sender = getattr(message, "from_user", None)
    if not sender or (sender.username or "").lower() != MUSIC_SOURCE_BOT:
        return
    pending = _MUSIC_SOURCE_PENDING
    if not pending:
        return
    # Search result message: save it for the waiting request.
    if getattr(message, "reply_markup", None) and message.reply_markup.inline_keyboard:
        pending["result"] = message
        pending["result_event"].set()
        return
    # KDMusic sends the selected MP3/audio as a private message.
    if getattr(message, "audio", None) or getattr(message, "document", None):
        media = message.audio or message.document
        mime = (getattr(media, "mime_type", "") or "").lower()
        name = (getattr(media, "file_name", "") or "").lower()
        if message.audio or mime.startswith("audio/") or name.endswith((".mp3", ".m4a", ".aac", ".ogg", ".flac", ".wav")):
            pending["media"] = message
            pending["media_event"].set()


async def _music_from_kdmusic(query):
    """Search KDMusic, choose the closest inline result, and download its audio."""
    global _MUSIC_SOURCE_PENDING
    if not MUSIC_CLIENT:
        raise RuntimeError("Music assistant is not connected")
    async with _MUSIC_SOURCE_LOCK:
        loop = asyncio.get_running_loop()
        pending = {
            "result": None, "media": None,
            "result_event": asyncio.Event(), "media_event": asyncio.Event(),
        }
        _MUSIC_SOURCE_PENDING = pending
        try:
            # User explicitly confirmed: sending the plain song name is enough.
            await MUSIC_CLIENT.send_message(MUSIC_SOURCE_BOT, query)
            await asyncio.wait_for(pending["result_event"].wait(), timeout=MUSIC_SOURCE_TIMEOUT)
            result_message = pending["result"]
            keyboard = result_message.reply_markup.inline_keyboard
            choices = []
            for row_index, row in enumerate(keyboard):
                for col_index, button in enumerate(row):
                    label = getattr(button, "text", "") or ""
                    callback_data = getattr(button, "callback_data", None)
                    if callback_data is not None:
                        choices.append((_music_button_score(query, label), row_index, col_index, label, callback_data))
            if not choices:
                raise RuntimeError("KDMusic returned no selectable song buttons")
            choices.sort(key=lambda item: item[0], reverse=True)
            score, row_index, col_index, label, callback_data = choices[0]
            if score < 0.30:
                raise RuntimeError("KDMusic results did not contain a close title match")
            # Click the actual inline button as the assistant user. Message.click()
            # uses the button coordinates from the received message and waits for
            # Telegram's callback answer, which is more reliable than replaying
            # callback_data manually.
            await result_message.click(row_index, col_index)
            await asyncio.wait_for(pending["media_event"].wait(), timeout=MUSIC_SOURCE_TIMEOUT)
            media_message = pending["media"]
            media = media_message.audio or media_message.document
            suffix = Path(getattr(media, "file_name", "") or "music.mp3").suffix or ".mp3"
            local_path = f"/tmp/music_kdmusic_{abs(hash((query, time.time())))}{suffix}"
            downloaded = await media_message.download(file_name=local_path)
            if not downloaded or not os.path.isfile(downloaded):
                raise RuntimeError("KDMusic audio download failed")
            duration = int(getattr(media, "duration", 0) or 0)
            title = (getattr(media, "file_name", "") or label).rsplit(".", 1)[0]
            return {
                "id": f"kdmusic:{media_message.id}", "title": title or query,
                "artist": "KDMusic", "duration": duration,
                "webpage_url": downloaded, "stream_url": downloaded,
                "thumbnail": "", "video": False, "source": "kdmusic",
            }
        finally:
            _MUSIC_SOURCE_PENDING = None



def _music_lock(chat_id):
    if chat_id not in MUSIC_LOCKS:
        MUSIC_LOCKS[chat_id] = asyncio.Lock()
    return MUSIC_LOCKS[chat_id]


async def music_is_admin(update, context, answer=True):
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        if answer and update.effective_message:
            await update.effective_message.reply_text("Use music commands in a group.")
        return False
    if is_owner(user.id):
        return True
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        ok = member.status in ("administrator", "creator")
    except TelegramError:
        ok = False
    if not ok and answer and update.effective_message:
        await update.effective_message.reply_text("❌ Only group admins and the bot owner can control music.")
    return ok


def _music_playlist_get(chat_id, name):
    with connect() as con:
        row = con.execute("SELECT songs_json FROM music_playlists WHERE chat_id=? AND name=?", (chat_id, name)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row["songs_json"])
    except Exception:
        return []


def _music_playlist_save(chat_id, name, songs, user_id=0):
    with connect() as con:
        con.execute("""INSERT INTO music_playlists(chat_id,name,songs_json,created_by,updated_at)
            VALUES(?,?,?,?,?) ON CONFLICT(chat_id,name) DO UPDATE SET
            songs_json=excluded.songs_json, updated_at=excluded.updated_at""",
            (chat_id, name, json.dumps(songs, ensure_ascii=False), user_id, datetime.now(timezone.utc).isoformat()))


def _music_song_key(song):
    return str(song.get("id") or song.get("webpage_url") or song.get("url") or song.get("title", "")).casefold()


async def _music_extract_fallback(query, video=False):
    """Resolve YouTube first and SoundCloud second as fallback sources."""
    def work():
        import yt_dlp

        search_query = str(query or "").strip()
        if not search_query:
            raise ValueError("Please enter a song name or supported URL.")

        is_url = bool(re.match(r"https?://", search_query, re.I))
        fmt = "best[ext=mp4]/best" if video else "bestaudio/best"
        cookies_path = Path(os.getenv(
            "MUSIC_COOKIES_FILE",
            str(Path(__file__).with_name("cookies.txt"))
        ))
        cookies_file = (
            str(cookies_path)
            if cookies_path.is_file() and cookies_path.stat().st_size > 0
            else None
        )

        # Search YouTube first. SoundCloud is a fallback, not a second
        # mandatory search on every request (which adds avoidable latency).
        targets = [search_query] if is_url else [f"ytsearch5:{search_query}"]
        last_error = None
        candidates = []
        seen = set()

        search_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "default_search": "ytsearch",
            "source_address": "0.0.0.0",
            "socket_timeout": 12,
            "retries": 1,
        }
        if cookies_file and ("youtube.com" in search_query or "youtu.be" in search_query or not is_url):
            search_opts["cookiefile"] = cookies_file

        for target in targets:
            try:
                with yt_dlp.YoutubeDL(search_opts) as ydl:
                    info = ydl.extract_info(target, download=False)
                entries = info.get("entries") if info and info.get("entries") is not None else [info]
                for candidate in entries or []:
                    if not candidate:
                        continue
                    page_url = (candidate.get("webpage_url") or candidate.get("original_url") or candidate.get("url"))
                    if not page_url:
                        continue
                    if not str(page_url).startswith(("http://", "https://")):
                        extractor = str(candidate.get("ie_key") or candidate.get("extractor_key") or "").lower()
                        if "youtube" in extractor:
                            page_url = f"https://www.youtube.com/watch?v={page_url}"
                        elif "soundcloud" in extractor:
                            page_url = f"https://soundcloud.com/{page_url}"
                        else:
                            continue
                    key = str(page_url).casefold()
                    if key not in seen:
                        seen.add(key)
                        candidates.append((candidate, str(page_url)))
            except Exception as exc:
                last_error = exc
                LOG.warning("Music search failed for %s: %s", target.split(":", 1)[0], exc)

        # Resolve only the first few candidates. Crucially, download=False
        # returns the media URL immediately instead of downloading the song.
        for candidate, page_url in candidates[:4]:
            try:
                extract_opts = {
                    "format": fmt,
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "skip_download": True,
                    "source_address": "0.0.0.0",
                    "socket_timeout": 12,
                    "retries": 1,
                    "fragment_retries": 1,
                }
                if cookies_file and ("youtube.com" in page_url or "youtu.be" in page_url):
                    extract_opts["cookiefile"] = cookies_file
                with yt_dlp.YoutubeDL(extract_opts) as ydl:
                    data = ydl.extract_info(page_url, download=False)

                stream_url = data.get("url") if data else None
                requested = (data or {}).get("requested_formats") or []
                if requested:
                    # yt-dlp may return separate audio/video URLs for merged formats.
                    stream_url = requested[0].get("url") or stream_url
                if not stream_url:
                    raise ValueError("The source did not provide a direct media URL.")

                return {
                    "id": str(data.get("id") or candidate.get("id") or ""),
                    "title": str(data.get("title") or candidate.get("title") or "Unknown title"),
                    "artist": str(data.get("artist") or data.get("uploader") or data.get("channel") or candidate.get("uploader") or "Unknown artist"),
                    "duration": int(data.get("duration") or candidate.get("duration") or 0),
                    "webpage_url": page_url,
                    "stream_url": stream_url,
                    "thumbnail": data.get("thumbnail") or candidate.get("thumbnail") or "",
                    "video": bool(video),
                    "_http_headers": data.get("http_headers") or {},
                }
            except Exception as exc:
                last_error = exc
                LOG.warning("Skipping unavailable music candidate %s: %s", page_url, exc)

        # If YouTube had no playable result, try SoundCloud once as fallback.
        if not is_url and not video:
            try:
                with yt_dlp.YoutubeDL(search_opts) as ydl:
                    info = ydl.extract_info(f"scsearch5:{search_query}", download=False)
                for candidate in (info or {}).get("entries") or []:
                    page_url = candidate.get("webpage_url") or candidate.get("url")
                    if not page_url or not str(page_url).startswith("http"):
                        continue
                    try:
                        with yt_dlp.YoutubeDL({**search_opts, "extract_flat": False, "format": fmt}) as ydl:
                            data = ydl.extract_info(page_url, download=False)
                        stream_url = (data or {}).get("url")
                        if stream_url:
                            return {
                                "id": str(data.get("id") or candidate.get("id") or ""),
                                "title": str(data.get("title") or candidate.get("title") or "Unknown title"),
                                "artist": str(data.get("artist") or data.get("uploader") or "Unknown artist"),
                                "duration": int(data.get("duration") or candidate.get("duration") or 0),
                                "webpage_url": str(page_url),
                                "stream_url": stream_url,
                                "thumbnail": data.get("thumbnail") or candidate.get("thumbnail") or "",
                                "video": False,
                                "_http_headers": data.get("http_headers") or {},
                            }
                    except Exception as exc:
                        last_error = exc
                        LOG.warning("Skipping SoundCloud result %s: %s", page_url, exc)
            except Exception as exc:
                last_error = exc
                LOG.warning("SoundCloud fallback search failed: %s", exc)

        if last_error:
            raise RuntimeError(f"No playable result found. Source may be restricted or DRM-protected. Last error: {str(last_error)[:220]}")
        raise ValueError("No search results found. Try another title or a direct supported URL.")

    return await asyncio.to_thread(work)



async def _music_extract(query, video=False):
    """Primary KDMusic source, followed by existing YouTube/SoundCloud fallback."""
    search_query = str(query or "").strip()
    is_url = bool(re.match(r"https?://", search_query, re.I))
    if search_query and not is_url and not video:
        try:
            song = await _music_from_kdmusic(search_query)
            LOG.info("Resolved %r through KDMusic", search_query)
            return song
        except Exception as exc:
            LOG.warning("KDMusic failed for %r; trying fallback sources: %s", search_query, exc)
    return await _music_extract_fallback(search_query, video=video)


def _music_duration(seconds):
    seconds = max(0, int(seconds or 0))
    return f"{seconds//60:02d}:{seconds%60:02d}" if seconds < 3600 else f"{seconds//3600}:{(seconds%3600)//60:02d}:{seconds%60:02d}"


def _music_keyboard(chat_id):
    auto = get_setting(chat_id, "music_autoplay", "off") == "on"
    auto_label = "Autoplay: ON" if auto else "Autoplay: OFF"
    paused = MUSIC_PAUSED.get(chat_id, False)
    pause_label = "▶ Resume" if paused else "⏸ Pause"
    pause_action = "resume" if paused else "pause"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⏮ Previous", callback_data=f"music:previous:{chat_id}"),
         InlineKeyboardButton(pause_label, callback_data=f"music:{pause_action}:{chat_id}"),
         InlineKeyboardButton("⏭ Skip", callback_data=f"music:skip:{chat_id}")],
        [InlineKeyboardButton("🔊 Volume", callback_data=f"music:volume:{chat_id}"),
         InlineKeyboardButton("📜 Queue", callback_data=f"music:queue:{chat_id}"),
         InlineKeyboardButton("⏹ End", callback_data=f"music:end:{chat_id}")],
        [InlineKeyboardButton("🎤 Lyrics", callback_data=f"music:lyrics:{chat_id}"),
         InlineKeyboardButton(auto_label, callback_data=f"music:autoplay:{chat_id}")],
        [InlineKeyboardButton("❤️ Liked Song", callback_data=f"music:like:{chat_id}")],
    ])


async def _music_make_card(song, requester):
    """Create a premium 16:9 Now Playing card using the actual song thumbnail."""
    try:
        from io import BytesIO
        from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps
        thumb = None
        if song.get("thumbnail"):
            try:
                async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
                    response = await client.get(song["thumbnail"])
                    response.raise_for_status()
                thumb = Image.open(BytesIO(response.content)).convert("RGB")
            except Exception:
                thumb = None
        if thumb is None:
            thumb = Image.new("RGB", (600, 600), (38, 42, 60))
        canvas = ImageOps.fit(thumb, (1280, 720)).filter(ImageFilter.GaussianBlur(24))
        canvas = Image.blend(canvas, Image.new("RGB", canvas.size, (8, 12, 24)), 0.72).convert("RGBA")
        overlay = Image.new("RGBA", canvas.size, (5, 9, 20, 115))
        canvas = Image.alpha_composite(canvas, overlay)
        draw = ImageDraw.Draw(canvas)
        try:
            regular = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 30)
            bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 48)
            small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 25)
        except Exception:
            regular = bold = small = ImageFont.load_default()
        # Album artwork panel.
        cover = ImageOps.fit(thumb, (440, 440))
        mask = Image.new("L", (440, 440), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, 439, 439), radius=28, fill=255)
        canvas.paste(cover, (90, 140), mask)
        # Vinyl disc and grooves.
        cx, cy, radius = 900, 365, 235
        draw.ellipse((cx-radius, cy-radius, cx+radius, cy+radius), fill=(10, 12, 19, 245), outline=(100, 112, 135, 220), width=5)
        for r in (190, 165, 140, 115):
            draw.ellipse((cx-r, cy-r, cx+r, cy+r), outline=(58, 67, 84, 220), width=2)
        center = ImageOps.fit(thumb, (145, 145))
        cmask = Image.new("L", (145, 145), 0); ImageDraw.Draw(cmask).ellipse((0,0,144,144), fill=255)
        canvas.paste(center, (cx-72, cy-72), cmask)
        draw.ellipse((cx-8, cy-8, cx+8, cy+8), fill=(225, 230, 240, 255))
        draw.text((90, 55), "◈  NOW PLAYING  ◈", font=bold, fill=(245, 248, 255, 255))
        title = str(song.get("title", "Unknown title"))[:48]
        artist = str(song.get("artist", "Unknown artist"))[:48]
        draw.text((90, 615), title, font=bold, fill=(255, 255, 255, 255))
        draw.text((90, 670), f"{artist}  •  {_music_duration(song.get('duration'))}", font=regular, fill=(190, 205, 225, 255))
        requester_text = re.sub(r"<[^>]+>", "", str(requester))
        requester_text = html.unescape(requester_text).replace("@", "")[:24]
        draw.text((865, 645), f"Requested by {requester_text}", font=small, fill=(220, 230, 242, 255))
        draw.text((865, 680), "Developer - @k4nha06", font=small, fill=(140, 220, 180, 255))
        output = f"/tmp/nowplaying_{abs(hash((song.get('id'), time.time())))}.jpg"
        canvas.convert("RGB").save(output, "JPEG", quality=88, optimize=True)
        return output
    except Exception as exc:
        LOG.warning("Now playing artwork generation failed: %s", exc)
        return None


async def _music_now_playing(app, chat_id, song, requester):
    caption = ("◈ ɴᴏᴡ ᴘʟᴀʏɪɴɢ ◈\n\n"
               f"🎧 ┊ {html.escape(song.get('title','Unknown title'))}\n"
               f"🎙 ┊ {html.escape(song.get('artist','Unknown artist'))}\n"
               f"⏱ ┊ {_music_duration(song.get('duration'))}\n"
               f"👤 ┊ {requester}\n\n"
               "▰▰▰▰▰▱▱▱▱▱  ♫\n\n"
               "👨‍💻 Developer - @k4nha06")
    markup = _music_keyboard(chat_id)
    card_path = await _music_make_card(song, requester)
    try:
        if card_path and os.path.exists(card_path):
            with open(card_path, "rb") as photo:
                msg = await app.bot.send_photo(chat_id, photo, caption=caption, reply_markup=markup, parse_mode="HTML")
            try: os.remove(card_path)
            except OSError: pass
        elif song.get("thumbnail"):
            msg = await app.bot.send_photo(chat_id, song["thumbnail"], caption=caption, reply_markup=markup, parse_mode="HTML")
        else:
            msg = await app.bot.send_message(chat_id, caption, reply_markup=markup, parse_mode="HTML")
        MUSIC_MESSAGES[chat_id] = msg.message_id
    except Exception as exc:
        LOG.warning("Now playing message failed: %s", exc)
        msg = await app.bot.send_message(chat_id, caption, reply_markup=markup, parse_mode="HTML")
        MUSIC_MESSAGES[chat_id] = msg.message_id


async def _music_end_watchdog(app, chat_id, song_key, duration):
    """Fallback track-end detector for PyTgCalls builds that miss stream_end updates."""
    try:
        await asyncio.sleep(max(1, int(duration)) + 4)
        while MUSIC_PAUSED.get(chat_id, False):
            await asyncio.sleep(5)
        current = MUSIC_CURRENT.get(chat_id)
        if current and _music_song_key(current) == song_key:
            LOG.info("Music duration watchdog advancing chat %s", chat_id)
            await _music_play_next(app, chat_id, expected_current_key=song_key)
    except asyncio.CancelledError:
        raise
    except Exception:
        LOG.exception("Music duration watchdog failed for chat %s", chat_id)


async def _music_start_song(app, chat_id, song, requester=None):
    global MUSIC_CALLS
    if not MUSIC_CALLS:
        raise RuntimeError("VC music dependencies are not initialized. Check API_ID, API_HASH and SESSION_STRING.")
    old = MUSIC_CURRENT.get(chat_id)
    if old and _music_song_key(old) != _music_song_key(song):
        MUSIC_HISTORY.setdefault(chat_id, []).append(old)
        MUSIC_HISTORY[chat_id] = MUSIC_HISTORY[chat_id][-20:]
    await MUSIC_CALLS.play(chat_id, song["stream_url"])
    MUSIC_CURRENT[chat_id] = song
    MUSIC_IS_VIDEO[chat_id] = bool(song.get("video"))
    previous_task = MUSIC_END_TASKS.get(chat_id)
    if previous_task and previous_task is not asyncio.current_task() and not previous_task.done():
        previous_task.cancel()
    duration = int(song.get("duration") or 0)
    if duration > 0:
        key = _music_song_key(song)
        MUSIC_END_TASKS[chat_id] = asyncio.create_task(
            _music_end_watchdog(app, chat_id, key, duration),
            name=f"music-end-watchdog-{chat_id}"
        )
    else:
        MUSIC_END_TASKS.pop(chat_id, None)
    await _music_now_playing(app, chat_id, song, requester or song.get("requested_by", "Admin"))


async def _music_autoplay_next(app, chat_id):
    if get_setting(chat_id, "music_autoplay", "off") != "on":
        return False
    current = MUSIC_CURRENT.get(chat_id)
    if not current:
        return False

    title = str(current.get("title") or "").strip()
    artist = str(current.get("artist") or "").strip()
    queries = []
    if artist and title:
        queries.extend([
            f"{artist} similar songs to {title}",
            f"songs like {title} by {artist}",
            f"{artist} popular songs",
        ])
    elif title:
        queries.extend([f"songs similar to {title}", f"related to {title}"])
    if not queries:
        queries = ["popular music"]

    last_error = None
    current_key = _music_song_key(current)
    for query in queries:
        try:
            song = await _music_extract(query, video=False)
            if _music_song_key(song) == current_key:
                LOG.info("Autoplay skipped duplicate result for %s: %s", chat_id, query)
                continue
            song["requested_by"] = "Autoplay"
            await _music_start_song(app, chat_id, song, "Autoplay")
            LOG.info("Autoplay started in %s using query %r", chat_id, query)
            return True
        except Exception as exc:
            last_error = exc
            LOG.warning("Autoplay query failed for %s (%s): %s", chat_id, query, exc)
    if last_error:
        LOG.warning("All autoplay searches failed for %s: %s", chat_id, last_error)
    return False


async def _music_play_next(app, chat_id, expected_current_key=None):
    async with _music_lock(chat_id):
        if expected_current_key is not None:
            current_now = MUSIC_CURRENT.get(chat_id)
            if not current_now or _music_song_key(current_now) != expected_current_key:
                return False
        queue = MUSIC_QUEUES.setdefault(chat_id, [])
        while queue:
            song = queue.pop(0)
            try:
                # Re-resolve expiring YouTube stream URLs from the stable page URL.
                if not str(song.get("webpage_url", "")).startswith("/tmp/music_"):
                    requested_by = song.get("requested_by", "Queue")
                    song = await _music_extract(song.get("webpage_url") or song.get("title"), video=bool(song.get("video")))
                    song["requested_by"] = requested_by
                await _music_start_song(app, chat_id, song, song.get("requested_by", "Queue"))
                return True
            except Exception as exc:
                LOG.warning("Queued song failed: %s", exc)
        # Keep the last track available as context for related-song autoplay.
        if await _music_autoplay_next(app, chat_id):
            return True
        MUSIC_CURRENT.pop(chat_id, None)
        return False


async def music_stream_ended(_, update):
    if update.chat_id in MUSIC_SUPPRESS_END:
        MUSIC_SUPPRESS_END.discard(update.chat_id)
        return
    try:
        await _music_play_next(_MUSIC_APP, update.chat_id)
    except Exception:
        LOG.exception("Could not advance music queue")


_MUSIC_APP = None


async def music_startup(app):
    global MUSIC_CLIENT, MUSIC_CALLS, _MUSIC_APP
    _MUSIC_APP = app
    api_id = os.getenv("API_ID", "").strip()
    api_hash = os.getenv("API_HASH", "").strip()
    session = os.getenv("SESSION_STRING", "").strip()
    if not (api_id and api_hash and session):
        LOG.warning("VC music disabled: API_ID/API_HASH/SESSION_STRING are not all configured")
        return
    try:
        # Import Pyrogram inside the running PTB event loop. This also avoids
        # Pyrogram 2.0.106 asking Python 3.14 for a non-existent default loop
        # during a plain module-level import.
        from pyrogram import Client, filters as pyro_filters
        import pyrogram.errors as pyrogram_errors

        # PyTgCalls 3.0.1 uses legacy lowercase-c spelling for these errors,
        # while Pyrogram 2.0.106 exports the CamelCase names. Add aliases before
        # importing PyTgCalls so its internal imports can resolve them.
        # Use the CamelCase classes when available. Some Pyrogram builds do
        # not expose one or both names, so provide a safe RPCError fallback
        # to let PyTgCalls 3.0.1 finish importing on those builds.
        _rpc_error = getattr(pyrogram_errors, "RPCError", Exception)
        pyrogram_errors.GroupcallForbidden = getattr(
            pyrogram_errors, "GroupCallForbidden", _rpc_error
        )
        pyrogram_errors.GroupcallInvalid = getattr(
            pyrogram_errors, "GroupCallInvalid", _rpc_error
        )

        from pytgcalls import PyTgCalls, filters as call_filters
        from pyrogram.handlers import MessageHandler as PyrogramMessageHandler
        MUSIC_CLIENT = Client("music_assistant", api_id=int(api_id), api_hash=api_hash, session_string=session,
                              in_memory=True)
        MUSIC_CALLS = PyTgCalls(MUSIC_CLIENT)
        MUSIC_CALLS.on_update(call_filters.stream_end())(music_stream_ended)
        await MUSIC_CLIENT.start()
        MUSIC_CLIENT.add_handler(
            PyrogramMessageHandler(
                _music_source_message_handler,
                pyro_filters.private & pyro_filters.incoming,
            ),
            group=0,
        )
        await MUSIC_CALLS.start()
        LOG.info("VC music assistant connected")
    except Exception:
        LOG.exception("VC music startup failed")
        MUSIC_CLIENT = None
        MUSIC_CALLS = None


async def music_shutdown(app):
    global MUSIC_CLIENT, MUSIC_CALLS
    try:
        if MUSIC_CALLS:
            await MUSIC_CALLS.stop()
    except Exception:
        LOG.exception("PyTgCalls shutdown failed")
    try:
        if MUSIC_CLIENT:
            await MUSIC_CLIENT.stop()
    except Exception:
        LOG.exception("Assistant client shutdown failed")


async def _music_request(update, context, video=False, force=False):
    if not await music_is_admin(update, context): return
    msg, chat = update.effective_message, update.effective_chat
    if not MUSIC_CALLS:
        await msg.reply_text("❌ Music assistant is not connected. Check API_ID, API_HASH and SESSION_STRING in hosting variables.")
        return
    # If the assistant is absent, ask the Bot API bot to create an invite link
    # (requires the bot to be an admin with Invite Users permission), then let
    # the logged-in assistant account join using that link.
    try:
        await MUSIC_CLIENT.get_chat_member(chat.id, "me")
    except Exception:
        assistant_link = f"https://t.me/{MUSIC_ASSISTANT_USERNAME}"
        try:
            invite = await context.bot.create_chat_invite_link(
                chat_id=chat.id,
                name="Music assistant invite",
                member_limit=1,
            )
            await MUSIC_CLIENT.join_chat(invite.invite_link)
            # Verify membership before attempting VC playback.
            await MUSIC_CLIENT.get_chat_member(chat.id, "me")
        except Exception as invite_exc:
            LOG.warning("Could not auto-invite music assistant to %s: %s", chat.id, invite_exc)
            await msg.reply_text(
                "⚠️ <b>Could not automatically add the Music Assistant.</b>\n\n"
                f"Add <a href=\"{assistant_link}\">@{MUSIC_ASSISTANT_USERNAME}</a> manually, "
                "then run /play again.\n\n"
                "Check that this bot is an admin with <b>Invite Users</b> permission.",
                parse_mode="HTML", disable_web_page_preview=True
            )
            return
    query = " ".join(context.args).strip()
    replied = msg.reply_to_message
    if not query and replied:
        media = replied.audio or replied.voice or replied.video or replied.document
        if media:
            file = await context.bot.get_file(media.file_id)
            local_path = f"/tmp/music_{chat.id}_{replied.message_id}"
            await file.download_to_drive(local_path)
            song = {"id": str(replied.message_id), "title": getattr(media, "file_name", None) or "Telegram audio",
                    "artist": "Telegram media", "duration": int(getattr(media, "duration", 0) or 0),
                    "webpage_url": local_path, "stream_url": local_path, "thumbnail": "", "video": bool(video or replied.video),
                    "requested_by": update.effective_user.mention_html()}
        else:
            await msg.reply_text("Reply to an audio/video file or provide a song name/URL."); return
    elif query:
        status = await msg.reply_text("🔎 Searching music...")
        try:
            song = await _music_extract(query, video=video)
        except Exception as exc:
            await status.edit_text(f"❌ Song search failed: {html.escape(str(exc)[:250])}", parse_mode="HTML"); return
        song["requested_by"] = update.effective_user.mention_html()
    else:
        await msg.reply_text("Usage: /play <song name or YouTube URL> (or reply to audio).\nUse /vplay for video."); return
    if force:
        MUSIC_QUEUES[chat.id] = []
        if chat.id in MUSIC_CURRENT:
            try:
                MUSIC_SUPPRESS_END.add(chat.id)
                await MUSIC_CALLS.leave_call(chat.id)
            except Exception:
                MUSIC_SUPPRESS_END.discard(chat.id)
            MUSIC_CURRENT.pop(chat.id, None)
    if chat.id in MUSIC_CURRENT and not force:
        MUSIC_QUEUES.setdefault(chat.id, []).append(song)
        await msg.reply_text(f"➕ Added to queue: {html.escape(song['title'])}", parse_mode="HTML")
        return
    try:
        await _music_start_song(context.application, chat.id, song, update.effective_user.mention_html())
        try: await status.delete()
        except Exception: pass
    except Exception as exc:
        await msg.reply_text(f"❌ Could not join/play in VC: {html.escape(str(exc)[:250])}", parse_mode="HTML")


async def play_music(update, context): await _music_request(update, context, video=False, force=False)
async def vplay_music(update, context): await _music_request(update, context, video=True, force=False)
async def playforce_music(update, context): await _music_request(update, context, video=False, force=True)


async def _music_simple_control(update, context, action):
    if not await music_is_admin(update, context): return
    chat_id = update.effective_chat.id
    if not MUSIC_CALLS:
        await update.effective_message.reply_text("❌ Music assistant is not connected."); return
    try:
        if action == "pause": await MUSIC_CALLS.pause(chat_id); MUSIC_PAUSED[chat_id]=True
        elif action == "resume": await MUSIC_CALLS.resume(chat_id); MUSIC_PAUSED[chat_id]=False
        elif action == "skip":
            current = MUSIC_CURRENT.get(chat_id)
            if current: MUSIC_HISTORY.setdefault(chat_id, []).append(current)
            MUSIC_SUPPRESS_END.add(chat_id)
            await MUSIC_CALLS.leave_call(chat_id)
            MUSIC_CURRENT.pop(chat_id, None)
            await _music_play_next(context.application, chat_id)
        elif action == "end":
            MUSIC_SUPPRESS_END.add(chat_id)
            await MUSIC_CALLS.leave_call(chat_id)
            MUSIC_CURRENT.pop(chat_id, None); MUSIC_QUEUES[chat_id] = []
            end_task = MUSIC_END_TASKS.pop(chat_id, None)
            if end_task and end_task is not asyncio.current_task(): end_task.cancel()
        elif action == "volume":
            value = int(context.args[0]) if context.args else MUSIC_VOLUMES.get(chat_id, 100)
            value = max(1, min(200, value)); MUSIC_VOLUMES[chat_id] = value
            await MUSIC_CALLS.change_volume_call(chat_id, value)
            await update.effective_message.reply_text(f"🔊 Volume set to {value}%")
        elif action == "seek":
            if not context.args: await update.effective_message.reply_text("Usage: /seek <seconds>"); return
            seek_fn = getattr(MUSIC_CALLS, "seek", None)
            if not seek_fn: await update.effective_message.reply_text("Seek is not supported by this installed PyTgCalls build."); return
            await seek_fn(chat_id, int(context.args[0]))
        elif action == "shuffle": random.shuffle(MUSIC_QUEUES.setdefault(chat_id, [])); await update.effective_message.reply_text("🔀 Queue shuffled."); return
        elif action == "clear": MUSIC_QUEUES[chat_id] = []; await update.effective_message.reply_text("🧹 Queue cleared."); return
        elif action == "playnext":
            if not context.args: await update.effective_message.reply_text("Usage: /playnext <song>"); return
            song = await _music_extract(" ".join(context.args)); song["requested_by"] = update.effective_user.mention_html()
            MUSIC_QUEUES.setdefault(chat_id, []).insert(0, song); await update.effective_message.reply_text("⏭ Added as next song."); return
        elif action == "remove":
            if not context.args or not context.args[0].isdigit(): await update.effective_message.reply_text("Usage: /remove <queue number>"); return
            idx=int(context.args[0])-1; q=MUSIC_QUEUES.setdefault(chat_id, [])
            if 0 <= idx < len(q): q.pop(idx); await update.effective_message.reply_text("🗑 Removed from queue.")
            else: await update.effective_message.reply_text("Invalid queue number.")
            return
        await update.effective_message.reply_text(f"✅ {action.title()} command completed.")
    except Exception as exc:
        await update.effective_message.reply_text(f"❌ Music control failed: {html.escape(str(exc)[:200])}", parse_mode="HTML")


async def pause_music(u,c): await _music_simple_control(u,c,"pause")
async def resume_music(u,c): await _music_simple_control(u,c,"resume")
async def skip_music(u,c): await _music_simple_control(u,c,"skip")
async def end_music(u,c): await _music_simple_control(u,c,"end")
async def volume_music(u,c): await _music_simple_control(u,c,"volume")
async def seek_music(u,c): await _music_simple_control(u,c,"seek")
async def shuffle_music(u,c): await _music_simple_control(u,c,"shuffle")
async def clear_music(u,c): await _music_simple_control(u,c,"clear")
async def remove_music(u,c): await _music_simple_control(u,c,"remove")
async def playnext_music(u,c): await _music_simple_control(u,c,"playnext")


async def queue_music(update, context):
    if not await music_is_admin(update, context): return
    q=MUSIC_QUEUES.get(update.effective_chat.id, [])
    current=MUSIC_CURRENT.get(update.effective_chat.id)
    lines=["🎶 <b>Music Queue</b>"]
    if current: lines.append("▶️ " + html.escape(current.get("title", "Unknown")))
    lines += [f"{i}. {html.escape(x.get('title','Unknown'))}" for i,x in enumerate(q,1)]
    await update.effective_message.reply_text("\n".join(lines) if len(lines)>1 else "Queue is empty.", parse_mode="HTML")


async def autoplay_music(update, context):
    if not await music_is_admin(update, context): return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        await update.effective_message.reply_text("Usage: /autoplay on or /autoplay off"); return
    set_setting(update.effective_chat.id, "music_autoplay", context.args[0].lower())
    await update.effective_message.reply_text("🔁 Autoplay " + context.args[0].upper())


async def playlist_music(update, context):
    if not await music_is_admin(update, context): return
    chat_id=update.effective_chat.id; args=context.args
    if not args:
        with connect() as con:
            rows=con.execute("SELECT name,songs_json FROM music_playlists WHERE chat_id=? ORDER BY name",(chat_id,)).fetchall()
        if not rows: await update.effective_message.reply_text("No saved playlists yet. Use /playlist save <name>."); return
        await update.effective_message.reply_text("🎵 Saved playlists:\n"+"\n".join(f"• {r['name']} ({len(json.loads(r['songs_json']))} songs)" for r in rows)); return
    action=args[0].lower(); name=" ".join(args[1:]).strip()
    if action in ("save", "add", "play", "delete", "show") and not name:
        await update.effective_message.reply_text(f"Usage: /playlist {action} <name>"); return
    if action == "save":
        q=MUSIC_QUEUES.get(chat_id, [])
        current=MUSIC_CURRENT.get(chat_id)
        songs=([current] if current else []) + list(q)
        if not songs: await update.effective_message.reply_text("Queue is empty; add songs first."); return
        _music_playlist_save(chat_id,name,songs,update.effective_user.id); await update.effective_message.reply_text(f"✅ Saved {len(songs)} songs to '{name}'.")
    elif action == "add":
        song=MUSIC_CURRENT.get(chat_id)
        if not song: await update.effective_message.reply_text("No song is currently playing."); return
        q=_music_playlist_get(chat_id,name) or []; q.append(song); _music_playlist_save(chat_id,name,q,update.effective_user.id)
        await update.effective_message.reply_text(f"❤️ Added current song to '{name}'.")
    elif action == "show":
        q=_music_playlist_get(chat_id,name)
        if q is None: await update.effective_message.reply_text("Playlist not found."); return
        await update.effective_message.reply_text(f"🎵 {name}\n"+"\n".join(f"{i}. {x.get('title','Unknown')}" for i,x in enumerate(q,1)))
    elif action == "delete":
        with connect() as con: cur=con.execute("DELETE FROM music_playlists WHERE chat_id=? AND name=?",(chat_id,name))
        await update.effective_message.reply_text("🗑 Playlist deleted." if cur.rowcount else "Playlist not found.")
    elif action == "play":
        q=_music_playlist_get(chat_id,name)
        if not q: await update.effective_message.reply_text("Playlist not found or empty."); return
        MUSIC_QUEUES[chat_id]=q[:]
        if chat_id in MUSIC_CURRENT and MUSIC_CALLS:
            try:
                MUSIC_SUPPRESS_END.add(chat_id)
                await MUSIC_CALLS.leave_call(chat_id)
            except Exception:
                MUSIC_SUPPRESS_END.discard(chat_id)
            MUSIC_CURRENT.pop(chat_id,None)
        await _music_play_next(context.application,chat_id)
        await update.effective_message.reply_text(f"▶️ Playing playlist '{name}'.")
    else:
        await update.effective_message.reply_text("Commands: /playlist save|play|add|show|delete <name>")


async def music_callback(update, context):
    q=update.callback_query
    try: _, action, raw_chat = q.data.split(":",2); chat_id=int(raw_chat)
    except Exception: await q.answer("Invalid control", show_alert=True); return
    try:
        member=await context.bot.get_chat_member(chat_id,q.from_user.id)
        allowed=is_owner(q.from_user.id) or member.status in ("administrator","creator")
    except Exception: allowed=is_owner(q.from_user.id)
    if not allowed: await q.answer("Only group admins and bot owner can use music controls.",show_alert=True); return
    if action == "queue":
        await q.answer("Queue opened")
        lines=[f"▶️ {MUSIC_CURRENT.get(chat_id,{}).get('title','No song playing')}"]+[f"{i}. {x.get('title','Unknown')}" for i,x in enumerate(MUSIC_QUEUES.get(chat_id,[]),1)]
        await context.bot.send_message(chat_id,"🎶 Queue\n"+"\n".join(lines)); return
    if action == "autoplay":
        new="off" if get_setting(chat_id,"music_autoplay","off")=="on" else "on"
        set_setting(chat_id,"music_autoplay",new)
        await q.answer("Autoplay "+new.upper())
        try: await q.edit_message_reply_markup(reply_markup=_music_keyboard(chat_id))
        except Exception: pass
        return
    if action == "like":
        song=MUSIC_CURRENT.get(chat_id)
        if not song: await q.answer("No current song",show_alert=True); return
        key=_music_song_key(song)
        with connect() as con:
            con.execute("INSERT OR IGNORE INTO music_likes(chat_id,user_id,song_key,song_json,liked_at) VALUES(?,?,?,?,?)",
                        (chat_id,q.from_user.id,key,json.dumps(song,ensure_ascii=False),datetime.now(timezone.utc).isoformat()))
        likes=_music_playlist_get(chat_id,"Liked Songs") or []
        if not any(_music_song_key(x)==key for x in likes): likes.append(song); _music_playlist_save(chat_id,"Liked Songs",likes,q.from_user.id)
        await q.answer("❤️ Added to Liked Songs")
        return
    if not MUSIC_CALLS: await q.answer("Music player offline",show_alert=True); return
    try:
        if action == "pause": await MUSIC_CALLS.pause(chat_id); MUSIC_PAUSED[chat_id]=True; label="Paused"
        elif action == "resume": await MUSIC_CALLS.resume(chat_id); MUSIC_PAUSED[chat_id]=False; label="Resumed"
        elif action == "skip":
            current=MUSIC_CURRENT.get(chat_id)
            if current: MUSIC_HISTORY.setdefault(chat_id, []).append(current)
            MUSIC_SUPPRESS_END.add(chat_id); await MUSIC_CALLS.leave_call(chat_id); MUSIC_CURRENT.pop(chat_id,None)
            await _music_play_next(context.application,chat_id); label="Skipped"
        elif action == "previous":
            history=MUSIC_HISTORY.get(chat_id, [])
            if not history: await q.answer("No previous song is available.",show_alert=True); return
            previous=history.pop(); current=MUSIC_CURRENT.get(chat_id)
            if current: MUSIC_QUEUES.setdefault(chat_id, []).insert(0,current)
            MUSIC_SUPPRESS_END.add(chat_id); await MUSIC_CALLS.leave_call(chat_id); MUSIC_CURRENT.pop(chat_id,None)
            await _music_start_song(context.application,chat_id,previous,previous.get("requested_by","Previous")); label="Previous song"
        elif action == "end":
            MUSIC_SUPPRESS_END.add(chat_id); await MUSIC_CALLS.leave_call(chat_id); MUSIC_CURRENT.pop(chat_id,None); MUSIC_QUEUES[chat_id]=[]
            end_task=MUSIC_END_TASKS.pop(chat_id,None)
            if end_task and end_task is not asyncio.current_task(): end_task.cancel()
            label="Playback ended"
        elif action == "volume":
            value=min(200,MUSIC_VOLUMES.get(chat_id,100)+20); MUSIC_VOLUMES[chat_id]=value
            await MUSIC_CALLS.change_volume_call(chat_id,value); label=f"Volume {value}%"
        elif action == "lyrics":
            song=MUSIC_CURRENT.get(chat_id,{})
            artist=quote(song.get("artist", "")); title=quote(song.get("title", ""))
            try:
                async with httpx.AsyncClient(timeout=8) as client:
                    response=await client.get(f"https://api.lyrics.ovh/v1/{artist}/{title}")
                data=response.json(); lyrics=data.get("lyrics")
            except Exception: lyrics=None
            if lyrics: await context.bot.send_message(chat_id,"🎤 Lyrics\n\n"+lyrics[:3500])
            else: await context.bot.send_message(chat_id,"Lyrics are not available for this song.")
            label="Lyrics checked"
        else: label="Done"
        await q.answer(label)
        if action in ("pause", "resume", "autoplay"):
            try: await q.edit_message_reply_markup(reply_markup=_music_keyboard(chat_id))
            except Exception: pass
    except Exception as exc:
        await q.answer("Control failed: "+str(exc)[:100],show_alert=True)


async def guess_event_scheduler(app):
    while True:
        await asyncio.sleep(4*60*60)
        try:
            with connect() as con:
                chats=[r[0] for r in con.execute("SELECT DISTINCT chat_id FROM members WHERE chat_id<0").fetchall()]
            for chat_id in chats:
                try: await guess_event_drop(app,chat_id)
                except TelegramError as exc: LOG.warning("Could not drop guess event in %s: %s",chat_id,exc)
        except Exception: LOG.exception("Guess event scheduler failed")

async def post_init(app):
    app.create_task(guess_event_scheduler(app))
    await music_startup(app)

async def guess_command(update,context):
    msg=update.effective_message; chat=update.effective_chat; user=update.effective_user
    if chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP):
        await msg.reply_text("Use /g in a group event."); return
    if not context.args or not context.args[0].isdigit():
        await msg.reply_text("Usage: /g <number>"); return
    guess=int(context.args[0])
    if not 100<=guess<=500:
        await msg.reply_text("Choose a number between 100 and 500."); return
    with connect() as con:
        event=con.execute("SELECT * FROM guess_events WHERE chat_id=?",(chat.id,)).fetchone()
        if not event or event["expires_at"]<=time.time():
            con.execute("DELETE FROM guess_events WHERE chat_id=?",(chat.id,))
            await msg.reply_text("⌛ There is no active number event right now."); return
        row=con.execute("SELECT attempts FROM guess_attempts WHERE chat_id=? AND user_id=?",(chat.id,user.id)).fetchone()
        used=row["attempts"] if row else 0
        if used>=10:
            await msg.reply_text("⚠️ You have used all 10 guesses for this event."); return
        used+=1
        con.execute("INSERT INTO guess_attempts(chat_id,user_id,attempts) VALUES(?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET attempts=excluded.attempts",(chat.id,user.id,used))
        secret=event["secret"]; low=event["lower_bound"]; high=event["upper_bound"]; prize=event["prize"]
        if guess==secret:
            con.execute("DELETE FROM guess_events WHERE chat_id=?",(chat.id,))
            con.execute("DELETE FROM guess_attempts WHERE chat_id=?",(chat.id,))
            day=datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
            con.execute("INSERT INTO guess_stats(chat_id,user_id,day,wins) VALUES(?,?,?,1) ON CONFLICT(chat_id,user_id,day) DO UPDATE SET wins=wins+1",(chat.id,user.id,day))
            con.execute("INSERT INTO guess_group_daily(chat_id,day,wins) VALUES(?,?,1) ON CONFLICT(chat_id,day) DO UPDATE SET wins=wins+1",(chat.id,day))
            con.execute("INSERT OR IGNORE INTO economy(chat_id,user_id) VALUES(?,?)",(chat.id,user.id))
            con.execute("UPDATE economy SET coins=coins+? WHERE chat_id=? AND user_id=?",(prize,chat.id,user.id))
            balance=con.execute("SELECT coins FROM economy WHERE chat_id=? AND user_id=?",(chat.id,user.id)).fetchone()["coins"]
            total=con.execute("SELECT COALESCE(SUM(wins),0) AS n FROM guess_stats WHERE chat_id=? AND user_id=?",(chat.id,user.id)).fetchone()["n"]
            daily=con.execute("SELECT wins FROM guess_group_daily WHERE chat_id=? AND day=?",(chat.id,day)).fetchone()["wins"]
        else:
            if guess<secret: low=max(low,guess+1); con.execute("UPDATE guess_events SET lower_bound=? WHERE chat_id=?",(low,chat.id))
            else: high=min(high,guess-1); con.execute("UPDATE guess_events SET upper_bound=? WHERE chat_id=?",(high,chat.id))
    if guess==secret:
        await msg.reply_text(
            f"🎉 Congratulations — {user_tag(user)}! You guessed the right number.\n\n"
            f"🔑 Secret number: {secret}\n💰 Prize won: {prize:,} coins\n"
            f"💼 New balance: {balance:,} coins\n🏆 Total drops won here: {total}\n📅 Wins today: {daily}/6",
            parse_mode="HTML")
    else:
        hint="📉" if guess<secret else "📈"
        label="too low" if guess<secret else "too high"
        await msg.reply_text(f"{hint} [ {guess} ] is {label}!\n🎯 Range: [ {low} ──── {high} ]\n⚠️ Guesses left: {10-used}")


async def enforce_locks_handler(update, context):
    if await enforce_locks(update, context):
        raise ApplicationHandlerStop




# ------------------------------- ATLAS WORLD -------------------------------

# Optional geonamescache greatly expands the city dictionary; the curated fallback
# keeps the game usable when the package is not installed on the host.
ATLAS_COUNTRIES = {
"afghanistan","albania","algeria","andorra","angola","antigua and barbuda","argentina",
"armenia","australia","austria","azerbaijan","bahamas","bahrain","bangladesh","barbados",
"belarus","belgium","belize","benin","bhutan","bolivia","bosnia and herzegovina","botswana",
"brazil","brunei","bulgaria","burkina faso","burundi","cabo verde","cambodia","cameroon",
"canada","central african republic","chad","chile","china","colombia","comoros","congo",
"costa rica","cote d'ivoire","croatia","cuba","cyprus","czechia","democratic republic of the congo",
"denmark","djibouti","dominica","dominican republic","ecuador","egypt","el salvador",
"equatorial guinea","eritrea","estonia","eswatini","ethiopia","fiji","finland","france",
"gabon","gambia","georgia","germany","ghana","greece","grenada","guatemala","guinea",
"guinea-bissau","guyana","haiti","honduras","hungary","iceland","india","indonesia","iran",
"iraq","ireland","israel","italy","jamaica","japan","jordan","kazakhstan","kenya","kiribati",
"kuwait","kyrgyzstan","laos","latvia","lebanon","lesotho","liberia","libya","liechtenstein",
"lithuania","luxembourg","madagascar","malawi","malaysia","maldives","mali","malta",
"marshall islands","mauritania","mauritius","mexico","micronesia","moldova","monaco",
"mongolia","montenegro","morocco","mozambique","myanmar","namibia","nauru","nepal",
"netherlands","new zealand","nicaragua","niger","nigeria","north korea","north macedonia",
"norway","oman","pakistan","palau","palestine","panama","papua new guinea","paraguay",
"peru","philippines","poland","portugal","qatar","romania","russia","rwanda","saint kitts and nevis",
"saint lucia","saint vincent and the grenadines","samoa","san marino","sao tome and principe",
"saudi arabia","senegal","serbia","seychelles","sierra leone","singapore","slovakia","slovenia",
"solomon islands","somalia","south africa","south korea","south sudan","spain","sri lanka",
"sudan","suriname","sweden","switzerland","syria","tajikistan","tanzania","thailand","timor-leste",
"togo","tonga","trinidad and tobago","tunisia","turkey","turkmenistan","tuvalu","uganda",
"ukraine","united arab emirates","united kingdom","united states","uruguay","uzbekistan",
"vanuatu","vatican city","venezuela","vietnam","yemen","zambia","zimbabwe"
}

# Additional territories and regions shown in the supplied world list.
ATLAS_COUNTRIES.update({
    "greenland", "hong kong", "macau", "faroe islands", "bermuda", "cayman islands",
    "british virgin islands", "u.s. virgin islands", "virgin islands", "puerto rico",
    "guam", "american samoa", "northern mariana islands", "cook islands", "french polynesia",
    "new caledonia", "niue", "tokelau", "wallis and futuna", "anguilla", "aruba",
    "curacao", "sint maarten", "saint martin", "saint barthelemy", "montserrat",
    "turks and caicos islands", "gibraltar", "jersey", "guernsey", "isle of man",
    "kosovo", "northern cyprus", "western sahara", "sahrawi arab democratic republic",
    "reunion", "mayotte", "falkland islands", "south georgia and the south sandwich islands",
    "antarctica", "christmas island", "cocos islands", "keeling islands", "norfolk island",
    "pitcairn islands", "bouvet island", "heard island and mcdonald islands",
    "british indian ocean territory", "ashmore and cartier islands", "clipperton island",
    "svalbard", "jan mayen", "aland islands", "easter island", "canary islands",
    "azores", "madeira", "scotland", "wales", "england", "northern ireland"
})
ATLAS_CITIES = {
"abu dhabi","accra","addis ababa","adelaide","agra","ahmedabad","alexandria","algiers",
"amman","amsterdam","ankara","antwerp","athens","auckland","baghdad","baku","bali",
"bangkok","barcelona","beijing","beirut","belgrade","berlin","bern","bhopal","birmingham",
"bogota","boston","bratislava","brussels","bucharest","budapest"," buenos aires".strip(),
"cairo","calgary","canberra","cape town","caracas","casablanca","chennai","chiang mai",
"chicago","copenhagen","dakar","delhi","denver","dhaka","doha","dubai","dublin","edinburgh",
"florence","frankfurt","geneva","glasgow","guangzhou","hanoi","harare","helsinki","hong kong",
"honolulu","houston","hyderabad","istanbul","jakarta","jaipur","jerusalem","johannesburg",
" kabul","kathmandu","khartoum","kigali","kingston","kinshasa","kuala lumpur","kyoto","lagos",
"lahore","lima","lisbon","liverpool","london","los angeles","luanda","lucknow","lyon",
"madrid","manchester","manila","melbourne","mexico city","miami","milan","montreal","moscow",
"mumbai","munich","nairobi","naples","new delhi","new york","osaka","oslo","ottawa","panama city",
"paris","perth","phnom penh","prague","quito","reykjavik","riyadh","rome","rotterdam",
"san francisco","santiago","sao paulo","seattle","seoul","shanghai","singapore","stockholm",
"surat","sydney","taipei","tallinn","tehran","tokyo","toronto","tunis","valencia","vancouver",
"venice","vienna","warsaw","washington","wellington","yangon","zagreb","zurich","pune",
"kolkata","mumbai","chandigarh","kochi","indore","jodhpur","udaipur","varanasi","patna",
"ranchi","bhubaneswar","guwahati","visakhapatnam","coimbatore","madurai","amritsar",
"ludhiana","mysore","mangalore","rajkot","vadodara","nashik","aurangabad","meerut","kanpur",
"lucknow","agra","srinagar","jammu","shimla","dehradun","gangtok","imphal","aizawl",
"shillong","itanagar","panaji","thiruvananthapuram","tiruchirappalli","salem","vijayawada",
"guntur","warangal","noida","gurugram","faridabad","ghaziabad","prayagraj","bareilly",
"aligarh","moradabad","gorakhpur","dhanbad","jamshedpur","asansol","durgapur","siliguri",
"howrah","kharagpur","medina","mecca","jeddah","muscat","tehran","isfahan","tabriz",
"karachi","islamabad","faisalabad","peshawar","multan","rawalpindi","colombo","kandy",
"galle","male","kathmandu","pokhara","thimphu","paris","marseille","nice","toulouse",
"bordeaux","lille","nantes","strasbourg","lyon","london","manchester","birmingham",
"leeds","bristol","glasgow","cardiff","belfast","edinburgh","liverpool","newcastle",
"oxford","cambridge","brighton","milan","rome","naples","turin","palermo","florence",
"venice","bologna","athens","thessaloniki","istanbul","ankara","izmir","antalya","berlin",
"hamburg","munich","cologne","frankfurt","stuttgart","dresden","leipzig","amsterdam",
"rotterdam","the hague","utrecht","eindhoven","brussels","antwerp","ghent","bruges",
"zurich","geneva","basel","bern","vienna","salzburg","innsbruck","prague","brno",
"warsaw","krakow","gdansk","budapest","bucharest","cluj-napoca","sofia","plovdiv",
"belgrade","novi sad","zagreb","split","sarajevo","ljubljana","skopje","tirana",
"podgorica","reykjavik","oslo","bergen","stockholm","gothenburg","copenhagen","aarhus",
"helsinki","tampere","tallinn","riga","vilnius","moscow","saint petersburg","kyiv",
"odessa","minsk","tbilisi","yerevan","baku","astana","almaty","tashkent","samarkand",
"bishkek","dushanbe","beijing","shanghai","guangzhou","shenzhen","chengdu","wuhan",
"nanjing","xian","hong kong","macau","taipei","tokyo","osaka","kyoto","nagoya","sapporo",
"seoul","busan","pyongyang","ulaanbaatar","bangkok","chiang mai","phuket","hanoi",
"ho chi minh city","da nang","phnom penh","vientiane","yangon","mandalay","kuala lumpur",
"george town","singapore","jakarta","surabaya","bandung","bali","yogyakarta","manila",
"cebu city","davao","brunei","sydney","melbourne","brisbane","perth","adelaide","canberra",
"auckland","wellington","christchurch","suva","port moresby","cairo","alexandria","giza",
"casablanca","rabat","marrakesh","algiers","tunis","tripoli","khartoum","addis ababa",
"nairobi","mombasa","kampala","kigali","dar es salaam","dodoma","lusaka","harare",
"johannesburg","cape town","durban","pretoria","lagos","abuja","accra","kumasi","dakar",
"abidjan","bamako","niamey","nouakchott","conakry","freetown","monrovia","kinshasa",
"brazzaville","luanda","windhoek","gaborone","maputo","antananarivo","port louis",
"victoria","jerusalem","tel aviv","amman","beirut","damascus","baghdad","basra","tehran",
"tabriz","isfahan","karachi","lahore","islamabad","dhaka","chittagong","colombo","kandy",
"male","kathmandu","pokhara","thimphu","riyadh","jeddah","mecca","medina","doha","dubai",
"abu dhabi","muscat","kuwait city","manama","sanaa","new york","los angeles","chicago",
"houston","phoenix","philadelphia","san antonio","san diego","dallas","san jose","austin",
"jacksonville","san francisco","seattle","denver","boston","miami","atlanta","washington",
"las vegas","portland","detroit","orlando","honolulu","toronto","montreal","vancouver",
"ottawa","calgary","edmonton","quebec city","mexico city","guadalajara","monterrey",
"puebla","havana","santo domingo","kingston","port-au-prince","san juan","panama city",
"san jose","guatemala city","tegucigalpa","managua","san salvador","bogota","medellin",
"cali","caracas","quito","guayaquil","lima","cusco","la paz","santa cruz","santiago",
"valparaiso","buenos aires","cordoba","rosario","montevideo","asuncion","sao paulo",
"rio de janeiro","brasilia","salvador","recife","fortaleza","manaus","belém","georgetown",
"paramaribo","sucre","arequipa","cartagena","barranquilla"
}

# Broad India city/town coverage for Atlas World (states and union territories).
# Names are normalized by the existing Atlas validation code below.
ATLAS_INDIAN_CITIES = """
Abohar Achalpur Adilabad Adityapur Adoor Agartala Agra Ahmedabad Ahmednagar Aizawl Ajmer Akola Alappuzha Aligarh Alipurduar Alwar Ambala Ambikapur Amravati Amreli Amritsar Anand Anantapur Anantnag Angul Arakkonam Araria Arrah Asansol Aurangabad Ayodhya Azamgarh
Badaun Bagalkot Bahadurgarh Baharampur Bahraich Balaghat Balasore Ballari Balurghat Banda Bankura Banswara Baramati Baran Bardhaman Bareilly Baripada Barmer Barnala Barpeta Basirhat Batala Beawar Begusarai Belgaum Bengaluru Bettiah Betul Bhadrak Bhagalpur Bhandara Bharatpur Bharuch Bhavnagar Bhilai Bhilwara Bhimavaram Bhiwandi Bhiwani Bhopal Bhubaneswar Bhuj Bidar Bihar Sharif Bijapur Bikaner Bilaspur Bokaro Bongaigaon Botad Budaun Bulandshahr Burhanpur
Chandigarh Chandrapur Chapra Charkhi Dadri Chhatarpur Chhindwara Chikmagalur Chitradurga Chittoor Churu Coimbatore Cooch Behar Cuddalore Cuttack Daltonganj Daman Damoh Darbhanga Darjeeling Davanagere Dehradun Dehri Deoghar Dewas Dhanbad Dharamshala Dharmavaram Dhule Dibrugarh Dimapur Dindigul Diphu Dispur Diu Durg Durgapur Eluru Erode Etah Etawah
Faridabad Farrukhabad Fatehpur Firozabad Firozpur Gadag Gadarwara Gandhidham Gandhinagar Gangtok Gaya Ghaziabad Ghazipur Giridih Godhra Gokak Gondia Gopalganj Gorakhpur Greater Noida Gudivada Gulbarga Guna Guntur Gurugram Guwahati Gwalior Haldia Haldwani Hanumangarh Haora Hapur Hardoi Haridwar Hassan Hathras Hazaribagh Hindupur Hisar Hoshiarpur Hubballi Hugli Hyderabad Ichalkaranji Imphal Indore Itanagar Jabalpur Jagdalpur Jaipur Jalandhar Jalgaon Jalna Jammu Jamnagar Jamshedpur Jaunpur Jhalawar Jhansi Jharsuguda Jind Jodhpur Jorhat Junagadh
Kadapa Kaithal Kakinada Kalaburagi Kalyan Kanchipuram Kannur Kanpur Kanyakumari Kapurthala Karaikal Karimnagar Karnal Karur Kasaragod Kashipur Katihar Katni Khammam Khandwa Khanna Kharagpur Kochi Kohima Kolar Kolhapur Kolkata Kollam Korba Kota Kozhikode Krishnagiri Kullu Kumbakonam Kurnool Kurukshetra Lakhimpur Latur Loni Lucknow Ludhiana Machilipatnam Madikeri Madurai Mahbubnagar Malegaon Mangalore Mangaluru Mancherial Mandsaur Mandya Mangalagiri Mathura Mau Medininagar Meerut Mirzapur Moga Mohali Moradabad Morena Motihari Mumbai Munger Murshidabad Muzaffarnagar Muzaffarpur Mysuru
Nabadwip Nadiad Nagaon Nagapattinam Nagaur Nagpur Nainital Nanded Nandurbar Nandyal Narnaul Nashik Navi Mumbai Navsari Nellore New Delhi Nizamabad Noida Ongole Ooty Orai Osmanabad Palakkad Palanpur Palghar Pali Palwal Panaji Panchkula Panipat Paradeep Parbhani Patiala Patna Pathankot Patna Sahib Pauri Pithoragarh Pollachi Pondicherry Porbandar Port Blair Pratapgarh Proddatur Puducherry Pune Puri Purnia
Raebareli Raichur Raiganj Raigarh Raipur Rajahmundry Rajkot Rajnandgaon Rajapalayam Rajgarh Rajsamand Ramanathapuram Rampur Ranchi Ratlam Raurkela Rewa Rishikesh Rohtak Roorkee Rourkela Rudrapur Sagar Saharanpur Salem Sambalpur Sangli Sangrur Satara Satna Sehore Shahjahanpur Shillong Shimla Shivamogga Shoranur Sikar Silchar Siliguri Sindhudurg Sirsa Sitamarhi Sitapur Sivakasi Siwan Solan Solapur Sonipat Srikakulam Srinagar Sultanpur Surat Surendranagar
Tadepalligudem Tadipatri Tamluk Tanjore Tanuku Tenali Tezpur Thane Thanjavur Thiruvananthapuram Thrissur Tinsukia Tiruchirappalli Tirunelveli Tirupati Tiruppur Tiruvannamalai Tumakuru Udaipur Udgir Ujjain Ulhasnagar Una Unnao Vadodara Valsad Vapi Varanasi Vellore Veraval Vidisha Vijayapura Vijayawada Villupuram Virar Visakhapatnam Vizianagaram Warangal Wardha Yamunanagar Yavatmal

Andaman Nicobar Islands Andaman Port Blair Nicobar Car Nicobar Lakshadweep Kavaratti Minicoy Leh Kargil Srinagar Jammu Anantnag Baramulla Kathua Udhampur Rajouri Poonch Doda Kishtwar Reasi Samba Kupwara Ganderbal Bandipora Pulwama Shopian Budgam Ramban
Arunachal Pradesh Tawang Bomdila Ziro Pasighat Tezu Roing Namsai Changlang Khonsa Aalo Along Yupia Naharlagun
Assam Guwahati Dispur Silchar Dibrugarh Jorhat Tezpur Nagaon Tinsukia Sivasagar Bongaigaon Dhubri Goalpara Barpeta Nalbari Mangaldoi Haflong Diphu Karimganj Hailakandi Kokrajhar North Lakhimpur Dhemaji Golaghat
Bihar Patna Gaya Bhagalpur Muzaffarpur Darbhanga Purnia Arrah Begusarai Katihar Munger Chhapra Hajipur Bihar Sharif Bettiah Motihari Sitamarhi Samastipur Sasaram Dehri Siwan Buxar Jehanabad Nawada Jamui Lakhisarai Supaul Madhepura Saharsa Kishanganj Araria Banka Sheikhpura Khagaria
Chhattisgarh Raipur Bilaspur Durg Bhilai Korba Raigarh Jagdalpur Ambikapur Rajnandgaon Dhamtari Mahasamund Kanker Kondagaon Dantewada Sukma Bijapur Narayanpur Balod Baloda Bazar Bemetara Mungeli Jashpur Koriya Surajpur
Goa Panaji Margao Vasco da Gama Mapusa Ponda Bicholim Curchorem Canacona Pernem
Gujarat Ahmedabad Surat Vadodara Rajkot Bhavnagar Jamnagar Junagadh Gandhinagar Anand Nadiad Mehsana Morbi Surendranagar Bharuch Valsad Navsari Porbandar Palanpur Godhra Dahod Bhuj Gandhidham Veraval Amreli Botad Patan Himmatnagar Modasa Vyara
Haryana Chandigarh Gurugram Faridabad Panipat Ambala Karnal Hisar Rohtak Sonipat Yamunanagar Panchkula Bhiwani Sirsa Jind Kaithal Rewari Palwal Narnaul Fatehabad Kurukshetra Bahadurgarh
Himachal Pradesh Shimla Dharamshala Solan Mandi Kullu Manali Chamba Hamirpur Una Bilaspur Nahan Palampur Baddi Paonta Sahib Sundernagar Kangra Keylong
Jharkhand Ranchi Jamshedpur Dhanbad Bokaro Hazaribagh Deoghar Giridih Ramgarh Medininagar Daltonganj Chaibasa Dumka Phusro Sahibganj Godda Gumla Lohardaga Simdega
Karnataka Bengaluru Mysuru Mangaluru Hubballi Dharwad Belagavi Kalaburagi Davanagere Ballari Vijayapura Shivamogga Tumakuru Udupi Hassan Chikkamagaluru Kolar Mandya Chitradurga Raichur Bidar Bagalkot Gadag Haveri Karwar Madikeri Chamarajanagar Yadgir
Kerala Thiruvananthapuram Kochi Kozhikode Thrissur Kollam Alappuzha Palakkad Kannur Kottayam Malappuram Kasaragod Pathanamthitta Idukki Wayanad Ernakulam Ponnani Thalassery Guruvayur Muvattupuzha
Madhya Pradesh Bhopal Indore Jabalpur Gwalior Ujjain Sagar Dewas Satna Ratlam Rewa Murwara Katni Singrauli Burhanpur Khandwa Bhind Chhindwara Guna Shivpuri Vidisha Mandsaur Neemuch Itarsi Hoshangabad Narmadapuram Sehore Betul Damoh Pithampur
Maharashtra Mumbai Pune Nagpur Nashik Thane Navi Mumbai Pimpri Chinchwad Kalyan Dombivli Vasai Virar Mira Bhayandar Bhiwandi Solapur Kolhapur Amravati Nanded Sangli Malegaon Jalgaon Akola Latur Dhule Ahmednagar Chandrapur Parbhani Ichalkaranji Panvel Satara Ratnagiri Wardha Yavatmal Gondia Bhandara Beed Osmanabad Jalna Baramati
Manipur Imphal Thoubal Bishnupur Churachandpur Ukhrul Senapati Tamenglong Kakching Jiribam
Meghalaya Shillong Tura Jowai Nongstoin Williamnagar Baghmara Resubelpara
Mizoram Aizawl Lunglei Champhai Serchhip Kolasib Lawngtlai Mamit Saiha
Nagaland Kohima Dimapur Mokokchung Tuensang Wokha Zunheboto Mon Phek Peren
Odisha Bhubaneswar Cuttack Rourkela Berhampur Sambalpur Puri Balasore Baripada Bhadrak Jharsuguda Jeypore Angul Dhenkanal Kendujhar Keonjhar Koraput Rayagada Paradeep Jagatsinghpur Nayagarh Phulbani
Punjab Chandigarh Ludhiana Amritsar Jalandhar Patiala Bathinda Mohali Hoshiarpur Pathankot Moga Firozpur Abohar Malerkotla Khanna Phagwara Kapurthala Sangrur Barnala Rupnagar Faridkot Gurdaspur
Rajasthan Jaipur Jodhpur Udaipur Kota Ajmer Bikaner Alwar Bharatpur Bhilwara Sikar Pali Sri Ganganagar Hanumangarh Churu Jhunjhunu Barmer Jaisalmer Banswara Dungarpur Chittorgarh Tonk Sawai Madhopur Bundi Jhalawar Nagaur Beawar Kishangarh
Sikkim Gangtok Namchi Gyalshing Mangan Singtam Rangpo Jorethang
Tamil Nadu Chennai Coimbatore Madurai Tiruchirappalli Salem Tiruppur Erode Tirunelveli Vellore Thoothukudi Dindigul Thanjavur Ranipet Sivakasi Karur Cuddalore Kanchipuram Nagercoil Nagapattinam Krishnagiri Dharmapuri Ramanathapuram Virudhunagar Namakkal Tiruvannamalai Villupuram Perambalur Ariyalur Tenkasi Chengalpattu
Telangana Hyderabad Warangal Karimnagar Nizamabad Khammam Ramagundam Mahbubnagar Nalgonda Adilabad Suryapet Siddipet Miryalaguda Jagtial Mancherial Kothagudem Sangareddy Medak Bhongir
Tripura Agartala Udaipur Dharmanagar Kailashahar Belonia Ambassa Khowai Sabroom
Uttar Pradesh Lucknow Kanpur Ghaziabad Agra Varanasi Meerut Prayagraj Bareilly Aligarh Moradabad Saharanpur Gorakhpur Noida Greater Noida Firozabad Jhansi Muzaffarnagar Mathura Rampur Shahjahanpur Farrukhabad Ayodhya Sultanpur Rae Bareli Unnao Etawah Mainpuri Budaun Hapur Bulandshahr Sambhal Amroha Jaunpur Azamgarh Ballia Mau Ghazipur Mirzapur Sonbhadra Deoria Basti Gonda Bahraich Lakhimpur Sitapur Hardoi Banda Chitrakoot Fatehpur Orai Jalaun Lalitpur Bijnor Baghpat Kasganj Hathras Kannauj Etah Auraiya Barabanki Faizabad Pilibhit Pratapgarh Kaushambi Kushinagar Maharajganj Siddharthnagar Balrampur Shravasti Amethi Chandauli
Uttarakhand Dehradun Haridwar Roorkee Rishikesh Haldwani Rudrapur Kashipur Nainital Almora Pithoragarh Pauri Tehri Uttarkashi Chamoli Gopeshwar Bageshwar Champawat Vikasnagar
West Bengal Kolkata Howrah Durgapur Asansol Siliguri Kharagpur Haldia Darjeeling Jalpaiguri Cooch Behar Alipurduar Malda English Bazar Baharampur Berhampore Krishnanagar Ranaghat Kalyani Barrackpore Barasat Basirhat Bongaon Tamluk Medinipur Jhargram Bankura Purulia Bishnupur Suri Bolpur Rampurhat Balurghat Raiganj Islampur Canning Diamond Harbour Chinsurah Serampore Chandannagar Uttarpara Bansberia
Delhi New Delhi Delhi Shahdara Dwarka Rohini Narela Najafgarh
Puducherry Puducherry Karaikal Mahe Yanam
""".split()
ATLAS_CITIES.update(city.strip().casefold() for city in ATLAS_INDIAN_CITIES if city.strip())

ATLAS_CITIES = {x.strip() for x in ATLAS_CITIES if x.strip()}
# Curated additional city, town, county and regional names for Atlas.
ATLAS_CITIES.update(x.casefold() for x in """
Yorkshire West Yorkshire South Yorkshire North Yorkshire East Riding of Yorkshire
Northumberland Cumbria Lancashire Cheshire Merseyside Greater Manchester Merseyside
Tyne and Wear County Durham Northumberland Derbyshire Nottinghamshire Leicestershire
Lincolnshire Norfolk Suffolk Essex Kent Surrey Sussex East Sussex West Sussex Hampshire
Dorset Devon Cornwall Somerset Gloucestershire Oxfordshire Buckinghamshire Berkshire
Hertfordshire Bedfordshire Cambridgeshire Warwickshire Worcestershire Staffordshire
Shropshire Herefordshire Wiltshire Northamptonshire Rutland Gloucestershire
London Greater London West Midlands West Midlands County West Yorkshire
Aberdeenshire Angus Argyll and Bute Ayrshire Clackmannanshire Dumfries and Galloway
Dundee City East Ayrshire East Lothian Falkirk Fife Glasgow City Highland Inverclyde
Midlothian Moray North Ayrshire North Lanarkshire Orkney Perth and Kinross Renfrewshire
Scottish Borders Shetland South Ayrshire South Lanarkshire Stirling West Dunbartonshire
Western Isles Cardiff Swansea Newport Wrexham Gwynedd Powys Ceredigion Pembrokeshire
Carmarthenshire Flintshire Denbighshire Conwy Anglesey Monmouthshire Bridgend Caerphilly
Rhondda Cynon Taf Torfaen Vale of Glamorgan Belfast Derry Londonderry Lisburn Newry
Armagh Antrim Down Tyrone Fermanagh
London Leeds Sheffield Bradford Hull York Doncaster Rotherham Barnsley Wakefield
Huddersfield Halifax Harrogate Scarborough Middlesbrough Stockton-on-Tees Sunderland
Newcastle upon Tyne Gateshead Durham Carlisle Lancaster Preston Blackpool Blackburn
Manchester Salford Bolton Wigan Stockport Oldham Rochdale Bury Tameside Trafford
Liverpool Birkenhead St Helens Warrington Chester Crewe Macclesfield Nottingham Derby
Leicester Coventry Birmingham Wolverhampton Dudley Solihull Stoke-on-Trent Worcester
Gloucester Bristol Bath Swindon Oxford Cambridge Norwich Ipswich Colchester Chelmsford
Southend-on-Sea Canterbury Dover Maidstone Brighton Hove Portsmouth Southampton
Bournemouth Poole Exeter Plymouth Truro Falmouth Penzance Taunton Cheltenham
Edinburgh Glasgow Aberdeen Dundee Inverness Perth Stirling Paisley Falkirk
Cardiff Swansea Newport Barry Bridgend Wrexham Bangor St Davids
Belfast Derry Lisburn Newry Armagh Omagh Enniskillen Coleraine Ballymena
Johannesburg Cape Town Durban Pretoria Tshwane Port Elizabeth Gqeberha East London
Bloemfontein Kimberley Polokwane Mbombela Nelspruit Rustenburg Pietermaritzburg
Stellenbosch Paarl George Knysna Mossel Bay Richards Bay Soweto Sandton Benoni
Brisbane Gold Coast Sunshine Coast Townsville Cairns Toowoomba Rockhampton Mackay
Bundaberg Hervey Bay Gladstone Maryborough Gympie Ipswich Logan City Redcliffe
Sydney Newcastle Wollongong Central Coast Coffs Harbour Port Macquarie Tamworth Dubbo
Wagga Wagga Albury Orange Bathurst Broken Hill Canberra Melbourne Geelong Ballarat
Bendigo Shepparton Mildura Warrnambool Traralgon Hobart Launceston Devonport Burnie
Perth Fremantle Bunbury Geraldton Kalgoorlie Albany Broome Darwin Alice Springs
Adelaide Mount Gambier Whyalla Port Augusta Port Lincoln Murray Bridge Victor Harbor
Auckland Hamilton Tauranga Rotorua Taupo Whangarei Gisborne Napier Hastings New Plymouth
Palmerston North Whanganui Masterton Nelson Blenheim Greymouth Hokitika Christchurch
Timaru Oamaru Dunedin Queenstown Invercargill Wanaka Te Anau
Karachi Lahore Islamabad Rawalpindi Faisalabad Multan Peshawar Quetta Sialkot Gujranwala
Hyderabad Sukkur Bahawalpur Sargodha Abbottabad Mardan Mingora Gwadar Larkana
Kathmandu Pokhara Lalitpur Bhaktapur Biratnagar Birgunj Bharatpur Hetauda Janakpur
Dharan Butwal Nepalgunj Dhangadhi Itahari Gorkha Tansen Lumbini
Tokyo Yokohama Osaka Kyoto Kobe Nagoya Sapporo Fukuoka Hiroshima Sendai Nara
Beijing Shanghai Shenzhen Guangzhou Chengdu Chongqing Wuhan Tianjin Hangzhou Nanjing
Seoul Busan Incheon Daegu Daejeon Gwangju Ulsan Suwon Jeju
Bangkok Chiang Mai Phuket Pattaya Khon Kaen Hat Yai
Hanoi Ho Chi Minh City Da Nang Hue Hai Phong Can Tho Nha Trang
Jakarta Surabaya Bandung Medan Semarang Yogyakarta Makassar Denpasar
Manila Quezon City Cebu Davao Zamboanga Baguio Iloilo Bacolod
Tokyo Yokohama Osaka Kyoto Kobe Nagoya Sapporo Fukuoka Hiroshima Sendai
New York Los Angeles Chicago Houston Phoenix Philadelphia San Antonio San Diego Dallas
Austin Seattle Denver Boston Miami Atlanta Orlando Las Vegas Portland Detroit Nashville
Toronto Montreal Vancouver Calgary Edmonton Ottawa Winnipeg Quebec City Halifax
Mexico City Guadalajara Monterrey Puebla Tijuana Cancun Merida Oaxaca
Sao Paulo Rio de Janeiro Brasilia Salvador Fortaleza Belo Horizonte Curitiba Recife Manaus
Buenos Aires Cordoba Rosario Mendoza La Plata Montevideo Punta del Este
Paris Marseille Lyon Toulouse Nice Nantes Strasbourg Bordeaux Lille Rennes Grenoble
Madrid Barcelona Valencia Seville Zaragoza Malaga Bilbao Granada Alicante Murcia
Rome Milan Naples Turin Palermo Bologna Florence Venice Genoa Verona Bari Catania
Berlin Hamburg Munich Cologne Frankfurt Stuttgart Dusseldorf Leipzig Dresden Bremen
Amsterdam Rotterdam The Hague Utrecht Eindhoven Groningen Maastricht
Dublin Cork Galway Limerick Waterford Belfast Edinburgh Glasgow Cardiff Swansea
""".split())
try:
    import geonamescache as _atlas_gc
    _gc = _atlas_gc.GeonamesCache()
    ATLAS_CITIES.update(v["name"].strip().casefold() for v in _gc.get_cities().values() if v.get("name"))
except Exception:
    pass

def _atlas_norm(value):
    return re.sub(r"[^a-z]", "", value.casefold())

ATLAS_COUNTRY_NORMALIZED = {_atlas_norm(x) for x in ATLAS_COUNTRIES}
ATLAS_CITY_NORMALIZED = {_atlas_norm(x) for x in ATLAS_CITIES}
ATLAS_ALIASES = {
    "usa": "unitedstates", "us": "unitedstates", "uk": "unitedkingdom",
    "uae": "unitedarabemirates", "nz": "newzealand", "newyorkcity": "newyork",
    "aucklandcity": "auckland", "bombay": "mumbai", "madras": "chennai",
    "calcutta": "kolkata", "bangalore": "bengaluru", "czechrepublic": "czechia",
    "ivorycoast": "cotedivoire", "capeverde": "caboverde", "swaziland": "eswatini",
    "burma": "myanmar", "easttimor": "timorleste", "vatican": "vaticancity",
    "republicofcongo": "congo", "drcongo": "democraticrepublicofthecongo",
    "uae": "unitedarabemirates", "micronesia": "micronesia",
    "yorkshire": "yorkshire", "westyorkshire": "westyorkshire",
    "southyorkshire": "southyorkshire", "northyorkshire": "northyorkshire",
    "eastridingofyorkshire": "eastridingofyorkshire", "gqeberha": "gqeberha",
    "portelizabeth": "gqeberha", "tshwane": "tshwane", "pretoria": "pretoria",
    "nelspruit": "mbombela", "mbombela": "mbombela", "newcastleuponTyne".casefold(): "newcastleupontyne"
}
ATLAS_CITY_NORMALIZED.update(_atlas_norm(x) for x in ("bengaluru", "christchurch", "hamilton", "rotorua"))

def _atlas_location(value):
    name = value.strip().casefold()
    normalized = _atlas_norm(name)
    # Reject short fragments and generic non-location answers.
    if len(normalized) < 3 or normalized in {"alpha"}:
        return False
    normalized = ATLAS_ALIASES.get(normalized, normalized)
    return normalized in ATLAS_COUNTRY_NORMALIZED or normalized in ATLAS_CITY_NORMALIZED

def _atlas_last_letter(value):
    letters = re.findall(r"[a-z]", value.casefold())
    return letters[-1] if letters else ""

def _atlas_mention(state, user_id):
    display = state.get("names", {}).get(user_id) or "Player"
    return f'<a href="tg://user?id={user_id}">{html.escape(display)}</a>'

async def _atlas_turn_timeout(app, chat_id, player_id, turn_token):
    # Keep the turn alive for 30 seconds; reminders are guarded by a per-turn token
    # so a late task cannot message a player after their answer was accepted.
    for delay, remaining in ((15, 15), (10, 5)):
        await asyncio.sleep(delay)
        state = app.bot_data.setdefault("atlas_games", {}).get(chat_id)
        if not state or state.get("ended") or state.get("turn_token") != turn_token:
            return
        if not state.get("players") or state["players"][state["turn"]] != player_id:
            return
        await app.bot.send_message(
            chat_id,
            f"⏰ {_atlas_mention(state, player_id)} — {remaining} seconds left! Submit your location now.",
            parse_mode="HTML")
    await asyncio.sleep(5)
    state = app.bot_data.setdefault("atlas_games", {}).get(chat_id)
    if not state or state.get("ended") or state.get("turn_token") != turn_token:
        return
    if not state.get("players") or state["players"][state["turn"]] != player_id:
        return
    player = state["players"][state["turn"]]
    state["lives"][player] -= 1
    await app.bot.send_message(chat_id,
        f"⏰ {_atlas_mention(state, player)} ran out of time and lost 1 ❤️.\n"
        f"❤️ Lives remaining: {state['lives'][player]}",
        parse_mode="HTML")
    eliminated = state["lives"][player] <= 0
    if eliminated:
        state["players"].remove(player)
        await app.bot.send_message(chat_id, f"💀 {_atlas_mention(state, player)} eliminated. {len(state['players'])} player(s) remain.", parse_mode="HTML")
    if len(state["players"]) <= 1:
        await _atlas_finish(app, chat_id)
        return
    state["turn"] %= len(state["players"])
    if not eliminated:
        state["turn"] = (state["turn"] + 1) % len(state["players"])
    await _atlas_prompt(app, chat_id)

async def _atlas_prompt(app, chat_id):
    state = app.bot_data["atlas_games"].get(chat_id)
    if not state or state.get("ended") or not state.get("players"): return
    state["turn"] %= len(state["players"])
    player = state["players"][state["turn"]]
    state["turn_token"] = random.random()
    state["turn_started"] = time.time()
    await app.bot.send_message(chat_id,
        f"🌍 <b>ATLAS WORLD</b>\n"
        f"➡️ Next location must start with: <b>{html.escape(state['next_letter'].upper())}</b>\n"
        f"👤 Current turn: {_atlas_mention(state, player)}\n"
        f"❤️ Lives: {state['lives'][player]}\n⏱️ You have 30 seconds.",
        parse_mode="HTML")
    asyncio.create_task(_atlas_turn_timeout(app, chat_id, player, state["turn_token"]))

async def require_bot_started_for_game(update, context):
    """Require a user to open the bot in private before joining a DM-dependent game."""
    user = update.effective_user
    if not user:
        return False
    with connect() as con:
        started = con.execute("SELECT 1 FROM dm_users WHERE user_id=?", (user.id,)).fetchone()
    if started:
        return True
    username = context.bot.username or (await context.bot.get_me()).username
    link = f"https://t.me/{username}?start=game"
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Start Bot", url=link)]])
    await update.effective_message.reply_text(
        "To join the game, Start The Bot First.", reply_markup=keyboard
    )
    return False


async def _atlas_finish(app, chat_id):
    state = app.bot_data.setdefault("atlas_games", {}).pop(chat_id, None)
    if not state: return
    state["ended"] = True
    winner = state["players"][0] if state["players"] else None
    duration = max(0, int(time.time() - state["started_at"]))
    tag = _atlas_mention(state, winner) if winner else "No winner"
    await app.bot.send_message(chat_id,
        f"🏆 <b>ATLAS WORLD OVER!</b>\n\nWinner - {tag}\n\n⏱️ Game length: {duration//60}m {duration%60}s",
        parse_mode="HTML")

async def atlas(update, context):
    chat = update.effective_chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.effective_message.reply_text("🌍 Start ATLAS WORLD in a group.")
        return
    games = context.application.bot_data.setdefault("atlas_games", {})
    if chat.id in games:
        await update.effective_message.reply_text("⚠️ An ATLAS WORLD match is already active here.")
        return
    games[chat.id] = {"host": update.effective_user.id, "players": [update.effective_user.id],
                      "lives": {update.effective_user.id: 2}, "names": {update.effective_user.id: update.effective_user.full_name}, "used": set(),
                      "turn": 0, "next_letter": "", "started_at": time.time(), "lobby": True}
    await update.effective_message.reply_text(
        "🌍 <b>ATLAS WORLD lobby opened!</b>\n👥 2–10 players • ❤️ 2 lives each • ⏱️ 30 seconds per turn\n"
        "Join with /joinatlas. Host starts with /startatlas.",
        parse_mode="HTML")

async def joinatlas(update, context):
    if not await require_bot_started_for_game(update, context):
        return
    games = context.application.bot_data.setdefault("atlas_games", {})
    state = games.get(update.effective_chat.id)
    if not state or not state.get("lobby"):
        await update.effective_message.reply_text("There is no open ATLAS WORLD lobby.")
        return
    uid = update.effective_user.id
    if uid in state["players"]:
        await update.effective_message.reply_text("You are already in the lobby.")
    elif len(state["players"]) >= 10:
        await update.effective_message.reply_text("The lobby is full (10 players maximum).")
    else:
        state["players"].append(uid); state["lives"][uid] = 2
        state.setdefault("names", {})[uid] = update.effective_user.full_name
        await update.effective_message.reply_text(f"✅ Joined ATLAS WORLD! Players: {len(state['players'])}/10")

async def startatlas(update, context):
    games = context.application.bot_data.setdefault("atlas_games", {})
    state = games.get(update.effective_chat.id)
    if not state or not state.get("lobby"):
        await update.effective_message.reply_text("There is no open ATLAS WORLD lobby.")
        return
    if update.effective_user.id != state["host"]:
        await update.effective_message.reply_text("Only the host can start this match.")
        return
    if len(state["players"]) < 2:
        await update.effective_message.reply_text("At least 2 players are required.")
        return
    state["lobby"] = False
    state["started_at"] = time.time()
    first = random.choice(sorted(ATLAS_COUNTRIES | ATLAS_CITIES))
    state["used"].add(first)
    state["next_letter"] = _atlas_last_letter(first)
    await update.effective_message.reply_text(f"🎲 Starting location: <b>{html.escape(first.title())}</b>",
                                              parse_mode="HTML")
    await _atlas_prompt(context.application, update.effective_chat.id)

async def atlas_text_handler(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not user or not chat or not msg.text or msg.text.startswith("/"):
        return False
    state = context.application.bot_data.setdefault("atlas_games", {}).get(chat.id)
    if not state or state.get("lobby") or state.get("ended"):
        return False
    if not state["players"]: return False
    current = state["players"][state["turn"]]
    if user.id != current: return False
    answer = msg.text.strip().casefold()
    if not _atlas_location(answer):
        await msg.reply_text("❌ Not a valid location! Please enter a valid country or city name.")
        return True
    canonical = ATLAS_ALIASES.get(_atlas_norm(answer), _atlas_norm(answer))
    used_normalized = {_atlas_norm(x) for x in state["used"]}
    if canonical in used_normalized:
        await msg.reply_text("🔁 This location has already been used. Please name a different location.")
        return True
    if not _atlas_norm(answer) or _atlas_norm(answer)[0] != state["next_letter"]:
        await msg.reply_text(f"🔤 Your location must start with <b>{state['next_letter'].upper()}</b>. Try again!",
                             parse_mode="HTML")
        return True
    state["used"].add(answer)
    state["next_letter"] = _atlas_last_letter(answer)
    state["turn"] = (state["turn"] + 1) % len(state["players"])
    await msg.reply_text(f"✅ <b>{html.escape(answer.title())}</b> accepted! Next letter: <b>{state['next_letter'].upper()}</b>",
                         parse_mode="HTML")
    await _atlas_prompt(context.application, chat.id)
    return True


# ------------------------------- GUESS THE IMPOSTER -------------------------------

IMPOSTER_WORDS = {
    "Food": ["Pizza","Sushi","Pancakes","Burger","Mango","Chocolate","Pasta","Tacos"],
    "Animals": ["Elephant","Dolphin","Penguin","Tiger","Giraffe","Koala","Eagle","Octopus"],
    "Places": ["Airport","Museum","Beach","Library","Hospital","Castle","School","Stadium"],
    "Objects": ["Umbrella","Backpack","Camera","Bicycle","Headphones","Compass","Lantern","Mirror"],
    "Sports": ["Cricket","Football","Tennis","Basketball","Badminton","Hockey","Volleyball","Rugby"]
}

async def imposter(update, context):
    chat=update.effective_chat
    if chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP):
        await update.effective_message.reply_text("🎭 Start this game in a group.")
        return
    games=context.application.bot_data.setdefault("imposter_games",{})
    if chat.id in games:
        await update.effective_message.reply_text("A Guess the Imposter lobby or match is already active.")
        return
    games[chat.id]={"host":update.effective_user.id,"players":[update.effective_user.id],
                    "lobby":True,"started":False}
    await update.effective_message.reply_text(
        "🎭 <b>GUESS THE IMPOSTER</b>\n👥 3–10 players\nJoin with /joinimposter. The host starts with /startimposter.\n"
        "Crew receive a secret word by DM; the imposter receives only a category hint.",
        parse_mode="HTML")

async def joinimposter(update, context):
    if not await require_bot_started_for_game(update, context):
        return
    state=context.application.bot_data.setdefault("imposter_games",{}).get(update.effective_chat.id)
    if not state or not state.get("lobby"):
        await update.effective_message.reply_text("There is no open Imposter lobby.")
        return
    uid=update.effective_user.id
    if uid in state["players"]:
        await update.effective_message.reply_text("You are already in the lobby."); return
    if len(state["players"])>=10:
        await update.effective_message.reply_text("The lobby is full."); return
    state["players"].append(uid)
    await update.effective_message.reply_text(f"✅ Joined! Players: {len(state['players'])}/10")

async def startimposter(update, context):
    chat_id=update.effective_chat.id
    games=context.application.bot_data.setdefault("imposter_games",{})
    state=games.get(chat_id)
    if not state or not state.get("lobby"):
        await update.effective_message.reply_text("There is no open Imposter lobby."); return
    if update.effective_user.id!=state["host"]:
        await update.effective_message.reply_text("Only the host can start the game."); return
    if len(state["players"])<3:
        await update.effective_message.reply_text("At least 3 players are required."); return
    state["lobby"]=False; state["started"]=True
    state["category"]=random.choice(list(IMPOSTER_WORDS))
    state["word"]=random.choice(IMPOSTER_WORDS[state["category"]])
    count=2 if len(state["players"])>=8 else 1
    state["imposters"]=set(random.sample(state["players"],count))
    state["alive"]=list(state["players"])
    state["round"]=1; state["clues"]={}; state["clue_index"]=0
    random.shuffle(state["alive"])
    for uid in state["players"]:
        try:
            if uid in state["imposters"]:
                await context.bot.send_message(uid, f"🧩 Category hint: <b>{html.escape(state['category'])}</b>",
                                               parse_mode="HTML")
            else:
                await context.bot.send_message(uid, f"🔐 Secret word: <b>{html.escape(state['word'])}</b>",
                                               parse_mode="HTML")
        except TelegramError:
            state["alive"].remove(uid)
            await update.effective_message.reply_text("⚠️ A player could not receive a private message and has been removed.")
    if len(state["alive"])<3:
        games.pop(chat_id,None)
        await update.effective_message.reply_text("❌ Not enough players could receive their private clue. Please start again.")
        return
    state["clue_order"]=list(state["alive"])
    await context.bot.send_message(chat_id,
        "🎭 <b>Round 1 of 3 — Clue time!</b>\nPlayers, give one related word using /clue WORD.\n"
        "Do not say the secret word. Each player gets one clue per round.",
        parse_mode="HTML")

async def clue_command(update, context):
    chat_id=update.effective_chat.id
    state=context.application.bot_data.setdefault("imposter_games",{}).get(chat_id)
    if not state or not state.get("started") or state.get("phase","clue")!="clue":
        await update.effective_message.reply_text("There is no active clue round."); return
    uid=update.effective_user.id
    if uid not in state["alive"] or uid in state["clues"]:
        await update.effective_message.reply_text("You have already given a clue or are not in the game."); return
    if not context.args:
        await update.effective_message.reply_text("Usage: /clue WORD"); return
    clue=" ".join(context.args).strip()
    if len(clue)>40 or len(clue.split())>3 or clue.casefold()==state["word"].casefold():
        await update.effective_message.reply_text("❌ Please send one short related word, not the secret word."); return
    state["clues"][uid]=clue
    await update.effective_message.reply_text("✅ Clue recorded.")
    await context.bot.send_message(chat_id, f"💬 Player {len(state['clues'])}/{len(state['alive'])} has submitted a clue.")
    if len(state["clues"])==len(state["alive"]):
        await _imposter_end_clues(context,chat_id)

async def _imposter_end_clues(context,chat_id):
    state=context.application.bot_data["imposter_games"][chat_id]
    lines=[f"• <a href=\"tg://user?id={uid}\">Player</a>: {html.escape(clue)}"
           for uid,clue in state["clues"].items()]
    await context.bot.send_message(chat_id,"🗣️ <b>Clues</b>\n"+"\n".join(lines),parse_mode="HTML")
    if state["round"]<3:
        state["round"]+=1; state["clues"]={}
        await context.bot.send_message(chat_id,f"🔄 <b>Round {state['round']} of 3</b>\nSubmit your next clue with /clue WORD.")
    else:
        await _imposter_begin_vote(context,chat_id)

async def _imposter_begin_vote(context,chat_id,tied=None):
    state=context.application.bot_data["imposter_games"][chat_id]
    state["phase"]="vote"; state["votes"]={}
    candidates=tied or state["alive"]
    state["vote_candidates"] = list(candidates)
    rows=[]
    for uid in candidates:
        try:
            member = await context.bot.get_chat_member(chat_id, uid)
            display_name = member.user.full_name or str(uid)
        except TelegramError:
            display_name = str(uid)
        rows.append([InlineKeyboardButton(display_name[:60],callback_data=f"impvote:{chat_id}:{uid}")])
    await context.bot.send_message(chat_id,"🗳️ <b>Final vote!</b>\nEach active player can cast one vote.",
                                   parse_mode="HTML",reply_markup=InlineKeyboardMarkup(rows))

async def imposter_vote_callback(update,context):
    q=update.callback_query
    try:
        _,chat_s,target_s=q.data.split(":")
        chat_id,target=int(chat_s),int(target_s)
    except Exception:
        await q.answer("Invalid vote.",show_alert=True); return
    state=context.application.bot_data.setdefault("imposter_games",{}).get(chat_id)
    if not state or state.get("phase")!="vote":
        await q.answer("This vote has ended.",show_alert=True); return
    voter=q.from_user.id
    if voter not in state["alive"] or voter in state["votes"] or target not in state.get("vote_candidates", state["alive"]):
        await q.answer("You cannot cast this vote.",show_alert=True); return
    state["votes"][voter]=target
    await q.answer("Vote recorded.")
    try:
        voter_member = await context.bot.get_chat_member(chat_id, voter)
        voter_name = voter_member.user.full_name or "Player"
    except TelegramError:
        voter_name = "Player"
    try:
        target_member = await context.bot.get_chat_member(chat_id, target)
        target_name = target_member.user.full_name or "Player"
    except TelegramError:
        target_name = "Player"
    voter_tag = f'<a href="tg://user?id={voter}">{html.escape(voter_name)}</a>'
    target_tag = f'<a href="tg://user?id={target}">{html.escape(target_name)}</a>'
    await context.bot.send_message(chat_id, f"🗳️ {voter_tag} voted for {target_tag}.", parse_mode="HTML")
    if len(state["votes"])==len(state["alive"]):
        counts={}
        for v in state["votes"].values(): counts[v]=counts.get(v,0)+1
        highest=max(counts.values())
        top=[uid for uid,n in counts.items() if n==highest]
        if len(top)>1:
            await context.bot.send_message(chat_id,"⚖️ The vote is tied. Please revote among the tied players.")
            await _imposter_begin_vote(context,chat_id,top)
            return
        eliminated=top[0]
        was_imposter=eliminated in state["imposters"]
        state["alive"].remove(eliminated)
        state["imposters"].discard(eliminated)
        label="is an IMPOSTER!" if was_imposter else "isn't an IMPOSTER!"
        icon="🎭" if was_imposter else "👤"
        try:
            eliminated_member = await context.bot.get_chat_member(chat_id, eliminated)
            eliminated_name = eliminated_member.user.full_name or "Player"
        except TelegramError:
            eliminated_name = "Player"
        eliminated_tag = f'<a href="tg://user?id={eliminated}">{html.escape(eliminated_name)}</a>'
        await context.bot.send_message(chat_id,f"{icon} {eliminated_tag} {label}", parse_mode="HTML")
        if was_imposter:
            state["phase"]="final_guess"
            state["final_guesser"]=eliminated
            try:
                await context.bot.send_message(eliminated,
                    f"🎯 One final chance: guess the secret word with /guessword WORD.")
            except TelegramError:
                await context.bot.send_message(chat_id,"The eliminated player could not receive the final guess prompt.")
                await _imposter_check_winner(context,chat_id)
        else:
            await _imposter_check_winner(context,chat_id)
            if chat_id in context.application.bot_data.get("imposter_games", {}):
                state["round"] = 1
                state["clues"] = {}
                state["phase"] = "clue"
                await context.bot.send_message(chat_id,
                    "🔄 A player has been eliminated. Start a new set of 3 clue rounds with /clue WORD.")

async def guessword_command(update,context):
    chat_id=update.effective_chat.id
    state=context.application.bot_data.setdefault("imposter_games",{}).get(chat_id)
    if not state or state.get("phase")!="final_guess" or update.effective_user.id!=state.get("final_guesser"):
        await update.effective_message.reply_text("You do not have a final guess right now."); return
    guess=" ".join(context.args).strip()
    if not guess:
        await update.effective_message.reply_text("Usage: /guessword WORD"); return
    if guess.casefold()==state["word"].casefold():
        await context.bot.send_message(chat_id,"🏆 The imposter guessed the secret word! Imposters win.")
        context.application.bot_data["imposter_games"].pop(chat_id,None)
    else:
        await context.bot.send_message(chat_id,"❌ Incorrect final guess. The imposter is out.")
        await _imposter_check_winner(context,chat_id)
        state=context.application.bot_data.get("imposter_games",{}).get(chat_id)
        if state:
            state["round"] = 1
            state["clues"] = {}
            state["phase"] = "clue"
            await context.bot.send_message(chat_id,"🔄 The remaining players begin another set of 3 clue rounds. Use /clue WORD.")

async def _imposter_check_winner(context,chat_id):
    state=context.application.bot_data["imposter_games"].get(chat_id)
    if not state:return
    if not state["imposters"]:
        await context.bot.send_message(chat_id,"🏆 All imposters have been found. Crew wins!")
        context.application.bot_data["imposter_games"].pop(chat_id,None)
    elif len(state["imposters"])>=len(state["alive"])-len(state["imposters"]):
        await context.bot.send_message(chat_id,"🏆 Imposters have taken over. Imposters win!")
        context.application.bot_data["imposter_games"].pop(chat_id,None)

async def game_text_router(update,context):
    # ATLAS answers are handled before ordinary group filters.
    consumed = await atlas_text_handler(update,context)
    if consumed:
        raise ApplicationHandlerStop


# ------------------------------- ERROR HANDLER -------------------------------

async def error_handler(update, context):
    LOG.exception("Unhandled bot error", exc_info=context.error)


async def prefix_command_handler(update, context):
    # Atlas must inspect ordinary text before this catch-all text handler returns.
    if await atlas_text_handler(update, context):
        raise ApplicationHandlerStop
    msg = update.effective_message
    if update.effective_user and is_globally_banned(update.effective_user.id):
        return
    raw = (msg.text or "").strip()
    match = re.match(r"^[.!]([A-Za-z_]+)(?:\s+(.*))?$", raw, re.S)
    if not match:
        return
    name = match.group(1).lower()
    arg_text = (match.group(2) or "").strip()
    aliases = {
        "promote": promote, "demote": demote, "demote_all": demote_all,
        "title": set_title, "warn": warn, "warns": warnings, "warnings": warnings,
        "unwarn": unwarn, "mute": mute, "dmute": dmute, "smute": smute,
        "unmute": unmute, "tmute": tmute, "ban": ban, "dban": dban, "sban": sban,
        "unban": unban, "kick": kick, "skick": skick, "pin": pin,
        "unpin": unpin, "d": delete_message_command,
        "fullpowerpromote": fullpowerpromote,
        "withoutrightspromote": without_rights_promote,
        "id": id_command,
    }
    callback = aliases.get(name)
    if not callback:
        return
    if not await check_command_spam(update, context):
        return
    context.args = arg_text.split() if arg_text else []
    if await protect_group_admin_target(update, context, name):
        return
    if not await check_command_right(update, context, name):
        return
    await callback(update, context)


# ------------------------------- REGISTRATION -------------------------------

COMMANDS = {
    "start": start, "help": help_command, "id": id_command, "off": off_command, "on": on_command,
    "play": play_music, "vplay": vplay_music, "playforce": playforce_music,
    "pause": pause_music, "resume": resume_music, "skip": skip_music, "end": end_music,
    "queue": queue_music, "volume": volume_music, "seek": seek_music,
    "shuffle": shuffle_music, "clear": clear_music, "remove": remove_music,
    "playnext": playnext_music, "autoplay": autoplay_music, "playlist": playlist_music,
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
    "promote": promote, "demote": demote, "demote_all": demote_all,
    "title": set_title, "fullpowerpromote": fullpowerpromote,
    "withoutrightspromote": without_rights_promote,
    "adminlist": adminlist, "admincache": admincache,
    "anonadmin": anonadmin, "adminerror": adminerror,
    "afk": afk_command,
    "dice": dice, "kill": kill, "revive": revive, "rob": rob, "tax": tax,
    "bal": bal, "protect": protect, "protection": protection,
    "killtop": killtop, "allhistory": allhistory,
    "ban": ban, "kick": kick, "mute": mute, "tmute": tmute, "unmute": unmute,
    "unban": unban, "warn": warn, "warns": warnings,
    "warnings": warnings, "unwarn": unwarn, "dmute": dmute,
    "smute": smute, "dban": dban, "sban": sban, "skick": skick,
    "d": delete_message_command,
    "waifu": waifu,
    "marry": marry, "divorce": divorce, "marriages": marriages,
    "addcoins": addcoins,
    "font": font_command, "voice": voice_command,
    "admins": admins_command, "report": report_command,
    "owner": owner_command,
    "kiss": lambda u, c: social_action(u, c, "kiss"),
    "hug": lambda u, c: social_action(u, c, "hug"),
    "slap": lambda u, c: social_action(u, c, "slap"),
    "punch": lambda u, c: social_action(u, c, "punch"),
    "bite": lambda u, c: social_action(u, c, "bite"),
    "murder": lambda u, c: social_action(u, c, "murder"),
    "love": lambda u, c: social_action(u, c, "love"),
    "crush": lambda u, c: social_action(u, c, "crush"),
    "look": lambda u, c: social_action(u, c, "look"),
    "brain": lambda u, c: social_action(u, c, "brain"),
    "stupid_meter": lambda u, c: social_action(u, c, "stupid_meter"),
    "kickk": lambda u, c: social_action(u, c, "kickk"),
    "pat": lambda u, c: social_action(u, c, "pat"),
    "setmedia": setmedia_command, "addmedia": setmedia_command, "deletemedia": deletemedia_command, "medialists": medialists_command, "ping": ping_command,
    "locktypes": locktypes, "lock": lock_command, "unlock": unlock_command, "locks": locks_command,
    "welcome": welcome_cmd, "goodbye": goodbye_cmd, "setwelcome": setwelcome_cmd,
    "resetwelcome": resetwelcome_cmd, "setgoodbye": setgoodbye_cmd,
    "resetgoodbye": resetgoodbye_cmd, "cleanwelcome": cleanwelcome_cmd,
    "cstickrmv": cstickrmv_cmd, "gstickrmv": gstickrmv_cmd, "g": guess_command,
    "makda": makda_command, "rmmakda": rmmakda_command, "makdalist": makdalist_command,
    "malkin": makda_command, "rmmalkin": rmmakda_command, "malkinlist": makdalist_command,
    "setgeventmedia": setgeventmedia,
    "makdausers": makdalist_command, "banuser": global_banuser_command, "banlist": global_banlist_command,
     "unbanuser": global_unbanuser_command, "broadcast": broadcast_command, "truth": truth_command, "dare": dare_command,
    "atlas": atlas, "joinatlas": joinatlas, "startatlas": startatlas, "endgame": endgame_command,
    "imposter": imposter, "joinimposter": joinimposter, "startimposter": startimposter,
    "clue": clue_command, "guessword": guessword_command,
}


def main():
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    setup_db()

    app = Application.builder().token(TOKEN).post_init(post_init).post_shutdown(music_shutdown).build()

    for name, callback in COMMANDS.items():
        async def guarded(update, context, _callback=callback, _name=name):
            if update.effective_user and is_globally_banned(update.effective_user.id):
                return
            await track_user(update, context)
            if not await check_command_spam(update, context):
                return
            if await protect_group_admin_target(update, context, _name):
                return
            if not await check_command_right(update, context, _name):
                return
            await _callback(update, context)
        app.add_handler(CommandHandler(name, guarded))

    app.add_handler(MessageHandler(filters.ALL, global_off_gate), group=-3)
    app.add_handler(ChatMemberHandler(bot_membership_update, ChatMemberHandler.MY_CHAT_MEMBER), group=-2)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.ALL, afk_message_handler), group=-2)
    app.add_handler(MessageHandler(filters.ALL, enforce_locks_handler), group=-1)

    app.add_handler(CallbackQueryHandler(help_callback, pattern=r"^help:"), group=0)
    app.add_handler(CallbackQueryHandler(music_callback, pattern=r"^music:"), group=0)
    app.add_handler(CallbackQueryHandler(font_callback, pattern=r"^font:"), group=0)
    app.add_handler(CallbackQueryHandler(imposter_vote_callback, pattern=r"^impvote:"), group=0)
    app.add_handler(CallbackQueryHandler(marriage_proposal_callback, pattern=r"^marry_(?:yes|no):"), group=0)
    app.add_handler(CallbackQueryHandler(kiss_consent_callback, pattern=r"^kiss_(?:yes|no):"), group=0)
    app.add_handler(CallbackQueryHandler(lock_callback, pattern=r"^lock(?:toggle|page):"), group=0)
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS | filters.StatusUpdate.LEFT_CHAT_MEMBER, greeting_member_update), group=0)
    app.add_handler(MessageHandler(filters.Sticker.ALL | filters.ANIMATION, sticker_remover), group=0)
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, prefix_command_handler),
        group=0
    )
    app.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND, game_text_router),
        group=0
    )
    app.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND, process_message),
        group=1
    )

    app.add_error_handler(error_handler)

    LOG.info("Bot polling started")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
