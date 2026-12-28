# ==========================================================
# Melanated AZ Bot
# bot.py
# ==========================================================
# PATCH: Raffle topic repair / single-post behavior
# ==========================================================

import logging
import os
import html
import threading
import asyncio
import sqlite3
import random
from datetime import datetime, timedelta, timezone

from flask import Flask

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ChatPermissions, InputMediaPhoto, InputMediaVideo
from telegram.constants import ParseMode
from telegram.error import TelegramError, BadRequest
from telegram.ext import Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, ChatMemberHandler, filters

# Install startup integrations before Application.builder() is called.
import startup_patch  # noqa: F401

from config import BOT_TOKEN, ADMIN_IDS, RAFFLE_CHAT_ID
from profile_photo_enforcement import (
    ensure_profile_photo_schema, refresh_profile_photo, mark_photo_required,
    clear_photo_required, send_profile_photo_requirement,
)
from monthly_member_safety import ensure_monthly_safety_schema, register_monthly_safety, monthly_safety_callback
from admin import admin_menu, admin_button, admin_birthday_text_handler, admin_queue_text_handler, is_admin
from birthday import birthday, my_birthday, remove_my_birthday, birthday_callback, birthday_text_handler
from birthday_scheduler import birthday_resend_command
from raffle import (
    start_raffle,
    handle_raffle_setup,
    raffle_status,
    handle_raffle_end_date,
    handle_raffle_photo,
    start_daily_raffle_status,
    start_raffle_cleanup_recovery,
    raffle_entries,
    pending_entries,
    paid_entry,
    cancel_raffle,
    draw_raffle,
    raffle_callback,
    publish_raffle,
    queue_raffle,
    raffle_queue,
    remove_queued_raffle,
)
from raffle_database import get_database_stats, check_database_integrity, get_active_raffle, set_raffle_post
from truth_dare import truth, dare, truth_dare_menu, truth_dare_callback
from holiday_exchange import (
    holiday_exchange_command,
    create_exchange_command,
    holiday_exchange_callback,
    my_exchange_match_command,
)
from games.game_center import games_command, game_center_callback_router, initialize_game_database, ensure_pinned_game_center
from games_reminder import start_weekly_game_center_reminder
from daily_message_scheduler import start_daily_community_messages_reliable
from grand_rising import start as start_grand_rising
from real_games import real_games_bp, handle_real_game_deep_link
from real_games.monopoly import monopoly_bp
from event_ocr import (
    handle_event_photo, handle_event_video, handle_event_text,
    handle_event_member_callback, handle_event_admin_callback,
    handle_event_start, _init_db, _republish_events_in_date_order, schedule_expired_event_cleanup,
)

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(name)s | %(message)s", level=logging.INFO)
# httpx logs request URLs containing the Telegram bot token. Never write those URLs to Render logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("melanated_az_bot")

app = Flask(__name__)
app.register_blueprint(real_games_bp)
app.register_blueprint(monopoly_bp)

@app.route("/")
def health_check():
    return "Melanated AZ Bot is running.", 200

@app.route("/health")
def health():
    return "OK", 200

def run_flask():
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)

async def delete_message_later(context):
    job = context.job
    if not job:
        return
    data = job.data or {}
    if data.get("chat_id") is None or data.get("message_id") is None:
        return
    try:
        await context.bot.delete_message(chat_id=data["chat_id"], message_id=data["message_id"])
    except TelegramError:
        pass

async def delete_after(context, message, seconds=30):
    if message and context.job_queue:
        context.job_queue.run_once(delete_message_later, when=seconds, data={"chat_id": message.chat_id, "message_id": message.message_id})

async def get_bot_username(context):
    username = context.application.bot_data.get("bot_username")
    if username:
        return username
    try:
        me = await context.bot.get_me()
        username = me.username
        if username:
            context.application.bot_data["bot_username"] = username
        return username
    except Exception:
        logger.exception("Could not retrieve bot username.")
        return None

MEDIA_WARNING_SECONDS = 30

async def send_media_warning(update, context):
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    username = await get_bot_username(context)
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🤖 Post with Melanated AZ Bot", url=f"https://t.me/{username}")]]) if username else None
    text = "⚠️ <b>Media Spoiler Required</b>\n\n" + f"{user.mention_html()}, your photo/video was removed because it was not marked as a spoiler.\n\nPlease resend the media using Telegram's 🚫 <b>Spoiler</b> option."
    try:
        warning = await context.bot.send_message(chat_id=message.chat_id, text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        await delete_after(context, warning, MEDIA_WARNING_SECONDS)
    except TelegramError:
        logger.exception("Could not send media warning.")

async def send_private_media_warning(update, context):
    user = update.effective_user
    if not user:
        return
    username = await get_bot_username(context)
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🤖 Open Melanated AZ Bot", url=f"https://t.me/{username}")]]) if username else None
    text = "👋 Hey! This is the Melanated AZ Bot from the Melanated AZ group.\n\nYour photo/video was removed because Telegram's Spoiler option was not enabled.\n\n📸 <b>How to post it correctly:</b>\n\n1️⃣ Select your photo or video.\n2️⃣ Tap the ⋮ menu/options.\n3️⃣ Select <b>Hide with Spoiler</b>.\n4️⃣ Send the media."
    try:
        await context.bot.send_message(chat_id=user.id, text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    except TelegramError:
        logger.info("Could not send private media warning to %s.", user.id)

MEDIA_TOPIC_ID = 10286
EVENT_TOPIC_ID = 12214
PASSPORT_TOPIC_ID = 16271
MAIN_GROUP_ID = -1002697105809

# Serialize media routing so a second Telegram update (including a reaction/update
# arriving immediately after the media) cannot cause overlapping work on the same
# source message. This is intentionally in-memory and scoped only to the router.
_media_route_lock = asyncio.Lock()
_media_route_in_progress = set()

async def handle_media_move(update, context):
    """Move new group photos/videos into the dedicated Media topic."""
    message = update.effective_message
    if not message or message.chat_id != MAIN_GROUP_ID:
        return
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id in {MEDIA_TOPIC_ID, EVENT_TOPIC_ID, PASSPORT_TOPIC_ID}:
        return
    if not (message.photo or message.video):
        return

    source_key = (message.chat_id, message.message_id)
    async with _media_route_lock:
        if source_key in _media_route_in_progress:
            return
        _media_route_in_progress.add(source_key)

    try:
        copied = None
        # A short retry protects the copy/edit sequence from transient Telegram
        # failures without changing the normal routing behavior.
        for attempt in range(2):
            try:
                copied = await context.bot.copy_message(
                    chat_id=MAIN_GROUP_ID,
                    from_chat_id=MAIN_GROUP_ID,
                    message_id=message.message_id,
                    message_thread_id=MEDIA_TOPIC_ID,
                )
                break
            except TelegramError:
                if attempt == 1:
                    raise
                await asyncio.sleep(0.5)

        # Every photo/video copied into the Media topic is always marked
        # as a Telegram spoiler, regardless of the source message setting.
        if copied and getattr(copied, "message_id", None):
            if message.photo:
                media = InputMediaPhoto(
                    media=message.photo[-1].file_id,
                    has_spoiler=True,
                )
            else:
                media = InputMediaVideo(
                    media=message.video.file_id,
                    has_spoiler=True,
                )
            edit_succeeded = False
            for attempt in range(2):
                try:
                    await context.bot.edit_message_media(
                        chat_id=MAIN_GROUP_ID,
                        message_id=copied.message_id,
                        media=media,
                    )
                    edit_succeeded = True
                    break
                except TelegramError:
                    if attempt == 1:
                        logger.exception(
                            "Could not apply spoiler after media copy; keeping routed copy and deleting source | source_message=%s | copied_message=%s",
                            message.message_id, copied.message_id,
                        )
                    else:
                        await asyncio.sleep(0.5)

        # Once Telegram has accepted the routed copy, remove the source even if
        # the optional spoiler edit failed. This prevents a source message from
        # becoming stuck in the original topic.
        if copied and getattr(copied, "message_id", None):
            try:
                await message.delete()
            except TelegramError:
                logger.exception(
                    "Routed media copy exists but source deletion failed | source_message=%s | copied_message=%s",
                    message.message_id, copied.message_id,
                )
            logger.info(
                "Media moved to Media topic | source_message=%s | target_topic=%s | spoiler=%s",
                message.message_id,
                MEDIA_TOPIC_ID,
                edit_succeeded,
            )
            # This message has been fully handled. Stop lower-priority media
            # moderation handlers from warning/deleting the already-routed source.
            raise ApplicationHandlerStop
    except TelegramError:
        logger.exception("Failed to move media | message=%s | target_topic=%s", message.message_id, MEDIA_TOPIC_ID)
    finally:
        _media_route_in_progress.discard(source_key)

async def handle_media_topic_spoiler(update, context):
    """Ensure every photo/video posted directly in the Media topic is a spoiler.

    Telegram does not allow a bot to edit media messages sent by another user.
    Therefore an unspoiled user post must be replaced with a bot-owned copy
    carrying has_spoiler=True, then the original is deleted.
    """
    message = update.effective_message
    if not message or message.chat_id != MAIN_GROUP_ID:
        return
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id == PASSPORT_TOPIC_ID:
        # Passport & Adventures is an unrestricted sharing topic: leave media in place.
        raise ApplicationHandlerStop
    if thread_id != MEDIA_TOPIC_ID:
        return
    if not (message.photo or message.video):
        return

    # A correctly spoilered user post needs no replacement.
    if message.has_media_spoiler:
        raise ApplicationHandlerStop

    try:
        copied = None
        if message.photo:
            copied = await context.bot.send_photo(
                chat_id=MAIN_GROUP_ID,
                photo=message.photo[-1].file_id,
                caption=message.caption,
                caption_entities=message.caption_entities,
                has_spoiler=True,
                message_thread_id=MEDIA_TOPIC_ID,
            )
        else:
            copied = await context.bot.send_video(
                chat_id=MAIN_GROUP_ID,
                video=message.video.file_id,
                caption=message.caption,
                caption_entities=message.caption_entities,
                has_spoiler=True,
                message_thread_id=MEDIA_TOPIC_ID,
            )

        await message.delete()

        logger.info(
            "Media topic spoiler enforced by replacement | source_message=%s | replacement_message=%s | topic=%s",
            message.message_id,
            copied.message_id,
            MEDIA_TOPIC_ID,
        )
    except TelegramError:
        logger.exception(
            "Could not replace unspoiled Media-topic post | message=%s | topic=%s",
            message.message_id,
            MEDIA_TOPIC_ID,
        )
    finally:
        # Never let the generic unspoiled-media moderation handler delete a
        # legitimate post that is already in the dedicated Media topic.
        raise ApplicationHandlerStop

async def handle_photo(update, context):
    message = update.effective_message
    if not message:
        return
    # Event topic is owned exclusively by the independent OCR pipeline.
    if getattr(message, "message_thread_id", None) in {EVENT_TOPIC_ID, PASSPORT_TOPIC_ID}:
        return
    if message.has_media_spoiler:
        return
    try:
        await message.delete()
    except TelegramError:
        pass
    await send_media_warning(update, context)
    await send_private_media_warning(update, context)

async def handle_video(update, context):
    message = update.effective_message
    if not message:
        return
    # Event topic is owned exclusively by the independent OCR pipeline.
    if getattr(message, "message_thread_id", None) in {EVENT_TOPIC_ID, PASSPORT_TOPIC_ID}:
        return
    if message.has_media_spoiler:
        return
    try:
        await message.delete()
    except TelegramError:
        pass
    await send_media_warning(update, context)
    await send_private_media_warning(update, context)

async def handle_animation(update, context):
    return

async def handle_image_document(update, context):
    return

# ==========================================================
# COMMUNITY HUMAN VERIFICATION + INTRO SYSTEM
# ==========================================================
COMMUNITY_DB = "/var/data/community_security.db" if os.path.isdir("/var/data") else "./community_security.db"
INTRO_HOURS = 48
INTRO_TOPIC_ID = int(os.environ.get("INTRO_TOPIC_ID", "11570") or "11570")
INTRO_MAX_CHARS = 3500
VERIFICATION_MAX_ATTEMPTS = 3
VERIFICATION_MESSAGE_TTL_MINUTES = 5
MEMBER_INACTIVITY_DAYS = int(os.environ.get("MEMBER_INACTIVITY_DAYS", "30") or "30")
ADMIN_INACTIVITY_DAYS = int(os.environ.get("ADMIN_INACTIVITY_DAYS", "14") or "14")
ADMIN_GROUP_ID_ENV = os.environ.get("ADMIN_GROUP_ID", "") or ""
INACTIVITY_CHECK_HOURS = int(os.environ.get("INACTIVITY_CHECK_HOURS", "6") or "6")
INTRO_VIDEO_PATH = os.environ.get("INTRO_VIDEO_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "melanated_az_intro.mp4")).strip()
INTRO_VIDEO_FILE_ID = os.environ.get("INTRO_VIDEO_FILE_ID", "").strip()
INTRO_VIDEO_DELETE_SECONDS = int(os.environ.get("INTRO_VIDEO_DELETE_SECONDS", "300") or "300")
HUMAN_CHALLENGES = [("🍎 Apple", ["🍎 Apple", "🚗 Car", "👟 Shoe"]),("🐶 Dog", ["🌳 Tree", "🐶 Dog", "🚲 Bike"]),("🌙 Moon", ["🍕 Pizza", "🌙 Moon", "🎸 Guitar"]),("🚗 Car", ["🚗 Car", "🍌 Banana", "🎧 Headphones"]),("🐟 Fish", ["📱 Phone", "🐟 Fish", "👕 Shirt"]),("☀️ Sun", ["☀️ Sun", "🍔 Burger", "⚽ Ball"]),("🍕 Pizza", ["🪑 Chair", "🍕 Pizza", "🌴 Palm Tree"]),("🎸 Guitar", ["🎸 Guitar", "🥤 Drink", "🧢 Hat"])]

def community_db_connect():
    conn = sqlite3.connect(COMMUNITY_DB); conn.row_factory = sqlite3.Row; return conn

def initialize_community_security_database():
    os.makedirs(os.path.dirname(COMMUNITY_DB) or ".", exist_ok=True)
    with community_db_connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS community_members (chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,username TEXT,first_name TEXT,joined_at TEXT,verified_at TEXT,intro_deadline TEXT,intro_posted_at TEXT,intro_text TEXT,intro_message_id INTEGER,last_post_at TEXT,verification_attempts INTEGER DEFAULT 0,verification_message_id INTEGER,verification_challenge TEXT,verification_expires_at TEXT,inactivity_notice_at TEXT,inactivity_notice_message_id INTEGER,status TEXT DEFAULT 'pending_verification',PRIMARY KEY (chat_id,user_id))""")
        columns={row[1] for row in conn.execute("PRAGMA table_info(community_members)").fetchall()}
        for col, definition in [("intro_text","TEXT"),("intro_message_id","INTEGER"),("inactivity_notice_at","TEXT"),("inactivity_notice_message_id","INTEGER"),("monthly_intro_reminder_at","TEXT")]:
            if col not in columns: conn.execute(f"ALTER TABLE community_members ADD COLUMN {col} {definition}")
        conn.commit()
    ensure_profile_photo_schema()

def utc_now(): return datetime.now(timezone.utc)
def iso_now(): return utc_now().isoformat()
def parse_iso(value):
    if not value: return None
    try: return datetime.fromisoformat(value)
    except Exception: return None

def community_member(chat_id,user_id):
    with community_db_connect() as conn: return conn.execute("SELECT * FROM community_members WHERE chat_id=? AND user_id=?",(chat_id,user_id)).fetchone()

def save_joining_member(chat_id,user):
    with community_db_connect() as conn:
        conn.execute("""INSERT INTO community_members (chat_id,user_id,username,first_name,joined_at,status) VALUES (?,?,?,?,?,'pending_verification') ON CONFLICT(chat_id,user_id) DO UPDATE SET username=excluded.username,first_name=excluded.first_name,joined_at=excluded.joined_at,verified_at=NULL,intro_deadline=NULL,intro_posted_at=NULL,intro_text=NULL,intro_message_id=NULL,last_post_at=NULL,verification_attempts=0,verification_message_id=NULL,verification_challenge=NULL,verification_expires_at=NULL,inactivity_notice_at=NULL,inactivity_notice_message_id=NULL,status='pending_verification',profile_photo_required=0,profile_photo_file_id=NULL,profile_photo_checked_at=NULL,profile_photo_reminder_at=NULL""",(chat_id,user.id,user.username,user.first_name,iso_now())); conn.commit()

def set_verification_challenge(chat_id,user_id,answer,options,message_id):
    expires=utc_now()+timedelta(minutes=VERIFICATION_MESSAGE_TTL_MINUTES)
    with community_db_connect() as conn: conn.execute("UPDATE community_members SET verification_challenge=?,verification_expires_at=?,verification_message_id=? WHERE chat_id=? AND user_id=?",(answer+"###"+"|||".join(options),expires.isoformat(),message_id,chat_id,user_id)); conn.commit()

def increment_verification_attempt(chat_id,user_id):
    with community_db_connect() as conn:
        conn.execute("UPDATE community_members SET verification_attempts=verification_attempts+1 WHERE chat_id=? AND user_id=?",(chat_id,user_id)); conn.commit(); row=conn.execute("SELECT verification_attempts FROM community_members WHERE chat_id=? AND user_id=?",(chat_id,user_id)).fetchone(); return int(row[0]) if row else VERIFICATION_MAX_ATTEMPTS

def mark_verified(chat_id,user_id):
    now=utc_now(); deadline=now+timedelta(hours=INTRO_HOURS)
    with community_db_connect() as conn: conn.execute("UPDATE community_members SET verified_at=?,intro_deadline=?,status='verified_intro_pending',verification_challenge=NULL,verification_expires_at=NULL WHERE chat_id=? AND user_id=?",(now.isoformat(),deadline.isoformat(),chat_id,user_id)); conn.commit()

def save_intro(chat_id,user_id,intro_text,intro_message_id=None):
    now=iso_now()
    with community_db_connect() as conn: conn.execute("UPDATE community_members SET intro_posted_at=COALESCE(intro_posted_at,?),intro_text=?,intro_message_id=?,last_post_at=?,status='active' WHERE chat_id=? AND user_id=?",(now,intro_text,intro_message_id,now,chat_id,user_id)); conn.commit()

def ensure_tracked_member(chat_id,user):
    if not user or user.is_bot:return
    now=iso_now()
    with community_db_connect() as conn: conn.execute("INSERT INTO community_members (chat_id,user_id,username,first_name,joined_at,verified_at,last_post_at,status) VALUES (?,?,?,?,?,?,?,'active') ON CONFLICT(chat_id,user_id) DO UPDATE SET username=excluded.username,first_name=excluded.first_name",(chat_id,user.id,user.username,user.first_name,now,now,now)); conn.commit()

def mark_member_post(chat_id,user_id):
    row=community_member(chat_id,user_id)
    if not row or row["status"]!="active": return False
    with community_db_connect() as conn: conn.execute("UPDATE community_members SET last_post_at=?,inactivity_notice_at=NULL,inactivity_notice_message_id=NULL WHERE chat_id=? AND user_id=?",(iso_now(),chat_id,user_id)); conn.commit()
    return True

def seed_admin_activity():
    main_group_id=configured_main_group_id()
    if not main_group_id:return
    now=iso_now()
    with community_db_connect() as conn:
        for admin_id in ADMIN_IDS: conn.execute("INSERT INTO community_members (chat_id,user_id,joined_at,verified_at,last_post_at,status) VALUES (?,?,?,?,?,'active') ON CONFLICT(chat_id,user_id) DO UPDATE SET status=CASE WHEN community_members.status IN ('left','removed') THEN 'active' ELSE community_members.status END",(main_group_id,int(admin_id),now,now,now))
        conn.commit()

def configured_main_group_id():
    try:return int(os.environ.get("MAIN_GROUP_ID","0") or "0")
    except (TypeError,ValueError):return 0

def configured_admin_group_id():
    try:return int(ADMIN_GROUP_ID_ENV.strip() or "0")
    except (TypeError,ValueError):return 0

def community_chat_is_allowed(chat_id):
    main=configured_main_group_id(); return not main or chat_id==main

def inactivity_keyboard(user_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("💜 I'M STAYING",callback_data=f"inactive:stay:{user_id}")],[InlineKeyboardButton("🚪 LEAVE GROUP",callback_data=f"inactive:leave:{user_id}")]])

async def send_inactivity_notice(context,row):
    try:
        message=await context.bot.send_message(chat_id=int(row["user_id"]),text=f"👋🏾 <b>Hey! We haven't seen you around Melanated AZ lately.</b> 💜\n\nIt's been about <b>{MEMBER_INACTIVITY_DAYS} days</b> since your last post.\n\nIf you're still rocking with us, tap <b>💜 I'M STAYING</b>.\n\nIf you're ready to move on, tap <b>🚪 LEAVE GROUP</b>.",reply_markup=inactivity_keyboard(int(row["user_id"])),parse_mode=ParseMode.HTML)
        with community_db_connect() as conn: conn.execute("UPDATE community_members SET inactivity_notice_at=?,inactivity_notice_message_id=? WHERE chat_id=? AND user_id=?",(iso_now(),message.message_id,row["chat_id"],row["user_id"])); conn.commit()
    except TelegramError: pass

async def inactivity_callback(update,context):
    query=update.callback_query; user=update.effective_user
    if not query or not query.data or not user:return
    parts=query.data.split(":")
    if len(parts)!=3:return
    try: target=int(parts[2])
    except ValueError:return
    if user.id!=target: await query.answer("This button belongs to another member.",show_alert=True); return
    main=configured_main_group_id()
    if parts[1]=="stay":
        with community_db_connect() as conn: conn.execute("UPDATE community_members SET last_post_at=?,inactivity_notice_at=NULL,inactivity_notice_message_id=NULL,status='active' WHERE chat_id=? AND user_id=?",(iso_now(),main,target)); conn.commit()
        await query.answer("You're staying! 💜 Timer reset.")
        try: await query.edit_message_text("💜 <b>You're staying!</b>\n\nYour activity timer has been reset.",parse_mode=ParseMode.HTML)
        except TelegramError: pass
    elif parts[1]=="leave":
        try:
            await context.bot.ban_chat_member(chat_id=main,user_id=target); await context.bot.unban_chat_member(chat_id=main,user_id=target,only_if_banned=True)
            with community_db_connect() as conn: conn.execute("UPDATE community_members SET status='left',inactivity_notice_at=NULL,inactivity_notice_message_id=NULL WHERE chat_id=? AND user_id=?",(main,target)); conn.commit()
            await query.answer("You have been removed from Melanated AZ.")
        except TelegramError: await query.answer("I couldn't remove you automatically. Please contact an admin.",show_alert=True)

async def remove_inactive_admin_from_admin_group(context,user_id,admin_group_id):
    try: await context.bot.ban_chat_member(chat_id=admin_group_id,user_id=user_id); await context.bot.unban_chat_member(chat_id=admin_group_id,user_id=user_id,only_if_banned=True); return True
    except TelegramError:return False

async def restrict_member(bot,chat_id,user_id):
    try: await bot.restrict_chat_member(chat_id=chat_id,user_id=user_id,permissions=ChatPermissions(can_send_messages=False)); return True
    except TelegramError:return False

async def restore_member(bot,chat_id,user_id):
    try: await bot.restrict_chat_member(chat_id=chat_id,user_id=user_id,permissions=ChatPermissions(can_send_messages=True,can_send_audios=True,can_send_documents=True,can_send_photos=True,can_send_videos=True,can_send_video_notes=True,can_send_voice_notes=True,can_send_polls=True,can_send_other_messages=True,can_add_web_page_previews=True,can_invite_users=True)); return True
    except TelegramError:return False

async def send_human_challenge(chat_id,user_id,context):
    row=community_member(chat_id,user_id)
    if not row:return
    answer,options=random.choice(HUMAN_CHALLENGES); shuffled=list(options); random.shuffle(shuffled)
    keyboard=InlineKeyboardMarkup([[InlineKeyboardButton(option,callback_data=f"human_verify:{user_id}:{i}")] for i,option in enumerate(shuffled)])
    try:
        message=await context.bot.send_message(chat_id=chat_id,text=f"🤖 <b>QUICK HUMAN CHECK</b>\n\nBefore you join the conversation, prove you're human. 👀\n\n<b>Which one is {answer.split(' ',1)[1].lower()}?</b>\n\nTap the correct answer below.",reply_markup=keyboard,parse_mode=ParseMode.HTML)
        set_verification_challenge(chat_id,user_id,answer,shuffled,message.message_id)
    except TelegramError: logger.exception("Could not send human verification to %s",user_id)

async def community_chat_member_diagnostic(update,context): return

async def community_exit(update,context):
    event=update.chat_member
    if not event or not community_chat_is_allowed(event.chat.id):return
    old=event.old_chat_member.status; new=event.new_chat_member.status
    if old not in {"member","administrator","creator"} or new not in {"left","kicked"}:return
    user=event.old_chat_member.user
    if not user or user.is_bot:return
    with community_db_connect() as conn: conn.execute("UPDATE community_members SET status='left' WHERE chat_id=? AND user_id=?",(event.chat.id,user.id)); conn.commit()
    try:
        msg=await context.bot.send_message(chat_id=event.chat.id,text=f"👋🏾 <b>{user.first_name or user.username or 'Someone'} has left Melanated AZ.</b> 💜\n\nWe wish you nothing but good vibes wherever you go. 🖤💜",parse_mode=ParseMode.HTML)
        if context.job_queue: context.job_queue.run_once(delete_message_job,300,data=(event.chat.id,msg.message_id))
    except TelegramError: pass

async def send_community_intro_video(chat_id,context,member_name):
    if not INTRO_VIDEO_FILE_ID and not os.path.isfile(INTRO_VIDEO_PATH): return None
    video_file=INTRO_VIDEO_FILE_ID or open(INTRO_VIDEO_PATH,"rb")
    try:
        intro_video=await context.bot.send_video(chat_id=chat_id,video=video_file,caption=f"🎬 <b>WELCOME TO MELANATED AZ, {member_name}!</b> 💜\n\nTurn it up. 🔥🖤💜",parse_mode=ParseMode.HTML,supports_streaming=True)
        if context.job_queue: context.job_queue.run_once(delete_message_job,INTRO_VIDEO_DELETE_SECONDS,data=(chat_id,intro_video.message_id))
        return intro_video
    except (TelegramError,OSError): return None
    finally:
        if hasattr(video_file,"close"):
            try: video_file.close()
            except Exception: pass

async def audit_profile_photo_members(context):
    """Check existing members for a profile photo and remind missing profiles."""
    try:
        ensure_profile_photo_schema()
        main = configured_main_group_id()
        if not main:
            return
        with community_db_connect() as conn:
            rows = conn.execute("SELECT user_id,status,profile_photo_reminder_at FROM community_members WHERE chat_id=? AND status NOT IN ('left','removed','removed_by_admin')", (main,)).fetchall()
        now = utc_now()
        private_failed = 0
        for row in rows:
            user_id = int(row['user_id'])
            if await is_admin(user_id, context):
                continue
            try:
                live = await context.bot.get_chat_member(main, user_id)
            except TelegramError:
                continue
            if getattr(live, 'status', '') in {'left', 'kicked', 'administrator', 'creator'}:
                continue
            user = getattr(live, 'user', None)
            if not user:
                continue
            result = await refresh_profile_photo(context.bot, main, user_id)
            if result is None:
                continue
            if result:
                if row['status'] == 'photo_required':
                    clear_photo_required(main, user_id)
                    with community_db_connect() as conn:
                        conn.execute("UPDATE community_members SET status='verified_intro_pending' WHERE chat_id=? AND user_id=? AND status='photo_required'", (main, user_id))
                        conn.commit()
                    await restore_member(context.bot, main, user_id)
                    await send_private_intro_prompt(user, context)
                continue
            mark_photo_required(main, user_id)
            reminder_at = parse_iso(row['profile_photo_reminder_at'])
            if reminder_at and (now - reminder_at).total_seconds() < 86400:
                continue
            sent = await send_profile_photo_requirement(context.bot, user_id)
            if sent:
                with community_db_connect() as conn:
                    conn.execute("UPDATE community_members SET profile_photo_reminder_at=? WHERE chat_id=? AND user_id=?", (now.isoformat(), main, user_id))
                    conn.commit()
            else:
                # Rate-limit failed private attempts too. This records an attempt,
                # not completion of the profile-photo requirement.
                with community_db_connect() as conn:
                    conn.execute(
                        "UPDATE community_members SET profile_photo_reminder_at=? WHERE chat_id=? AND user_id=?",
                        (now.isoformat(), main, user_id),
                    )
                    conn.commit()
                private_failed += 1
        if private_failed:
            try:
                from intro_reminder_fix import post_private_message_fallback
                await post_private_message_fallback(context, "profile_photo", private_failed)
            except Exception:
                logger.exception("Could not post profile-photo private-message fallback")
    except Exception:
        logger.exception('PROFILE PHOTO AUDIT FAILED')

async def community_welcome(update,context):
    event=update.chat_member
    if not event or not community_chat_is_allowed(event.chat.id):return
    old=event.old_chat_member.status; new=event.new_chat_member.status
    if new not in {"member","administrator"} or old not in {"left","kicked"}:return
    user=event.new_chat_member.user
    if not user or user.is_bot:return
    # Notify the configured Admin Group whenever a real member joins.
    # Notification failures must never interrupt the existing onboarding flow.
    admin_group_id = configured_admin_group_id()
    if admin_group_id and not await is_admin(user.id,context):
        try:
            display_name = html.escape(user.full_name or user.first_name or "Unknown member")
            username = f"@{html.escape(user.username)}" if user.username else "No username"
            group_name = html.escape(event.chat.title or str(event.chat.id))
            await context.bot.send_message(
                chat_id=admin_group_id,
                text=(
                    "🆕 <b>NEW MELANATED AZ MEMBER</b>\\n\\n"
                    f"👤 <b>Name:</b> {display_name}\\n"
                    f"🔗 <b>Username:</b> {username}\\n"
                    f"🆔 <b>User ID:</b> <code>{user.id}</code>\\n"
                    f"👥 <b>Group:</b> {group_name}"
                ),
                parse_mode=ParseMode.HTML,
            )
            logger.info("ADMIN JOIN NOTIFICATION SENT | user_id=%s | admin_group_id=%s", user.id, admin_group_id)
        except TelegramError:
            logger.exception("ADMIN JOIN NOTIFICATION FAILED | user_id=%s | admin_group_id=%s", user.id, admin_group_id)
    if await is_admin(user.id,context):return
    save_joining_member(event.chat.id,user); await restrict_member(context.bot,event.chat.id,user.id); await send_profile_photo_requirement(context.bot,user.id); name=user.first_name or "there"; await send_community_intro_video(event.chat.id,context,name)
    try:
        welcome=await context.bot.send_message(chat_id=event.chat.id,text=f"👋🏾 <b>WELCOME TO MELANATED AZ, {name}!</b> 💜🔥\n\n🛡️ <b>FIRST THINGS FIRST...</b>\n\nYou need to complete a quick human verification and have a current Telegram profile photo before you can post.\n\nOnce you're verified and your profile photo is confirmed, you'll have <b>48 HOURS</b> to introduce yourself to the community.\n\nGood energy. Real people. Real connections. 🖤💜",parse_mode=ParseMode.HTML); context.job_queue.run_once(delete_message_job,VERIFICATION_MESSAGE_TTL_MINUTES*60,data=(event.chat.id,welcome.message_id))
    except TelegramError: pass
    await send_human_challenge(event.chat.id,user.id,context)

async def human_verification_callback(update,context):
    query=update.callback_query
    if not query or not query.data:return
    try: await query.answer()
    except Exception: pass
    parts=query.data.split(":")
    if len(parts)!=3:return
    try: target=int(parts[1]); selected=int(parts[2])
    except ValueError:return
    user=update.effective_user; chat=update.effective_chat
    if not user or not chat or user.id!=target:return
    row=community_member(chat.id,user.id)
    if not row or row["status"]!="pending_verification":return
    expires=parse_iso(row["verification_expires_at"]); challenge=row["verification_challenge"] or ""
    if not expires or expires<utc_now() or "###" not in challenge: await send_human_challenge(chat.id,user.id,context); return
    answer,blob=challenge.split("###",1); options=blob.split("|||")
    if selected<0 or selected>=len(options):return
    if options[selected]!=answer:
        attempts=increment_verification_attempt(chat.id,user.id)
        if attempts>=VERIFICATION_MAX_ATTEMPTS: await remove_unverified_member(context.bot,chat.id,user.id); return
        await send_human_challenge(chat.id,user.id,context); return
    mark_verified(chat.id,user.id)
    photo_status = await refresh_profile_photo(context.bot, chat.id, user.id)
    if photo_status is not True:
        mark_photo_required(chat.id, user.id)
        await send_profile_photo_requirement(context.bot, user.id)
        try:
            await query.edit_message_text(
                "✅ <b>HUMAN VERIFICATION PASSED!</b> 🎉\n\n"
                "📸 <b>One more onboarding step:</b> add a Telegram profile photo.\n\n"
                "You must have a profile photo before you can continue to the introduction step.",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        return
    clear_photo_required(chat.id, user.id)
    await restore_member(context.bot,chat.id,user.id)
    private_opened=await send_private_intro_prompt(user,context)
    try: await query.edit_message_text("✅ <b>HUMAN VERIFICATION PASSED!</b> 🎉\n\nYou're cleared to participate. 💜\n\n👋🏾 I've sent your introduction instructions privately.\nYour intro submission will stay private until the finished introduction is posted in the 👋 Introductions topic.",parse_mode=ParseMode.HTML)
    except TelegramError: pass

def intro_private_keyboard(user_id): return InlineKeyboardMarkup([[InlineKeyboardButton("👋🏾 Submit My Introduction",callback_data=f"intro_submit_{user_id}")]])
def intro_view_keyboard(user_id): return InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Update My Intro",callback_data=f"intro_submit_{user_id}")],[InlineKeyboardButton("❌ Close",callback_data=f"intro_close_{user_id}")]])
def intro_topic_text(user,intro_text,updated=False): return f"👋🏾 <b>{'UPDATED INTRODUCTION' if updated else 'INTRODUCTION'}</b>\n\n👤 <b>{html.escape(user.full_name or user.first_name or 'Melanated AZ Member')}</b>\n\n{html.escape(intro_text)}"

async def send_private_intro_prompt(user,context,update_existing=False):
    if not user:return False
    context.user_data["awaiting_intro_submission"]=True; context.user_data["intro_submission_user_id"]=user.id
    text=("✏️ <b>Update Your Melanated AZ Introduction</b>\n\n" if update_existing else "👋🏾 <b>Let's Get Your Introduction Saved</b>\n\n")+("Your current intro is saved. Send your new intro below and I'll replace it.\n\n" if update_existing else "Your introduction will be saved to your Melanated AZ member profile and posted in the 👋 Introductions topic.\n\n")+"🔒 <b>This submission stays private.</b> The group will only see the finished introduction after you submit it.\n\nTell us what you go by, your relationship / dynamic status, where you're from, what city & state you're in, what brought you to Melanated AZ, what you're into, and what you're looking for — or whatever you're comfortable sharing.\n\n"+f"Keep it under <b>{INTRO_MAX_CHARS} characters</b>.\n\n👇🏾 <b>Send your introduction as your next message.</b>"
    try: await context.bot.send_message(chat_id=user.id,text=text,parse_mode=ParseMode.HTML,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel",callback_data=f"intro_close_{user.id}")]])); return True
    except TelegramError:return False

async def intro_callback(update,context):
    query=update.callback_query; user=update.effective_user
    if not query or not user or not query.data:return
    try: target=int(query.data.split("_")[-1])
    except ValueError:return
    if user.id!=target:return
    if query.data.startswith("intro_close_"):
        context.user_data.pop("awaiting_intro_submission",None); context.user_data.pop("intro_submission_user_id",None); await query.answer("Intro submission closed."); return
    if query.data.startswith("intro_submit_"):
        row=community_member(configured_main_group_id(),user.id)
        if not row or not row["verified_at"]: await query.answer("You need to be verified in Melanated AZ first.",show_alert=True); return
        await query.answer(); await send_private_intro_prompt(user,context,update_existing=bool(row["intro_text"]))

async def _post_intro_to_topic(bot, main_group_id, user, intro_text, updated=False):
    try:
        return await bot.send_message(
            chat_id=main_group_id,
            message_thread_id=INTRO_TOPIC_ID,
            text=intro_topic_text(user, intro_text, updated=updated),
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as exc:
        logger.exception(
            "INTRO TOPIC POST FAILED | chat=%s | topic=%s | user_id=%s | error=%s",
            main_group_id, INTRO_TOPIC_ID, getattr(user, "id", None), exc,
        )
        return None


async def retry_pending_intro(context):
    data = context.job.data or {}
    main = int(data.get("main_group_id") or 0)
    user_id = int(data.get("user_id") or 0)
    intro_text = data.get("intro_text") or ""
    updated = bool(data.get("updated"))
    attempt = int(data.get("attempt") or 1)
    if not main or not user_id or not intro_text:
        return

    try:
        user = await context.bot.get_chat(user_id)
    except TelegramError:
        logger.exception("INTRO RETRY COULD NOT LOAD USER | user_id=%s", user_id)
        return

    topic_message = await _post_intro_to_topic(context.bot, main, user, intro_text, updated=updated)
    if topic_message:
        save_intro(main, user_id, intro_text, topic_message.message_id)
        logger.info(
            "INTRO TOPIC RETRY SUCCEEDED | user_id=%s | message_id=%s | topic=%s",
            user_id, topic_message.message_id, INTRO_TOPIC_ID,
        )
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text="🎉 <b>INTRODUCTION POSTED!</b> 💜\\n\\nYour introduction is now visible in the 👋 Introductions topic.",
                parse_mode=ParseMode.HTML,
                reply_markup=intro_view_keyboard(user_id),
            )
        except TelegramError:
            pass
        return

    if attempt < 3 and context.job_queue:
        delays = {1: 60, 2: 300}
        context.job_queue.run_once(
            retry_pending_intro,
            when=delays.get(attempt, 300),
            data={
                "main_group_id": main,
                "user_id": user_id,
                "intro_text": intro_text,
                "updated": updated,
                "attempt": attempt + 1,
            },
        )


async def recover_saved_intros(context):
    """Recover introductions saved in the database but missing a Telegram topic message."""
    main = configured_main_group_id()
    if not main:
        logger.error("INTRO RECOVERY SKIPPED | MAIN_GROUP_ID is not configured")
        return

    with community_db_connect() as conn:
        rows = conn.execute(
            "SELECT * FROM community_members WHERE chat_id=? AND intro_text IS NOT NULL AND TRIM(intro_text)!='' AND intro_message_id IS NULL AND status='active' ORDER BY intro_posted_at ASC",
            (main,),
        ).fetchall()

    if not rows:
        logger.info("INTRO RECOVERY | no saved introductions are missing a topic message")
        return

    recovered = 0
    failed = 0
    for row in rows:
        user_id = int(row["user_id"])
        try:
            user = await context.bot.get_chat(user_id)
        except TelegramError:
            logger.exception("INTRO RECOVERY | could not load user | user_id=%s", user_id)
            failed += 1
            continue

        topic_message = await _post_intro_to_topic(
            context.bot,
            main,
            user,
            row["intro_text"],
            updated=False,
        )
        if topic_message:
            save_intro(main, user_id, row["intro_text"], topic_message.message_id)
            recovered += 1
            logger.info(
                "INTRO RECOVERY SUCCEEDED | user_id=%s | message_id=%s | topic=%s",
                user_id, topic_message.message_id, INTRO_TOPIC_ID,
            )
        else:
            failed += 1

    logger.info(
        "INTRO RECOVERY COMPLETE | found=%s | recovered=%s | failed=%s | topic=%s",
        len(rows), recovered, failed, INTRO_TOPIC_ID,
    )

async def private_intro_text_handler(update,context):
    message=update.effective_message; user=update.effective_user; chat=update.effective_chat
    # Group-0 private text handlers are evaluated before the general raffle
    # setup handler. Route an active raffle setup here so the setup state cannot
    # be swallowed by the private intro handler.
    if context.user_data.get("awaiting_raffle_setup"):
        await handle_raffle_setup(update,context)
        return
    if context.user_data.get("awaiting_raffle_end_date"):
        await handle_raffle_end_date(update,context)
        return
    if not message or not user or not chat or chat.type!="private" or user.is_bot or not context.user_data.get("awaiting_intro_submission") or context.user_data.get("intro_submission_user_id")!=user.id or not message.text or message.text.startswith("/"):return
    intro_text=message.text.strip()
    if not intro_text or len(intro_text)>INTRO_MAX_CHARS:return
    main=configured_main_group_id(); row=community_member(main,user.id) if main else None
    if not row or not row["verified_at"]:return

    updated=bool(row["intro_text"])
    # Save first so a Telegram topic-post failure cannot lose the submitted introduction.
    # Clear the recorded topic message ID until this exact version is successfully posted.
    # Otherwise a failed update leaves the old ID set and recovery incorrectly skips it.
    save_intro(main,user.id,intro_text,None)

    topic_message=await _post_intro_to_topic(context.bot,main,user,intro_text,updated=updated)
    context.user_data.pop("awaiting_intro_submission",None)
    context.user_data.pop("intro_submission_user_id",None)

    if not topic_message:
        if context.job_queue:
            context.job_queue.run_once(
                retry_pending_intro,
                when=30,
                data={
                    "main_group_id": main,
                    "user_id": user.id,
                    "intro_text": intro_text,
                    "updated": updated,
                    "attempt": 1,
                },
            )
        await message.reply_text(
            "⚠️ <b>INTRO SAVED — POSTING RETRYING</b> 💜\\n\\n"
            "I saved your introduction, but Telegram did not accept the topic post yet. "
            "I’ll automatically retry it. You do not need to submit it again.",
            parse_mode=ParseMode.HTML,
        )
        return

    save_intro(main,user.id,intro_text,topic_message.message_id)
    await message.reply_text("🎉 <b>INTRO SAVED!</b> 💜\\n\\nYour introduction is now posted in the 👋 Introductions topic.",parse_mode=ParseMode.HTML,reply_markup=intro_view_keyboard(user.id))

async def private_intro_view_callback(update,context):
    query=update.callback_query; user=update.effective_user
    if not query or not user or not query.data:return
    try: target=int(query.data.split("_")[-1])
    except ValueError:return
    if user.id!=target:return
    row=community_member(configured_main_group_id(),user.id); intro=row["intro_text"] if row else None
    if not intro:return
    await query.answer()
    if query.data.startswith("intro_view_"): await query.message.reply_text("👋🏾 <b>Your Saved Introduction</b>\n\n"+html.escape(intro),parse_mode=ParseMode.HTML,reply_markup=intro_view_keyboard(user.id))

async def verification_message_guard(update,context):
    message=update.effective_message; user=update.effective_user; chat=update.effective_chat
    if not message or not user or not chat or user.is_bot:return
    main=configured_main_group_id()
    if main and chat.id!=main:return
    if await is_admin(user.id,context):
        if not community_member(chat.id,user.id):ensure_tracked_member(chat.id,user)
        mark_member_post(chat.id,user.id); return
    row=community_member(chat.id,user.id)
    if not row:ensure_tracked_member(chat.id,user); mark_member_post(chat.id,user.id); return
    if row["status"]=="pending_verification":
        try: await message.delete()
        except TelegramError:pass
    elif row["status"]=="active":mark_member_post(chat.id,user.id)

async def remove_unverified_member(bot,chat_id,user_id):
    try: await bot.ban_chat_member(chat_id=chat_id,user_id=user_id); await bot.unban_chat_member(chat_id=chat_id,user_id=user_id,only_if_banned=True)
    except TelegramError:pass
    with community_db_connect() as conn: conn.execute("UPDATE community_members SET status='removed' WHERE chat_id=? AND user_id=?",(chat_id,user_id)); conn.commit()

async def delete_message_job(context):
    data=context.job.data if context.job else None
    if not data:return
    try: await context.bot.delete_message(chat_id=data[0],message_id=data[1])
    except TelegramError:pass

async def send_monthly_intro_reminders(context):
    main=configured_main_group_id()
    if not main:return
    now=utc_now(); cutoff=now-timedelta(days=30)
    with community_db_connect() as conn:
        rows=conn.execute("SELECT * FROM community_members WHERE chat_id=? AND status NOT IN ('left','removed') AND (intro_text IS NULL OR TRIM(intro_text)='') AND (monthly_intro_reminder_at IS NULL OR monthly_intro_reminder_at<=?)",(main,cutoff.isoformat())).fetchall()
    bot_username=context.application.bot_data.get("bot_username")
    for row in rows:
        uid=int(row["user_id"])
        try:
            live=await context.bot.get_chat_member(main,uid)
            if getattr(live,"status","") not in {"member","administrator","creator"}:continue
            if await is_admin(uid,context):continue
            first_name=getattr(getattr(live,"user",None),"first_name",None) or row["first_name"] or "there"
            intro_url=f"https://t.me/{bot_username}?start=intro" if bot_username else None
            photo_url=f"https://t.me/{bot_username}?start=profile_photo" if bot_username else None
            birthday_url=f"https://t.me/{bot_username}?start=birthday" if bot_username else None
            keyboard=InlineKeyboardMarkup([
                [InlineKeyboardButton("👋🏾 Complete My Intro",url=intro_url)],
                [InlineKeyboardButton("📸 Profile Photo Verification",url=photo_url)],
                [InlineKeyboardButton("🎂 Add My Birthday",url=birthday_url)],
            ]) if bot_username else None
            text=f"👋🏾 <b>Hey {html.escape(first_name)}!</b> 💜\n\nWe’d love to get to know you a little better. Your introduction is still missing, and it’s required for everyone in the Melanated AZ community.\n\nIt only takes a few minutes and helps everyone know who’s part of the community.\n\n🎂 <b>Birthday is optional</b>, but if you add yours, we’ll make sure you get a birthday shoutout! 🎉\n\nWhenever you’re ready, tap below to complete your intro. 👇🏾"
            await context.bot.send_message(chat_id=uid,text=text,reply_markup=keyboard,parse_mode=ParseMode.HTML)
            with community_db_connect() as conn:
                conn.execute("UPDATE community_members SET monthly_intro_reminder_at=? WHERE chat_id=? AND user_id=?",(now.isoformat(),main,uid)); conn.commit()
        except TelegramError:pass
        except Exception:logger.exception("Monthly intro reminder failed for %s",uid)

def start_monthly_intro_reminders(application):
    if not application.job_queue:return
    application.job_queue.run_once(send_monthly_intro_reminders,when=10,name="monthly-intro-reminders-initial")
    application.job_queue.run_repeating(send_monthly_intro_reminders,interval=86400,first=86400,name="monthly-intro-reminders")
    logger.info("Monthly private intro reminders enabled | first run now | cadence 30 days per member")

async def community_security_monitor(context):
    now=utc_now()
    with community_db_connect() as conn: rows=conn.execute("SELECT * FROM community_members WHERE status IN ('pending_verification','verified_intro_pending')").fetchall()
    for row in rows:
        deadline=parse_iso(row["intro_deadline"]); joined=parse_iso(row["joined_at"])
        if row["status"]=="pending_verification" and joined and joined+timedelta(hours=INTRO_HOURS)<=now: await remove_unverified_member(context.bot,row["chat_id"],row["user_id"])
        elif row["status"]=="verified_intro_pending" and deadline and deadline<=now: await remove_unverified_member(context.bot,row["chat_id"],row["user_id"])
    main=configured_main_group_id()
    if not main:return
    cutoff=now-timedelta(days=MEMBER_INACTIVITY_DAYS)
    with community_db_connect() as conn: inactive=conn.execute("SELECT * FROM community_members WHERE chat_id=? AND status='active' AND last_post_at IS NOT NULL AND last_post_at<=? AND inactivity_notice_at IS NULL",(main,cutoff.isoformat())).fetchall()
    for row in inactive:
        if not await is_admin(int(row["user_id"]),context): await send_inactivity_notice(context,row)
    admin_group=configured_admin_group_id()
    if not admin_group:return
    cutoff=now-timedelta(days=ADMIN_INACTIVITY_DAYS)
    with community_db_connect() as conn: admins=conn.execute("SELECT * FROM community_members WHERE chat_id=? AND status='active' AND last_post_at IS NOT NULL AND last_post_at<=?",(main,cutoff.isoformat())).fetchall()
    for row in admins:
        if await is_admin(int(row["user_id"]),context): await remove_inactive_admin_from_admin_group(context,int(row["user_id"]),admin_group)

def start_community_security_monitor(application):
    if application.job_queue: application.job_queue.run_repeating(community_security_monitor,interval=INACTIVITY_CHECK_HOURS*60*60,first=60,name="community-security-monitor")

async def text_router(update,context):
    try:
        from member_bank import member_bank_message_handler
        if await member_bank_message_handler(update,context):return
    except Exception:
        logger.exception("Member bank message handler failed.")
    if await admin_birthday_text_handler(update,context):return
    await birthday_text_handler(update,context)

async def start_command(update,context):
    message=update.effective_message; user=update.effective_user
    if not message or not user:return
    try:
        if await handle_real_game_deep_link(update,context):return
    except Exception: logger.exception("Real Games deep-link processing failed."); return
    if context.args and context.args[0].lower()=="monthly_safety":
        try:
            from monthly_member_safety import send_monthly_safety_check
            if await send_monthly_safety_check(context.bot, user.id):
                main = configured_main_group_id()
                with community_db_connect() as conn:
                    conn.execute(
                        "UPDATE community_members SET monthly_safety_sent_at=? WHERE chat_id=? AND user_id=?",
                        (iso_now(), main, user.id),
                    )
                    conn.commit()
                await message.reply_text(
                    "🛡️ <b>Your monthly safety check is ready above.</b>\n\n"
                    "Tap <b>I'M SAFE & STILL HERE</b> to complete it.",
                    parse_mode=ParseMode.HTML,
                )
            else:
                await message.reply_text("⚠️ I couldn't start your safety check yet. Please try again in a moment.", parse_mode=ParseMode.HTML)
        except Exception:
            logger.exception("Monthly safety deep-link failed | user_id=%s", user.id)
        return
    if context.args and context.args[0].lower()=="verify":
        main = configured_main_group_id()
        row = community_member(main, user.id) if main else None
        if not row or row["status"] in {"left", "removed", "removed_by_admin"}:
            await message.reply_text("This verification link is for current Melanated AZ members.")
            return
        if row["verified_at"]:
            await message.reply_text("✅ Your human verification is already complete. Continue with your introduction or profile-photo step if needed.")
            if not row["intro_text"] and row["status"] != "photo_required":
                await send_private_intro_prompt(user, context)
            return
        await message.reply_text("🛡️ Let’s complete your human verification. Tap the correct answer in the challenge message below.")
        await send_human_challenge(main, user.id, context)
        return
    if context.args and context.args[0].lower()=="birthday":
        await birthday(update, context)
        return
    if context.args and context.args[0].lower()=="profile_photo":
        main = configured_main_group_id()
        row = community_member(main, user.id) if main else None
        if not row or row["status"] in {"left", "removed", "removed_by_admin"}:
            await message.reply_text("This profile-photo reminder is for current Melanated AZ members.")
            return
        result = await refresh_profile_photo(context.bot, main, user.id)
        if result is None:
            await message.reply_text("⚠️ I couldn't check your profile photo just now. Please try again shortly.")
        elif result:
            clear_photo_required(main, user.id)
            if row["status"] == "photo_required":
                with community_db_connect() as conn:
                    conn.execute(
                        "UPDATE community_members SET status='verified_intro_pending' WHERE chat_id=? AND user_id=? AND status='photo_required'",
                        (main, user.id),
                    )
                    conn.commit()
                await restore_member(context.bot, main, user.id)
                await message.reply_text("✅ Your profile photo is confirmed. You're cleared to continue onboarding.")
                if row["verified_at"] and not row["intro_text"]:
                    await send_private_intro_prompt(user, context)
            else:
                await message.reply_text("✅ Your Telegram profile photo is showing correctly. Thank you!")
        else:
            mark_photo_required(main, user.id)
            await send_profile_photo_requirement(context.bot, user.id)
        return
    if context.args and context.args[0].lower()=="intro":
        row=community_member(configured_main_group_id(),user.id)
        if not row or not row["verified_at"]: await message.reply_text("👋🏾 <b>You need to complete Melanated AZ verification first.</b>",parse_mode=ParseMode.HTML); return
        if row["status"] == "photo_required" or ("profile_photo_required" in row.keys() and row["profile_photo_required"]):
            await send_profile_photo_requirement(context.bot, user.id)
            return
        await send_private_intro_prompt(user,context,update_existing=bool(row["intro_text"])); return
    bot_username=await get_bot_username(context)
    intro_url=f"https://t.me/{bot_username}?start=intro" if bot_username else None
    photo_url=f"https://t.me/{bot_username}?start=profile_photo" if bot_username else None
    birthday_url=f"https://t.me/{bot_username}?start=birthday" if bot_username else None
    text="👋 <b>Welcome to Melanated AZ Bot!</b>\n\nUse the buttons below for onboarding and birthdays.\n\n🎟️ Raffles\n🔥 Truth or Dare\n🎮 Game Center\n🎲 Real Games\n🛡️ Media protection"
    if await is_admin(user.id,context):text+="\n\n👑 <b>Admin:</b> <code>/admin</code>"
    rows=[]
    if intro_url: rows.append([InlineKeyboardButton("📝 Intro Verification",url=intro_url)])
    if photo_url: rows.append([InlineKeyboardButton("📸 Profile Photo Verification",url=photo_url)])
    if birthday_url: rows.append([InlineKeyboardButton("🎂 Birthdays",url=birthday_url)])
    rows.append([InlineKeyboardButton("🎮 REAL GAMES",callback_data="real_games_menu")])
    await message.reply_text(text,reply_markup=InlineKeyboardMarkup(rows),parse_mode=ParseMode.HTML)

async def my_intro_command(update,context):
    message=update.effective_message; user=update.effective_user
    if not message or not user or message.chat.type!="private":return
    row=community_member(configured_main_group_id(),user.id); intro=row["intro_text"] if row else None
    if not intro: await message.reply_text("👋🏾 <b>You don't have a saved introduction yet.</b>",parse_mode=ParseMode.HTML,reply_markup=intro_private_keyboard(user.id)); return
    await message.reply_text("👋🏾 <b>Your Saved Introduction</b>\n\n"+html.escape(intro),parse_mode=ParseMode.HTML,reply_markup=intro_view_keyboard(user.id))

async def startgames_command(update,context):
    if update.effective_message: await update.effective_message.reply_text("🎮 <b>MELANATED AZ GAME CENTER</b>\n\nTap below to enter the Game Center!",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎮 PLAY GAMES",url="https://melanatedaz.onrender.com/real-games/")]]),parse_mode=ParseMode.HTML)

async def real_games_command(update,context):
    if update.effective_message: await update.effective_message.reply_text("🎮 <b>Melanated AZ Real Games</b>\n\nChoose a game below:",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎮 REAL GAMES",url="https://melanatedaz.onrender.com/real-games/")],[InlineKeyboardButton("🎲 MONOPOLY",url="https://melanatedaz.onrender.com/real-games/monopoly/")]]),parse_mode=ParseMode.HTML)

async def admin_command(update,context):
    if update.effective_user and await is_admin(update.effective_user.id,context): await admin_menu(update,context)
    elif update.effective_message: await update.effective_message.reply_text("⛔ You are not authorized to use the admin panel.")

async def admin_callback_router(update,context):
    query=update.callback_query
    data=(query.data or "") if query else ""

    # The Events admin panel is a separate extension. Route its callbacks
    # explicitly instead of sending them to the generic admin button handler.
    if data in {"admin_events", "admin_events_pending", "admin_events_stats"} or data.startswith("event_admin_review_"):
        try:
            import event_admin_panel
            if data == "admin_events":
                await event_admin_panel.admin_events(update, context)
            elif data == "admin_events_pending":
                await event_admin_panel.admin_events_pending(update, context)
            elif data == "admin_events_stats":
                await event_admin_panel.admin_events_stats(update, context)
            else:
                await event_admin_panel.admin_events_review(
                    update, context, data.rsplit("_", 1)[-1]
                )
        except Exception:
            logger.exception("Events admin callback routing failed | callback=%s", data)
        return

    if data.startswith("event_ocr_admin_"):
        try:
            from event_ocr import handle_event_admin_callback
            await handle_event_admin_callback(update,context)
        except Exception:
            logger.exception("Approved Event admin callback routing failed | callback=%s", data)
        return
    if update.effective_user and await is_admin(update.effective_user.id,context): await admin_button(update,context)

async def admin_birthday_text_router(update, context):
    """Consume private admin birthday input before generic text handlers."""
    handled = await admin_birthday_text_handler(update, context)
    if handled:
        raise ApplicationHandlerStop

async def birthday_callback_router(update,context): await birthday_callback(update,context)
async def game_center_callback_router_wrapper(update,context): await game_center_callback_router(update,context)
async def real_games_callback_router(update,context):
    query=update.callback_query
    if not query:return
    await query.answer()
    await query.message.reply_text("🎮 <b>REAL GAMES</b>\n\nChoose a game:",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎲 MONOPOLY",url="https://melanatedaz.onrender.com/real-games/monopoly/")],[InlineKeyboardButton("🎮 ALL REAL GAMES",url="https://melanatedaz.onrender.com/real-games/")]]),parse_mode=ParseMode.HTML)
async def truth_dare_callback_router(update,context): await truth_dare_callback(update,context)
async def raffle_callback_router(update,context): await raffle_callback(update,context)

def database_startup_check():
    try:
        stats=get_database_stats(); logger.info("Database: %s | Raffles=%s | Entries=%s | Birthdays=%s | Integrity=%s",stats.get("database"),stats.get("raffles"),stats.get("raffle_entries"),stats.get("birthdays"),"OK" if check_database_integrity() else "FAILED")
    except Exception:logger.exception("Database startup check failed.")

def game_database_startup_check():
    try:initialize_game_database(); logger.info("Game Center database: READY")
    except Exception:logger.exception("Game Center database initialization failed.")

def real_games_startup_check():
    logger.info("Real Games URL: %s",os.environ.get("PUBLIC_BASE_URL","").strip().rstrip("/")+"/real-games/")

async def repair_active_raffle_post(context):
    """One-time repair: publish the existing active raffle once in topic 11883.
    No repeating manager. No new raffle. A persistent marker prevents reposts on restarts.
    """
    marker="/var/data/raffle_topic_11883_repair_v1.done" if os.path.isdir("/var/data") else "./raffle_topic_11883_repair_v1.done"
    if os.path.exists(marker):
        logger.info("Raffle topic 11883 one-time repair already completed.")
        return
    raffle=get_active_raffle()
    if not raffle:
        logger.info("Raffle topic repair skipped: no active raffle.")
        return
    raffle_id=int(raffle["id"])
    try:
        # Do not write None into the raffle post fields. publish_raffle()
        # creates the replacement post and saves its real Telegram IDs.
        if await publish_raffle(raffle_id,context):
            os.makedirs(os.path.dirname(marker) or ".",exist_ok=True)
            with open(marker,"w",encoding="utf-8") as fh: fh.write(f"raffle={raffle_id}\n")
            logger.info("ONE-TIME RAFFLE REPAIR COMPLETE | raffle=%s | topic=11883",raffle_id)
        else:
            logger.error("ONE-TIME RAFFLE REPAIR FAILED | raffle=%s | topic=11883",raffle_id)
    except Exception:
        logger.exception("One-time raffle topic repair failed.")

def build_application():
    if not BOT_TOKEN:raise RuntimeError("BOT_TOKEN is not configured.")
    application=Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    # Register birthdays during application construction as well as post_init.
    # This makes scheduler registration independent of startup-hook wrappers;
    # start_birthday_scheduler() is idempotent and repairs missing jobs.
    try:
        from birthday_scheduler import start_birthday_scheduler
        start_birthday_scheduler(application)
    except Exception:
        logger.exception("Birthday scheduler build-time registration FAILED")

    # QOTD and After Dark are separate startup paths.
    try:
        from topic_routing import install_all_topic_routing
        install_all_topic_routing()
        from question_of_day import register_question_of_day_handlers, start_question_of_day_scheduler
        register_question_of_day_handlers(application)
        start_question_of_day_scheduler(application)
    except Exception:
        logger.exception("Unable to initialize Question of the Day scheduler.")

    try:
        from topic_routing import start_after_dark_scheduler
        start_after_dark_scheduler(application)
        jobs = application.job_queue.get_jobs_by_name("melanated-after-dark-message") if application.job_queue else []
        if jobs:
            logger.info("After Dark scheduler REGISTERED | jobs=%s | schedule=23:00 Arizona | chat=-1002697105809 topic=11999", len(jobs))
        else:
            logger.error("After Dark scheduler NOT REGISTERED | JobQueue job missing during build_application.")
    except Exception:
        logger.exception("Unable to initialize After Dark scheduler.")
    for command,callback in [("start",start_command),("startgames",startgames_command),("myintro",my_intro_command),("realgames",real_games_command),("admin",admin_command),("startraffle",start_raffle),("queueraffle",queue_raffle),("rafflequeue",raffle_queue),("removequeuedraffle",remove_queued_raffle),("rafflestatus",raffle_status),("entries",raffle_entries),("pending",pending_entries),("paid",paid_entry),("cancelraffle",cancel_raffle),("draw",draw_raffle),("games",games_command),("birthday",birthday),("mybirthday",my_birthday),("removebirthday",remove_my_birthday),("truthdare",truth_dare_menu),("truth",truth),("dare",dare),("postintro",post_intro_topic_command),("birthdayresend",birthday_resend_command),("holidayexchange",holiday_exchange_command),("createexchange",create_exchange_command),("mymatch",my_exchange_match_command)]: application.add_handler(CommandHandler(command,callback))
    application.add_handler(CallbackQueryHandler(raffle_callback_router,pattern=r"^(raffle_|approve_|deny_|enter_|pay_|payment_|paid_|draw_|reroll_|bonus_|remove_)"))
    application.add_handler(CallbackQueryHandler(holiday_exchange_callback,pattern=r"^hx_(join|leave)_\d+$"))
    application.add_handler(CallbackQueryHandler(admin_callback_router,pattern=r"^(admin_|event_admin_review_)"))
    # Run before generic private-text handlers so birthday input is saved
    # by the admin birthday flow instead of being consumed by another feature.
    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            admin_birthday_text_router,
        ),
        group=-4,
    )
    application.add_handler(CallbackQueryHandler(birthday_callback_router,pattern=r"^birthday_"))
    application.add_handler(CallbackQueryHandler(game_center_callback_router_wrapper,pattern=r"^(games_|game_)"))
    application.add_handler(CallbackQueryHandler(real_games_callback_router,pattern=r"^real_games_"))
    application.add_handler(CallbackQueryHandler(truth_dare_callback_router,pattern=r"^truthdare_"))
    application.add_handler(CallbackQueryHandler(intro_callback,pattern=r"^intro_(submit|close)_"))
    application.add_handler(CallbackQueryHandler(inactivity_callback,pattern=r"^inactive:"))
    application.add_handler(CallbackQueryHandler(monthly_safety_callback,pattern=r"^monthly_safety:"))
    application.add_handler(CallbackQueryHandler(human_verification_callback,pattern=r"^human_verify:"))
    application.add_handler(MessageHandler(filters.ALL,verification_message_guard),group=1)
    application.add_handler(ChatMemberHandler(community_chat_member_diagnostic,ChatMemberHandler.CHAT_MEMBER),group=0)
    application.add_handler(ChatMemberHandler(community_welcome,ChatMemberHandler.CHAT_MEMBER),group=1)
    application.add_handler(ChatMemberHandler(community_exit,ChatMemberHandler.CHAT_MEMBER),group=2)
    # Independent Event OCR pipeline: handle Event topic before generic media moderation.
    try:
        _init_db()
        application.add_handler(CommandHandler("start", handle_event_start), group=-2)
        application.add_handler(CallbackQueryHandler(handle_event_member_callback, pattern=r"^event_ocr_(?:edit|website|confirm)_\d+$"), group=-2)
        application.add_handler(CallbackQueryHandler(handle_event_admin_callback, pattern=r"^event_ocr_admin_(?:edit(?:_(?:event|date|time|location|price|website))?|calendar|day|remove(?:_(?:confirm|cancel))?|approve|deny)(?:_(?:event|date|time|location|price|website))?_\d+(?:_\d{4}_\d{1,2}|_\d{8})?$"), group=-2)
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_event_text), group=-2)
        # Event OCR must run before community verification/media handlers.
        # Event topic 12214 is exclusively owned by event_ocr.py.
        application.add_handler(MessageHandler(filters.PHOTO, handle_event_photo), group=-3)
        application.add_handler(MessageHandler(filters.VIDEO, handle_event_video), group=-3)
        logger.info("Independent Event OCR handlers REGISTERED | chat=-1002697105809 topic=12214")
    except Exception:
        logger.exception("Unable to initialize independent Event OCR handlers.")
    # Private admin raffle-photo uploads are handled before general media moderation.
    # They are sent by the bot directly to the Raffles topic with has_spoiler=False.
    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & (filters.PHOTO | filters.Document.IMAGE),
            handle_raffle_photo,
        ),
        group=-5,
    )
    # General media routing: Events are handled by the independent OCR pipeline in group 4; all other group photos/videos are moved to Media topic 10286 before spoiler moderation.
    application.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO, handle_media_topic_spoiler), group=4)
    application.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO, handle_media_move), group=5)
    application.add_handler(MessageHandler(filters.PHOTO,handle_photo),group=5)
    application.add_handler(MessageHandler(filters.VIDEO,handle_video),group=5)
    application.add_handler(MessageHandler(filters.ANIMATION,handle_animation),group=5)
    application.add_handler(MessageHandler(filters.Document.IMAGE,handle_image_document),group=5)
    application.add_handler(CallbackQueryHandler(private_intro_view_callback,pattern=r"^intro_view_"),group=0)
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,private_intro_text_handler),group=0)
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,handle_raffle_end_date),group=0)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, admin_queue_text_handler), group=-3)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,handle_raffle_setup),group=0)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,text_router),group=10)
    application.add_error_handler(error_handler)
    return application

async def ensure_human_verification_pin(context):
    """Create and pin one persistent human-verification help post in Introductions."""
    main = configured_main_group_id()
    if not main:
        logger.error("Human verification pin skipped: MAIN_GROUP_ID is not configured.")
        return
    marker = "/var/data/human_verification_pin.txt" if os.path.isdir("/var/data") else "./human_verification_pin.txt"
    try:
        me = await context.bot.get_me()
        if not me.username:
            logger.error("Human verification pin skipped: bot username is unavailable.")
            return
        verify_url = f"https://t.me/{me.username}?start=verify"
        message_id = None
        if os.path.isfile(marker):
            try:
                with open(marker, "r", encoding="utf-8") as fh:
                    message_id = int(fh.read().strip())
            except (OSError, ValueError):
                message_id = None
        if message_id:
            try:
                await context.bot.pin_chat_message(chat_id=main, message_id=message_id, disable_notification=True)
                logger.info("Human verification topic pin confirmed | message_id=%s | topic=%s", message_id, INTRO_TOPIC_ID)
                return
            except TelegramError as exc:
                # Only recreate the post if Telegram explicitly says that the saved
                # message no longer exists. Permission/network errors must not cause
                # another verification post to be published on every restart.
                if isinstance(exc, BadRequest) and "message to pin not found" in str(exc).lower():
                    logger.warning("Saved human verification post no longer exists; recreating it.")
                else:
                    logger.exception("Could not re-pin saved human verification post; avoiding duplicate post.")
                    return
        post = await context.bot.send_message(
            chat_id=main,
            message_thread_id=INTRO_TOPIC_ID,
            text=(
                "🛡️ <b>HUMAN VERIFICATION REQUIRED</b> 💜\n\n"
                "Before posting or submitting your introduction, every member must complete the quick human-verification challenge sent privately by the Melanated AZ bot.\n\n"
                "If you never received the challenge, tap the button below and press <b>Start</b>. The bot will send you a fresh challenge. Passing this check is required; the button does not verify you automatically.\n\n"
                "📸 A current Telegram profile photo and a completed introduction are also required."
            ),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🛡️ VERIFY HUMAN", url=verify_url)]]),
            parse_mode=ParseMode.HTML,
        )
        # Persist the message ID immediately after Telegram creates the post.
        # If pinning fails (or the process restarts), the next startup retries the
        # same message instead of publishing another copy in Introductions.
        try:
            os.makedirs(os.path.dirname(marker) or ".", exist_ok=True)
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write(str(post.message_id))
        except OSError:
            logger.exception("Could not persist human verification pin marker.")
        await context.bot.pin_chat_message(chat_id=main, message_id=post.message_id, disable_notification=True)
        logger.info("Human verification help post created and pinned | message_id=%s | topic=%s", post.message_id, INTRO_TOPIC_ID)
    except TelegramError:
        logger.exception("Could not create/pin human verification help post | chat=%s | topic=%s", main, INTRO_TOPIC_ID)


async def ensure_passport_topic_pin(context):
    """Ensure the approved welcome post exists and remains pinned in topic 16271."""
    marker = "/var/data/passport_adventures_topic_pin.txt" if os.path.isdir("/var/data") else "./passport_adventures_topic_pin.txt"
    text = (
        "🌍 <b>WELCOME TO MELANATED PASSPORT &amp; ADVENTURES!</b> ✈️\n\n"
        "This is your space to share your travels, adventures, vacations, road trips, hidden gems, and experiences around the world!\n\n"
        "📸 Share your pictures and videos.\n"
        "🌎 Show us where you've been.\n"
        "✈️ Share travel tips, recommendations, and bucket-list destinations.\n"
        "❤️ Inspire others to get out, explore, and experience more.\n\n"
        "<b>A quick reminder:</b> Please keep posts relevant to travel, adventures, and experiences. Respect the space and the other members who share here.\n\n"
        "<b>Don't just tell us about it… SHOW US!</b> 😎\n\n"
        "Let's explore the world through each other's experiences. 🌍❤️"
    )
    message_id = None
    if os.path.isfile(marker):
        try:
            with open(marker, "r", encoding="utf-8") as fh:
                message_id = int(fh.read().strip())
        except (OSError, ValueError):
            message_id = None
    try:
        if message_id:
            try:
                await context.bot.pin_chat_message(chat_id=MAIN_GROUP_ID, message_id=message_id, disable_notification=True)
                logger.info("Passport topic pin confirmed | message_id=%s", message_id)
                return
            except TelegramError as exc:
                if isinstance(exc, BadRequest) and "message to pin not found" in str(exc).lower():
                    logger.warning("Saved Passport topic welcome post is missing; recreating.")
                else:
                    logger.exception("Could not restore Passport topic pin; avoiding duplicate.")
                    return
        post = await context.bot.send_message(
            chat_id=MAIN_GROUP_ID, message_thread_id=PASSPORT_TOPIC_ID,
            text=text, parse_mode=ParseMode.HTML,
        )
        try:
            os.makedirs(os.path.dirname(marker) or ".", exist_ok=True)
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write(str(post.message_id))
        except OSError:
            logger.exception("Could not persist Passport topic pin marker.")
            return
        await context.bot.pin_chat_message(chat_id=MAIN_GROUP_ID, message_id=post.message_id, disable_notification=True)
        logger.info("Passport topic welcome post created and pinned | message_id=%s", post.message_id)
    except TelegramError:
        logger.exception("Could not create/pin Passport topic welcome post.")



async def post_init(application):
    # Register the birthday scheduler from the actual application startup path.
    # Keep this isolated so a scheduler setup issue cannot block other startup tasks.
    try:
        from birthday_scheduler import start_birthday_scheduler
        start_birthday_scheduler(application)
    except Exception:
        logger.exception("Birthday announcement scheduler startup FAILED")

    try:
        ensure_monthly_safety_schema()
        register_monthly_safety(application)
    except Exception:
        logger.exception("Monthly member safety check startup FAILED")
    try:
        me=await application.bot.get_me(); application.bot_data["bot_username"]=me.username
    except Exception:logger.exception("Could not retrieve bot information.")

    try:
        if application.job_queue:
            for job in application.job_queue.get_jobs_by_name("human-verification-pin-startup"):
                job.schedule_removal()
            application.job_queue.run_once(
                ensure_human_verification_pin,
                when=5,
                name="human-verification-pin-startup",
            )
        else:
            class _StartupContext:
                bot = application.bot
            await ensure_human_verification_pin(_StartupContext())
    except Exception:
        logger.exception("Human verification pinned-button startup FAILED")
    # Passport & Adventures welcome post is managed manually.
    # Deliberately do not schedule automatic posting or re-pinning in topic 16271.
    # Introduction recovery must be registered from the actual bot post_init.
    # Application.builder().post_init(post_init) supplies this callback directly,
    # so wrapping ApplicationBuilder.build() cannot reliably replace it.
    try:
        import intro_persistence
        if application.job_queue:
            for job_name in ("intro-topic-recovery-startup", "intro-topic-recovery"):
                for job in application.job_queue.get_jobs_by_name(job_name):
                    job.schedule_removal()

            # Run immediately after startup so saved introductions are restored
            # without waiting for a later deployment or member action.
            application.job_queue.run_once(
                intro_persistence.recover_saved_introductions,
                when=2,
                name="intro-topic-recovery-startup",
            )
            application.job_queue.run_repeating(
                intro_persistence.recover_saved_introductions,
                interval=300,
                first=300,
                name="intro-topic-recovery",
            )
            logger.info(
                "Introduction recovery ENABLED | startup=2s | interval=300s | topic=11570"
            )
        else:
            await intro_persistence.recover_saved_introductions(application)
    except Exception:
        logger.exception("Introduction recovery startup registration FAILED")
    try:
        ensure_profile_photo_schema()
        if application.job_queue:
            for job_name in ('profile-photo-audit-startup', 'profile-photo-audit'):
                for job in application.job_queue.get_jobs_by_name(job_name):
                    job.schedule_removal()
            application.job_queue.run_once(audit_profile_photo_members, when=10, name='profile-photo-audit-startup')
            application.job_queue.run_repeating(audit_profile_photo_members, interval=900, first=900, name='profile-photo-audit')
            logger.info('Profile photo enforcement ENABLED | startup=10s | interval=15m')
        else:
            await audit_profile_photo_members(application)
    except Exception:
        logger.exception('Profile photo enforcement startup FAILED')

    main=configured_main_group_id()
    if main:
        try:
            member=await application.bot.get_chat_member(main,application.bot.id)
            logger.info("Community bot membership: status=%s | can_restrict_members=%s | can_delete_messages=%s",member.status,getattr(member,"can_restrict_members",None),getattr(member,"can_delete_messages",None))
        except TelegramError:logger.exception("Could not inspect bot membership.")
    application.bot_data["public_base_url"]=os.environ.get("PUBLIC_BASE_URL","").strip().rstrip("/")

async def event_ocr_startup_sort_job(context):
    """Rebuild existing approved Event OCR flyers once after startup."""
    try:
        await _republish_events_in_date_order(context)
        logger.info("Event OCR startup sort complete | topic=12214")
    except Exception:
        logger.exception("Event OCR startup sort failed")

async def remove_expired_events_startup_job(context):
    """Clean up any Events that became expired while the bot was offline."""
    try:
        from event_ocr import remove_expired_events
        await remove_expired_events(context)
        logger.info("Expired Event startup cleanup complete | topic=12214")
    except Exception:
        logger.exception("Expired Event startup cleanup failed")


async def error_handler(update,context):
    if isinstance(context.error,BadRequest):logger.warning("Telegram BadRequest: %s",context.error); return
    logger.exception("Unhandled bot exception:",exc_info=context.error)

def main():
    database_startup_check(); game_database_startup_check(); real_games_startup_check()
    threading.Thread(target=run_flask,daemon=True,name="flask-health-server").start()
    initialize_community_security_database(); seed_admin_activity()
    application=build_application()
    # One-time Event recovery: restore approved current/future flyers and
    # re-establish chronological ordering after a deployment/restart. This is
    # intentionally NOT a repeating rebuild, so normal restarts do not churn
    # the Events topic.
    if application.job_queue:
        application.job_queue.run_once(
            event_ocr_startup_sort_job,
            when=12,
            name="event-ocr-recovery-startup",
        )
        logger.info("Event flyer recovery scheduled | delay=12s | topic=12214")
    schedule_expired_event_cleanup(application)
    if application.job_queue:
        application.job_queue.run_once(
            remove_expired_events_startup_job,
            when=8,
            name="event-ocr-expired-cleanup-startup",
        )
        logger.info("Expired Event startup cleanup scheduled | delay=8s | topic=12214")
    start_community_security_monitor(application)
    start_monthly_intro_reminders(application)
    start_weekly_game_center_reminder(application)
    start_daily_community_messages_reliable(application)
    start_grand_rising(application)
    logger.info("Core daily schedulers started | daily=10:00 Arizona | grand-rising=06:00 Arizona")
    # Daily raffle status is intentionally disabled: the raffle should be one post, not recurring status messages.
    logger.info("Daily raffle status scheduler disabled; raffle uses one permanent post in topic 11883.")
    start_raffle_cleanup_recovery(application)
    try:
        from raffle import schedule_active_raffle_auto_draws
        schedule_active_raffle_auto_draws(application)
        logger.info("Active raffle automatic draw recovery initialized.")
    except Exception:
        logger.exception("Unable to initialize automatic raffle draw recovery.")
    # Ensure the Raffles & Giveaways topic always exposes the admin Start Raffle button.
    if application.job_queue:
        try:
            from raffle_pin_manager import ensure_raffle_topic_member_button
            application.job_queue.run_once(
                ensure_raffle_topic_member_button,
                when=5,
                name="raffle-topic-admin-button-startup",
            )
            logger.info("Raffle topic admin button scheduled | delay=5s | topic=11883")
        except Exception:
            logger.exception("Unable to initialize raffle topic admin button.")

    # One-time repair of the existing active raffle. This does NOT create a raffle and does NOT repeat.
    if application.job_queue:
        application.job_queue.run_once(repair_active_raffle_post,when=10,name="one-time-raffle-topic-repair")
    logger.info("Raffle topic configured: chat=%s topic=11883 | one-time repair enabled",RAFFLE_CHAT_ID)
    allowed_updates=list(Update.ALL_TYPES)
    if "chat_member" not in allowed_updates:allowed_updates.append("chat_member")
    application.run_polling(allowed_updates=allowed_updates,drop_pending_updates=False,close_loop=False)

if __name__=="__main__":main()