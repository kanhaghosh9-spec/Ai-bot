
import logging
import random

from telegram import Update, ChatPermissions
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from config import BOT_TOKEN, OWNER_ID
import database as db

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


# ---------- GENERAL ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.effective_user.first_name
    await update.message.reply_text(
        f"Hello {name}! 👋\nUse /help to see my commands."
    )


async def help_command(update: Update, context):
    await update.message.reply_text(
        "❤️ WAIFU & MARRIAGE\n"
        "/waifu - Today's Waifu\n"
        "/marriage - Marry today's Waifu\n"
        "/divorce - End marriage\n"
        "/couple - Show couple\n"
        "/mycouple - Show your marriage\n\n"
        "🛡 MODERATION (reply, ID or known username)\n"
        "/ban /unban /kick\n"
        "/mute /unmute /warn /warnings\n\n"
        "⚙️ OTHER\n"
        "/id /ping"
    )


async def ping(update, context):
    await update.message.reply_text("Online! ✅")


async def id_command(update, context):
    await update.message.reply_text(
        f"Your ID: {update.effective_user.id}\n"
        f"Chat ID: {update.effective_chat.id}"
    )


async def track_user(update, context):
    user = update.effective_user
    chat = update.effective_chat

    if user and chat and chat.type in ("group", "supergroup"):
        db.save_member(chat.id, user)


# ---------- PERMISSIONS ----------

async def owner_check(update):
    user = update.effective_user
    if user and user.id == OWNER_ID:
        return True

    await update.message.reply_text("⛔ Bot Owner only.")
    return False


async def get_target(update, context):
    message = update.message
    chat_id = update.effective_chat.id

    if message.reply_to_message:
        return message.reply_to_message.from_user.id

    if not context.args:
        await message.reply_text(
            "Reply to a user or use a user ID / known @username."
        )
        return None

    target = context.args[0]

    if target.startswith("@"):
        user_id = db.find_member(chat_id, target)
        if not user_id:
            await message.reply_text(
                "Username not found. The user must send a message "
                "in this group first."
            )
        return user_id

    if target.isdigit():
        return int(target)

    await message.reply_text("Invalid target.")
    return None


# ---------- MODERATION ----------

async def ban(update, context):
    if not await owner_check(update):
        return
    uid = await get_target(update, context)
    if uid is None:
        return

    await context.bot.ban_chat_member(update.effective_chat.id, uid)
    await update.message.reply_text("🚫 User banned.")


async def unban(update, context):
    if not await owner_check(update):
        return
    uid = await get_target(update, context)
    if uid is None:
        return

    await context.bot.unban_chat_member(
        update.effective_chat.id, uid, only_if_banned=True
    )
    await update.message.reply_text("✅ User unbanned.")


async def kick(update, context):
    if not await owner_check(update):
        return
    uid = await get_target(update, context)
    if uid is None:
        return

    chat_id = update.effective_chat.id
    await context.bot.ban_chat_member(chat_id, uid)
    await context.bot.unban_chat_member(chat_id, uid)
    await update.message.reply_text("👢 User removed.")


async def mute(update, context):
    if not await owner_check(update):
        return
    uid = await get_target(update, context)
    if uid is None:
        return

    await context.bot.restrict_chat_member(
        update.effective_chat.id,
        uid,
        permissions=ChatPermissions.no_permissions(),
    )
    await update.message.reply_text("🔇 User muted.")


async def unmute(update, context):
    if not await owner_check(update):
        return
    uid = await get_target(update, context)
    if uid is None:
        return

    await context.bot.restrict_chat_member(
        update.effective_chat.id,
        uid,
        permissions=ChatPermissions.all_permissions(),
    )
    await update.message.reply_text("🔊 User unmuted.")


async def warn(update, context):
    if not await owner_check(update):
        return
    uid = await get_target(update, context)
    if uid is None:
        return

    count = db.add_warning(update.effective_chat.id, uid)
    await update.message.reply_text(f"⚠️ Warning added. Total: {count}")


async def warnings(update, context):
    uid = await get_target(update, context)
    if uid is None:
        return

    # Warning count lookup
    import sqlite3
    with sqlite3.connect(db.DB_NAME) as con:
        row = con.execute(
            "SELECT count FROM warnings WHERE chat_id=? AND user_id=?",
            (update.effective_chat.id, uid)
        ).fetchone()

    await update.message.reply_text(
        f"⚠️ Warnings: {row[0] if row else 0}"
    )


# ---------- WAIFU ----------

async def waifu(update, context):
    chat_id = update.effective_chat.id
    user = update.effective_user

    if update.effective_chat.type not in ("group", "supergroup"):
        await update.message.reply_text("Use /waifu in a group.")
        return

    db.save_member(chat_id, user)

    married = db.get_married_ids(chat_id)
    existing = db.get_daily_pair(chat_id, user.id)

    if existing:
        partner_id = existing
    else:
        members = db.get_members(chat_id)
        candidates = [
            m["user_id"] for m in members
            if m["user_id"] != user.id
            and m["user_id"] not in married
        ]

        if not candidates:
            await update.message.reply_text(
                "Not enough eligible members yet. Ask more members to chat!"
            )
            return

        partner_id = random.choice(candidates)
        db.save_daily_pair(chat_id, user.id, partner_id)

    bond = random.randint(50, 100)

    try:
        photos = await context.bot.get_user_profile_photos(
            partner_id, limit=1
        )
        caption = (
            f"💗 Today's Waifu!\n"
            f"Bond: {bond}%\n"
            f"User ID: <code>{partner_id}</code>"
        )

        if photos.total_count:
            await update.message.reply_photo(
                photos.photos[0][-1].file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.message.reply_text(
                caption, parse_mode=ParseMode.HTML
            )
    except Exception:
        await update.message.reply_text(
            f"💗 Today's Waifu!\n"
            f"Bond: {bond}%\n"
            f"User ID: {partner_id}"
        )


# ---------- MARRIAGE ----------

async def marriage(update, context):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id

    if update.effective_chat.type not in ("group", "supergroup"):
        await update.message.reply_text("Use /marriage in a group.")
        return

    if db.get_marriage(chat_id, user_id):
        await update.message.reply_text("You are already married! ❤️")
        return

    partner_id = db.get_daily_pair(chat_id, user_id)

    if not partner_id:
        await update.message.reply_text(
            "Use /waifu first to get today's Waifu!"
        )
        return

    if db.get_marriage(chat_id, partner_id):
        await update.message.reply_text(
            "This member is already married."
        )
        return

    try:
        db.create_marriage(chat_id, user_id, partner_id)
    except Exception:
        await update.message.reply_text(
            "Marriage could not be saved. One of you may already be married."
        )
        return

    await update.message.reply_text(
        f"💍 Congratulations!\n"
        f"User {user_id} ❤️ User {partner_id}\n"
        f"You are now married!"
    )


async def divorce(update, context):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id

    marriage = db.get_marriage(chat_id, user_id)
    if not marriage:
        await update.message.reply_text("You are not married.")
        return

    db.end_marriage(chat_id, user_id)
    await update.message.reply_text(
        "💔 Marriage ended. Both members are free again."
    )


async def couple(update, context):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id

    marriage = db.get_marriage(chat_id, user_id)
    if not marriage:
        await update.message.reply_text("You are not married yet.")
        return

    partner_id = (
        marriage["user2"]
        if marriage["user1"] == user_id
        else marriage["user1"]
    )

    await update.message.reply_text(
        f"💞 Couple Details\n\n"
        f"Partner ID: {partner_id}\n"
        f"Your marriage is active!"
    )


async def mycouple(update, context):
    await couple(update, context)


# ---------- STARTUP ----------

def main():
    db.init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    # Track members before command handlers
    app.add_handler(
        MessageHandler(filters.ALL, track_user),
        group=-1
    )

    handlers = [
        ("start", start),
        ("help", help_command),
        ("ping", ping),
        ("id", id_command),
        ("ban", ban),
        ("unban", unban),
        ("kick", kick),
        ("mute", mute),
        ("unmute", unmute),
        ("warn", warn),
        ("warnings", warnings),
        ("waifu", waifu),
        ("marriage", marriage),
        ("divorce", divorce),
        ("couple", couple),
        ("mycouple", mycouple),
    ]

    for name, callback in handlers:
        app.add_handler(CommandHandler(name, callback))

    log.info("Bot starting...")
    app.run_polling()


if __name__ == "__main__":
    main()
