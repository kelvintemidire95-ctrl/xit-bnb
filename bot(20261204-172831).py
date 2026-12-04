"""
XIT BNB — bot.py
Single startup entrypoint. Runs:
  1. The Flask web server (Mini App + API) in a daemon thread
  2. The Telegram bot (launcher + notifications) in the main loop
  3. Background jobs (membership monitoring, notification delivery,
     task/bonus expiry, withdrawal housekeeping)

Start with: python bot.py
"""
import os
import re
import html
import asyncio
import logging
import threading

from dotenv import load_dotenv
load_dotenv()

import database as db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("xitbnb.bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "10188"))
START_IMAGE_URL = "https://iili.io/on8LxnV.jpg"

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN is not configured. Set it in the environment or a .env file.")

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

from web import app as flask_app  # noqa: E402


# --------------------------------------------------------------------------- #
# Flask web server
# --------------------------------------------------------------------------- #

def run_flask():
    log.info("Starting XIT BNB web server on %s:%s", HOST, PORT)
    flask_app.run(host=HOST, port=PORT, debug=False, use_reloader=False, threaded=True)


# --------------------------------------------------------------------------- #
# /start — send the XIT BNB picture first, then the existing start message
# --------------------------------------------------------------------------- #

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        tg_user = update.effective_user
        if not tg_user or not update.message:
            return

        user, created = db.upsert_telegram_user({
            "id": tg_user.id,
            "username": tg_user.username,
            "first_name": tg_user.first_name,
            "last_name": tg_user.last_name,
        })

        payload = " ".join(context.args or [])
        match = re.fullmatch(r"ref_(\d{1,20})", payload or "")
        if match:
            db.handle_referral(int(match.group(1)), tg_user.id, created)

        if user.get("status") == "banned":
            await update.message.reply_text("Your XIT BNB account is banned.")
            return

        rows = []
        if WEBAPP_URL:
            rows.append([
                InlineKeyboardButton(
                    "💎 OPEN XIT BNB",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                )
            ])

        rows.extend([
            [InlineKeyboardButton("💸 Payout", url="https://t.me/NexPlug01")],
            [InlineKeyboardButton("📢 MoneyPlug NG", url="https://t.me/MoneyPlugNg"),
             InlineKeyboardButton("📢 Online Earn", url="https://t.me/onlineearn2e")],
            [InlineKeyboardButton("🎅 Santa USD", url="https://t.me/SantaUSD"),
             InlineKeyboardButton("📢 Ekeson Updates", url="https://t.me/ekesonverifiedupdate")],
            [InlineKeyboardButton("📢 TG Crypto Updates", url="https://t.me/TGCRYPTOUPDATEZ")],
        ])

        # MunaPay-style short welcome caption under the green XIT BNB poster.
        first_name = html.escape(tg_user.first_name or "there")
        start_text = (
            f"Welcome to <b>XIT BNB</b>, {first_name}.\n\n"
            f"Earn. Refer. Withdraw.\n\n"
            f"Complete simple tasks, invite friends and earn BNB rewards.\n\n"
            f"Promoter: <b>Lukez</b>\n\nTap below to start earning on XIT BNB."
        )
        keyboard = InlineKeyboardMarkup(rows) if rows else None
        try:
            await update.message.reply_photo(
                photo=START_IMAGE_URL,
                caption=start_text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        except Exception:
            log.exception("Could not send XIT BNB start picture from image URL")
            await update.message.reply_text(
                start_text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
    except Exception:
        log.exception("start handler failed")



# --------------------------------------------------------------------------- #
# Background jobs
# --------------------------------------------------------------------------- #

async def job_notifications(bot):
    """Deliver queued in-app notifications to Telegram as well."""
    rows = db.unsent_telegram_notifications(15)
    sent = []
    for notification in rows:
        try:
            text = (
                f"<b>{html.escape(notification['title'])}</b>\n"
                f"{html.escape(notification['message'])}"
            )
            await bot.send_message(
                chat_id=notification["user_id"],
                text=text,
                parse_mode="HTML",
            )
            sent.append(notification["id"])
        except Exception as exc:
            log.info("notification %s undeliverable: %s", notification["id"], exc)
            sent.append(notification["id"])
        await asyncio.sleep(0.05)
    db.mark_telegram_sent(sent)


async def job_membership(bot):
    """Re-verify rewarded Telegram memberships after the configured delay."""
    for monitor in db.due_monitors(50):
        try:
            chat_member = await bot.get_chat_member(
                chat_id=monitor["chat_ref"],
                user_id=monitor["user_id"],
            )
            still_joined = getattr(chat_member, "status", "") in (
                "member", "administrator", "creator"
            )
        except Exception as exc:
            log.info("membership check failed for %s: %s", monitor["id"], exc)
            continue

        if still_joined:
            db.mark_monitor_passed(monitor["id"])
        else:
            result = db.mark_monitor_left(monitor["id"])
            if result:
                log.info(
                    "membership violation: user=%s reversed=%s outstanding=%s",
                    result["user_id"],
                    result["reversed_nano"],
                    result["outstanding_nano"],
                )


async def job_expiry(bot):
    expired_tasks = db.expire_tasks()
    expired_bonuses = db.expire_bonus_codes()
    if expired_tasks or expired_bonuses:
        log.info(
            "expiry sweep: %s tasks, %s bonus codes deactivated",
            expired_tasks,
            expired_bonuses,
        )


async def job_housekeeping(bot):
    """Lightweight withdrawal housekeeping + admin awareness."""
    pending = db.q("SELECT COUNT(*) c FROM withdrawals WHERE status='pending'", one=True)
    processing = db.q("SELECT COUNT(*) c FROM withdrawals WHERE status='processing'", one=True)
    log.info(
        "withdrawal housekeeping: %s pending, %s processing",
        pending["c"],
        processing["c"],
    )


JOBS = (
    ("notifications", job_notifications, 15, 10),
    ("membership", job_membership, 300, 45),
    ("expiry", job_expiry, 600, 120),
    ("housekeeping", job_housekeeping, 900, 300),
)


async def _job_loop(name, function, interval, first, bot):
    """Run each background job independently so one failure cannot stop others."""
    await asyncio.sleep(first)
    while True:
        try:
            await function(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background job '%s' failed (will retry next cycle)", name)
        await asyncio.sleep(interval)


async def post_init(application):
    for name, function, interval, first in JOBS:
        application.create_task(
            _job_loop(name, function, interval, first, application.bot),
            name=f"xitbnb-job-{name}",
        )
    log.info("background jobs scheduled: %s", ", ".join(job[0] for job in JOBS))


# --------------------------------------------------------------------------- #
# Startup
# --------------------------------------------------------------------------- #

def main():
    db.init_db()
    log.info("XIT BNB database ready (%s)", db.DB_PATH)

    flask_thread = threading.Thread(
        target=run_flask,
        name="flask",
        daemon=True,
    )
    flask_thread.start()

    application = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    application.add_handler(CommandHandler("start", cmd_start))

    log.info(
        "XIT BNB bot starting (webapp=%s)",
        WEBAPP_URL or "NOT SET — Mini App button hidden",
    )
    application.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
