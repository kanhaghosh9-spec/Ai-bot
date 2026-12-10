import logging

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from config import BOT_TOKEN, OWNER_ID
from database import (
    init_db,
    get_setting,
    set_setting,
    reset_setting,
    add_warning,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

DEFAULT_START = (
    "Hello {user}! 👋\n\n"
    "I'm your group management bot. Use /help to see my commands."
)


def is_owner(user_id):
    return user_id == OWNER_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = get_setting("start_message", DEFAULT_START)

    try:
        await update.message.reply_text(
            message.format(user=user.mention_html()),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        await update.message.reply_text(
            "Hello! 👋 Use /help to see my commands."
        )


async def help_command(update: Update, context):
    text = """
<b>Bot Commands</b>

/start - Start the bot
/help - Show help
/id - Show your ID
/ping - Check bot status

<b>Owner Commands</b>
/setstartmassage - Set start message
/resetstartmassage - Reset start message
/setplaytext - Save music playing text
/resetplaytext - Reset playing text
/setstreamtext - Save streaming text
/resetstreamtext - Reset streaming text
/setplaysticker - Save music sticker
/resetplaysticker - Reset music sticker

<b>Group Moderation</b>
/ban - Ban replied user
/unban USER_ID - Unban a user
/kick - Kick replied user
/mute - Mute replied user
/unmute - Unmute replied user
/warn - Warn replied user
"""
    await update.message.reply_text(text, parse_mode="HTML")


async def id_command(update: Update, context):
    user = update.effective_user
    chat = update.effective_chat

    await update.message.reply_text(
        f"Your ID: <code>{user.id}</code>\n"
        f"Chat ID: <code>{chat.id}</code>",
        parse_mode=ParseMode.HTML,
    )


async def ping(update: Update, context):
    await update.message.reply_text("I'm alive! ✅")


async def owner_check(update):
    user = update.effective_user

    if not user or not is_owner(user.id):
        await update.message.reply_text("⛔ Owner only command.")
        return False

    return True


async def set_start_message(update, context):
    if not await owner_check(update):
        return

    if not update.message.reply_to_message:
        await update.message.reply_text(
            "Reply to a text message with /setstartmassage"
        )
        return

    text = update.message.reply_to_message.text

    if not text:
        await update.message.reply_text("Please reply to a text message.")
        return

    set_setting("start_message", text)
    await update.message.reply_text("✅ Start message saved!")


async def reset_start_message(update, context):
    if not await owner_check(update):
        return

    reset_setting("start_message")
    await update.message.reply_text("✅ Start message reset!")


async def save_custom_text(update, context, key):
    if not await owner_check(update):
        return

    reply = update.message.reply_to_message

    if not reply or not reply.text:
        await update.message.reply_text(
            "Reply to a text message with this command."
        )
        return

    set_setting(key, reply.text)
    await update.message.reply_text("✅ Custom text saved!")


async def set_play_text(update, context):
    await save_custom_text(update, context, "play_text")


async def reset_play_text(update, context):
    if not await owner_check(update):
        return
    reset_setting("play_text")
    await update.message.reply_text("✅ Playing text reset!")


async def set_stream_text(update, context):
    await save_custom_text(update, context, "stream_text")


async def reset_stream_text(update, context):
    if not await owner_check(update):
        return
    reset_setting("stream_text")
    await update.message.reply_text("✅ Streaming text reset!")


async def set_play_sticker(update, context):
    if not await owner_check(update):
        return

    reply = update.message.reply_to_message

    if not reply or not reply.sticker:
        await update.message.reply_text(
            "Reply to a Telegram sticker with /setplaysticker"
        )
        return

    set_setting("play_sticker", reply.sticker.file_id)
    await update.message.reply_text("✅ Music sticker saved!")


async def reset_play_sticker(update, context):
    if not await owner_check(update):
        return
    reset_setting("play_sticker")
    await update.message.reply_text("✅ Music sticker reset!")


def replied_user(update):
    reply = update.message.reply_to_message
    if not reply:
        return None
    return reply.from_user


async def ban(update, context):
    if not await owner_check(update):
        return

    user = replied_user(update)
    if not user:
        await update.message.reply_text("Reply to a user's message.")
        return

    await context.bot.ban_chat_member(
        update.effective_chat.id,
        user.id,
    )
    await update.message.reply_text("🚫 User banned.")


async def unban(update, context):
    if not await owner_check(update):
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /unban USER_ID")
        return

    user_id = int(context.args[0])

    await context.bot.unban_chat_member(
        update.effective_chat.id,
        user_id,
        only_if_banned=True,
    )
    await update.message.reply_text("✅ User unbanned.")


async def kick(update, context):
    if not await owner_check(update):
        return

    user = replied_user(update)
    if not user:
        await update.message.reply_text("Reply to a user's message.")
        return

    chat_id = update.effective_chat.id

    await context.bot.ban_chat_member(chat_id, user.id)
    await context.bot.unban_chat_member(chat_id, user.id)

    await update.message.reply_text("👢 User removed.")


async def mute(update, context):
    if not await owner_check(update):
        return

    user = replied_user(update)
    if not user:
        await update.message.reply_text("Reply to a user's message.")
        return

    await context.bot.restrict_chat_member(
        update.effective_chat.id,
        user.id,
        permissions={
            "can_send_messages": False,
            "can_send_audios": False,
            "can_send_documents": False,
            "can_send_photos": False,
            "can_send_videos": False,
            "can_send_voice_notes": False,
        },
    )
    await update.message.reply_text("🔇 User muted.")


async def unmute(update, context):
    if not await owner_check(update):
        return

    user = replied_user(update)
    if not user:
        await update.message.reply_text("Reply to a user's message.")
        return

    await context.bot.restrict_chat_member(
        update.effective_chat.id,
        user.id,
        permissions={
            "can_send_messages": True,
            "can_send_audios": True,
            "can_send_documents": True,
            "can_send_photos": True,
            "can_send_videos": True,
            "can_send_voice_notes": True,
            "can_send_polls": True,
            "can_send_other_messages": True,
            "can_add_web_page_previews": True,
        },
    )
    await update.message.reply_text("🔊 User unmuted.")


async def warn(update, context):
    if not await owner_check(update):
        return

    user = replied_user(update)
    if not user:
        await update.message.reply_text("Reply to a user's message.")
        return

    count = add_warning(update.effective_chat.id, user.id)

    await update.message.reply_text(
        f"⚠️ {user.mention_html()} received a warning.\n"
        f"Total warnings: {count}",
        parse_mode=ParseMode.HTML,
    )


def main():
    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    commands = [
        ("start", start),
        ("help", help_command),
        ("id", id_command),
        ("ping", ping),
        ("setstartmassage", set_start_message),
        ("resetstartmassage", reset_start_message),
        ("setplaytext", set_play_text),
        ("resetplaytext", reset_play_text),
        ("setstreamtext", set_stream_text),
        ("resetstreamtext", reset_stream_text),
        ("setplaysticker", set_play_sticker),
        ("resetplaysticker", reset_play_sticker),
        ("ban", ban),
        ("unban", unban),
        ("kick", kick),
        ("mute", mute),
        ("unmute", unmute),
        ("warn", warn),
    ]

    for name, callback in commands:
        app.add_handler(CommandHandler(name, callback))

    print("Bot is starting...")
    app.run_polling()


if __name__ == "__main__":
    main()
