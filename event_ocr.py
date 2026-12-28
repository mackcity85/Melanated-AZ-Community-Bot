# ==========================================================
# Melanated AZ Bot - INDEPENDENT EVENT OCR SYSTEM
# event_ocr.py
# ==========================================================
# This file is the complete Event workflow.
#
# It intentionally has NO dependency on event_router.py,
# event_router_fix.py, event_private_flow.py, or
# event_website_patch.py.
#
# Flow:
#   1. Detect Events topic
#   2. Intercept flyer photo/video before media moderation
#   3. OCR photo (and video thumbnail when available)
#   4. Extract Event / Date / Time / Location / Price / Website
#   5. Ask member to fill missing fields and confirm
#   6. Send confirmed submission to admin group
#   7. Admin approves or denies
#   8. Approved events are rebuilt in chronological order
#
# The rest of the bot is not changed by this module.
# ==========================================================

import html
import io
import json
import logging
import os
import re
import asyncio
import calendar
import sqlite3
from datetime import datetime, time
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError, RetryAfter
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

logger = logging.getLogger("event_ocr")

EVENT_CHAT_ID = -1002697105809
EVENT_TOPIC_ID = 12214
ADMIN_GROUP_ID = -5241371581
DB_PATH = "/var/data/events.db" if os.path.isdir("/var/data") else "./events.db"

FIELD_ORDER = ("event", "date", "time", "location", "price", "website")
FIELD_LABELS = {
    "event": "🎉 Event",
    "date": "📅 Date",
    "time": "⏰ Time",
    "location": "📍 Location",
    "price": "💵 Price",
    "website": "🌐 Website",
}
REQUIRED_FIELDS = ("event", "date", "time", "location", "price")

_ENGINE = None


# ==========================================================
# DATABASE
# ==========================================================

def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _now():
    return datetime.utcnow().isoformat(timespec="seconds")


def _init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with _db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS event_submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                first_name TEXT,
                source_chat_id INTEGER NOT NULL,
                source_message_id INTEGER NOT NULL,
                media_type TEXT NOT NULL,
                file_id TEXT NOT NULL,
                fields_json TEXT NOT NULL,
                status TEXT NOT NULL,
                admin_message_id INTEGER,
                admin_details_message_id INTEGER,
                published_message_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )

        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(event_submissions)").fetchall()
        }

        additions = {
            "admin_message_id": "INTEGER",
            "admin_details_message_id": "INTEGER",
            "published_message_id": "INTEGER",
            "created_at": "TEXT",
            "updated_at": "TEXT",
        }

        for name, definition in additions.items():
            if name not in columns:
                conn.execute(
                    f"ALTER TABLE event_submissions ADD COLUMN {name} {definition}"
                )

        conn.execute(
            """CREATE TABLE IF NOT EXISTS event_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        conn.commit()


def _save_submission(user, message, media_type, file_id, fields):
    now = _now()
    with _db() as conn:
        cur = conn.execute(
            """INSERT INTO event_submissions
            (user_id, username, first_name, source_chat_id, source_message_id,
             media_type, file_id, fields_json, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user.id,
                user.username,
                user.first_name,
                message.chat_id,
                message.message_id,
                media_type,
                file_id,
                json.dumps(fields, ensure_ascii=False),
                "member_input",
                now,
                now,
            ),
        )
        conn.commit()
        return cur.lastrowid


def _get_submission(submission_id):
    with _db() as conn:
        return conn.execute(
            "SELECT * FROM event_submissions WHERE id=?",
            (int(submission_id),),
        ).fetchone()


def _latest_editable_submission(user_id):
    with _db() as conn:
        return conn.execute(
            "SELECT * FROM event_submissions "
            "WHERE user_id=? AND status IN ('member_input', 'awaiting_confirmation') "
            "ORDER BY id DESC LIMIT 1",
            (int(user_id),),
        ).fetchone()


def _update_submission(
    submission_id,
    *,
    fields=None,
    status=None,
    admin_message_id=None,
    admin_details_message_id=None,
    published_message_id=None,
):
    sets = []
    values = []

    if fields is not None:
        sets.append("fields_json=?")
        values.append(json.dumps(fields, ensure_ascii=False))

    if status is not None:
        sets.append("status=?")
        values.append(status)

    if admin_message_id is not None:
        sets.append("admin_message_id=?")
        values.append(admin_message_id)

    if admin_details_message_id is not None:
        sets.append("admin_details_message_id=?")
        values.append(admin_details_message_id)

    if published_message_id is not None:
        sets.append("published_message_id=?")
        values.append(published_message_id)

    sets.append("updated_at=?")
    values.append(_now())
    values.append(int(submission_id))

    with _db() as conn:
        conn.execute(
            f"UPDATE event_submissions SET {', '.join(sets)} WHERE id=?",
            values,
        )
        conn.commit()


def _fields(row):
    try:
        data = json.loads(row["fields_json"] or "{}")
    except Exception:
        data = {}

    return {
        key: (str(data.get(key) or "").strip() or None)
        for key in FIELD_ORDER
    }


# ==========================================================
# EVENT TOPIC DETECTION
# ==========================================================

def _is_events_topic(message):
    if not message:
        return False
    return (
        message.chat_id == EVENT_CHAT_ID
        and getattr(message, "message_thread_id", None) == EVENT_TOPIC_ID
    )


# ==========================================================
# OCR
# ==========================================================

def _ocr_image(image_bytes):
    global _ENGINE

    if not image_bytes:
        return ""

    try:
        from PIL import Image
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR

        if _ENGINE is None:
            logger.info("Initializing independent Event OCR engine")
            _ENGINE = RapidOCR()

        image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        result, _ = _ENGINE(np.array(image))

        if not result:
            return ""

        text = "\n".join(
            str(item[1])
            for item in result
            if isinstance(item, (list, tuple)) and len(item) >= 2 and item[1]
        )

        logger.info(
            "Event OCR complete | chars=%s | lines=%s",
            len(text),
            len(text.splitlines()) if text else 0,
        )
        return text

    except Exception:
        logger.exception("Independent Event OCR failed")
        return ""


async def _download_photo(message):
    photo = message.photo[-1]
    telegram_file = await photo.get_file()
    image_bytes = bytes(await telegram_file.download_as_bytearray())
    return image_bytes, photo.file_id, "photo"


async def _download_video_thumbnail(message):
    video = message.video
    thumbnail = getattr(video, "thumbnail", None) or getattr(video, "thumb", None)
    if not thumbnail:
        return "", video.file_id, "video"

    try:
        telegram_file = await thumbnail.get_file()
        image_bytes = bytes(await telegram_file.download_as_bytearray())
        return image_bytes, video.file_id, "video"
    except Exception:
        logger.exception("Event video thumbnail download failed")
        return "", video.file_id, "video"


# ==========================================================
# OCR FIELD EXTRACTION
# ==========================================================

def _clean_lines(text):
    result = []
    for raw in str(text or "").splitlines():
        line = re.sub(r"\s+", " ", raw).strip(" |•\t")
        if line and line not in result:
            result.append(line)
    return result


def _extract_labeled(lines, labels):
    for line in lines:
        for label in labels:
            match = re.search(
                rf"\b{re.escape(label)}\s*[:\-]\s*(.+)$",
                line,
                re.IGNORECASE,
            )
            if match:
                return match.group(1).strip()
    return None


def _extract_date(text):
    patterns = (
        r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
        r"nov(?:ember)?|dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?"
        r"(?:,?\s+\d{2,4})?\b",
        r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b",
        r"\b\d{1,2}[/-]\d{1,2}\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(0).strip()
    return None


def _extract_time(text):
    pattern = (
        r"\b\d{1,2}(?::\d{2})?\s*(?:AM|PM|am|pm)\b"
        r"(?:\s*[-–—]\s*\d{1,2}(?::\d{2})?\s*(?:AM|PM|am|pm)\b)?"
    )
    match = re.search(pattern, text)
    return match.group(0).strip() if match else None


def _extract_price(text):
    raw = str(text or "")

    if re.search(
        r"\b(?:free|no\s+cost|complimentary)\b",
        raw,
        re.IGNORECASE,
    ):
        return "Free"

    # Preserve common price-table information when OCR produces a
    # simple labeled line rather than reducing it to one number.
    labeled = re.search(
        r"(?im)^\s*(?:price|prices|admission|tickets?|entry|cost)\s*[:\-]\s*(.+)$",
        raw,
    )
    if labeled:
        return labeled.group(1).strip()

    money = re.findall(
        r"\$\s*\d+(?:\.\d{1,2})?|\b\d+(?:\.\d{1,2})?\s*(?:USD|dollars?)\b",
        raw,
        re.IGNORECASE,
    )
    if money:
        unique = []
        for item in money:
            item = item.strip()
            if item not in unique:
                unique.append(item)
        return " / ".join(unique[:6])

    return None


def _extract_website(text):
    raw = str(text or "")

    match = re.search(r"(?i)\bhttps?://[^\s<>\]\[()]+", raw)
    if not match:
        match = re.search(r"(?i)\bwww\.[^\s<>\]\[()]+", raw)

    if not match:
        match = re.search(
            r"(?i)\b(?:[a-z0-9-]+\.)+(?:com|org|net|co|io|us|me)"
            r"(?:/[^\s<>\]\[()]+)?",
            raw,
        )

    if not match:
        return None

    url = match.group(0).rstrip(".,;:!?)\"'")
    if url.lower().startswith("www."):
        url = "https://" + url
    elif not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    return url


def _extract_location(lines):
    value = _extract_labeled(lines, ("location", "venue", "address"))
    if value:
        return value

    for line in lines:
        match = re.search(
            r"\b(?:at|@)\s+(.{3,120})$",
            line,
            re.IGNORECASE,
        )
        if match:
            candidate = match.group(1).strip(" .|,-")
            if not re.search(r"\b(?:am|pm)\b", candidate, re.IGNORECASE):
                return candidate

    location_terms = re.compile(
        r"\b(?:street|st\.?|avenue|ave\.?|road|rd\.?|drive|dr\.?|"
        r"boulevard|blvd\.?|suite|ste\.?|tucson|phoenix|mesa|tempe|"
        r"scottsdale|chandler|gilbert|arizona|az)\b",
        re.IGNORECASE,
    )

    for line in lines:
        if (
            location_terms.search(line)
            and not _extract_date(line)
            and not _extract_time(line)
        ):
            return line.strip()

    return None


def _extract_event(lines):
    value = _extract_labeled(lines, ("event", "event name", "name", "title"))
    if value:
        return value

    keywords = re.compile(
        r"\b(?:event|party|festival|concert|mixer|brunch|gala|meetup|"
        r"social|night|day party|showcase|celebration|networking|expo|"
        r"conference|workshop|fundraiser|kickback)\b",
        re.IGNORECASE,
    )

    for line in lines[:15]:
        if (
            keywords.search(line)
            and not _extract_date(line)
            and not _extract_time(line)
        ):
            return line.strip(" -:|•")

    for line in lines[:10]:
        if (
            len(line) >= 4
            and not _extract_date(line)
            and not _extract_time(line)
            and not re.search(
                r"\b(?:location|venue|address|doors|tickets?|price|"
                r"admission|www\.|https?://)\b",
                line,
                re.IGNORECASE,
            )
        ):
            return line.strip(" -:|•")

    return None


def _parse_fields(text):
    lines = _clean_lines(text)
    full = "\n".join(lines)

    fields = {
        "event": _extract_event(lines),
        "date": _extract_date(full),
        "time": _extract_time(full),
        "location": _extract_location(lines),
        "price": _extract_price(full),
        "website": _extract_website(full),
    }

    # Keep OCR-detected Event Name and Price. The member reviews and
    # confirms these values, and only genuinely missing fields are requested.
    return fields


# ==========================================================
# DISPLAY / MEMBER CONFIRMATION
# ==========================================================

def _missing(fields):
    return [key for key in REQUIRED_FIELDS if not fields.get(key)]


def _format_fields(fields):
    lines = []

    for key in FIELD_ORDER:
        value = fields.get(key)
        if key == "date" and value:
            parsed_date = _parse_event_date(value)
            if parsed_date:
                value = f"{parsed_date.strftime('%B')} {parsed_date.day}, {parsed_date.year}"
        if key == "website" and value:
            safe = html.escape(str(value), quote=True)
            visible = html.escape(str(value))
            lines.append(f'{FIELD_LABELS[key]}: <a href="{safe}">{visible}</a>')
        else:
            lines.append(
                f"{FIELD_LABELS[key]}: "
                f"{html.escape(str(value)) if value else '❌ Missing'}"
            )

    return "\n".join(lines)


def _member_keyboard(submission_id, website_missing=False):
    buttons = [
        [
            InlineKeyboardButton(
                "✏️ EDIT / FILL IN",
                callback_data=f"event_ocr_edit_{submission_id}",
            )
        ]
    ]

    if website_missing:
        buttons.append(
            [
                InlineKeyboardButton(
                    "🌐 ENTER WEBSITE",
                    callback_data=f"event_ocr_website_{submission_id}",
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                "✅ CONFIRM & SUBMIT",
                callback_data=f"event_ocr_confirm_{submission_id}",
            )
        ]
    )

    return InlineKeyboardMarkup(buttons)


def _admin_keyboard(submission_id, approved=False):
    rows = []
    for key in FIELD_ORDER:
        rows.append([
            InlineKeyboardButton(
                f"✏️ {FIELD_LABELS[key]}",
                callback_data=f"event_ocr_admin_edit_{key}_{submission_id}",
            )
        ])
    rows.append([
        InlineKeyboardButton(
            f"🗑️ REMOVE SUBMISSION #{submission_id}",
            callback_data=f"event_ocr_admin_remove_{submission_id}",
        )
    ])
    if not approved:
        rows.append([
            InlineKeyboardButton("✅ APPROVE", callback_data=f"event_ocr_admin_approve_{submission_id}"),
            InlineKeyboardButton("❌ DENY", callback_data=f"event_ocr_admin_deny_{submission_id}"),
        ])
    return InlineKeyboardMarkup(rows)



async def _prompt_next_missing(context, user_id, submission_id):
    row = _get_submission(submission_id)
    if not row or row["user_id"] != user_id:
        return

    fields = _fields(row)
    missing = _missing(fields)

    if not missing:
        _update_submission(submission_id, status="awaiting_confirmation")
        await context.bot.send_message(
            chat_id=EVENT_CHAT_ID,
            message_thread_id=EVENT_TOPIC_ID,
            text=(
                "🔎 <b>VERIFY EVENT INFORMATION</b>\n\n"
                + _format_fields(fields)
                + "\n\nEverything required is present. "
                  "Review it and tap <b>CONFIRM &amp; SUBMIT</b>."
            ),            parse_mode="HTML",
            reply_markup=_member_keyboard(submission_id, website_missing=not fields.get("website")),
        )
        return

    field = missing[0]
    context.user_data["event_ocr_submission_id"] = int(submission_id)
    context.user_data["event_ocr_waiting_for"] = field

    prompts = {
        "event": "🎉 <b>Event Name</b>\n\nPlease enter the name/title of the Event.",
        "date": "📅 <b>Date</b>\n\nPlease enter the Event date.",
        "time": "⏰ <b>Time</b>\n\nPlease enter the Event start time (and end time if applicable).",
        "location": "📍 <b>Location</b>\n\nPlease enter the Event venue/location.",
        "price": (
            "💵 <b>Price</b>\n\n"
            "Please enter the full pricing information. "
            "You may enter multiple prices, early-bird pricing, promo codes, "
            "or a pricing table. If it is free, type <b>Free</b>."
        ),
    }

    await context.bot.send_message(
        chat_id=EVENT_CHAT_ID,
        message_thread_id=EVENT_TOPIC_ID,
        text=(
            "⚠️ <b>EVENT INFORMATION MISSING</b>\n\n"
            + _format_fields(fields)
            + "\n\n"
            + prompts[field]
        ),
        parse_mode="HTML",
    )


async def _send_to_admins(context, submission_id):
    row = _get_submission(submission_id)
    if not row:
        return False

    fields = _fields(row)
    if _missing(fields):
        return False

    submitter = (
        f"@{row['username']}"
        if row["username"]
        else (row["first_name"] or str(row["user_id"]))
    )

    try:
        caption = (
            "🎟️ <b>EVENT FLYER — PENDING ADMIN APPROVAL</b>\n\n"
            f"Submitted by: {html.escape(submitter)}"
        )

        if row["media_type"] == "photo":
            media = await context.bot.send_photo(
                chat_id=ADMIN_GROUP_ID,
                photo=row["file_id"],
                caption=caption,
                parse_mode="HTML",
            )
        else:
            media = await context.bot.send_video(
                chat_id=ADMIN_GROUP_ID,
                video=row["file_id"],
                caption=caption,
                parse_mode="HTML",
            )

        details = await context.bot.send_message(
            chat_id=ADMIN_GROUP_ID,
            text=(
                "🔎 <b>EVENT SUBMISSION</b>\n\n"
                + _format_fields(fields)
                + f"\n\nSubmitted by: {html.escape(submitter)}\n\n"
                "All required fields are present. Final decision requires admin approval."
            ),
            parse_mode="HTML",
            reply_markup=_admin_keyboard(submission_id, approved=False),
        )

        _update_submission(
            submission_id,
            status="pending_admin",
            admin_message_id=media.message_id,
            admin_details_message_id=details.message_id,
        )
        logger.info(
            "Independent Event submission sent to admin group | submission=%s",
            submission_id,
        )
        return True

    except Exception:
        logger.exception(
            "Independent Event admin delivery failed | submission=%s",
            submission_id,
        )
        _update_submission(submission_id, status="admin_send_failed")
        return False


# ==========================================================
# PRIVATE EVENT EDIT FLOW
# ==========================================================

async def _event_bot_username(context):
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
        logger.exception("Could not resolve Event bot username")
    return None


async def _delete_public_edit_prompt(context):
    job = context.job
    data = job.data or {}
    message_id = data.get("message_id")
    if not message_id:
        return

    try:
        await context.bot.delete_message(
            chat_id=EVENT_CHAT_ID,
            message_id=int(message_id),
        )
        logger.info("Deleted Event flyer received message | message=%s", message_id)
    except TelegramError:
        logger.info("Event flyer received message already gone | message=%s", message_id)
    except Exception:
        logger.exception("Could not delete Event flyer received message | message=%s", message_id)


async def _schedule_public_edit_prompt_cleanup(context, message):
    if not message or not getattr(context, "job_queue", None):
        return
    context.job_queue.run_once(
        _delete_public_edit_prompt,
        when=300,
        data={"message_id": message.message_id},
        name=f"event-flyer-received-cleanup:{message.message_id}",
    )


async def _send_public_edit_prompt(context, submission_id):
    username = await _event_bot_username(context)
    if not username:
        sent = await context.bot.send_message(
            chat_id=EVENT_CHAT_ID,
            message_thread_id=EVENT_TOPIC_ID,
            text=(
                "📸 <b>EVENT FLYER RECEIVED</b>\n\n"
                "The flyer was captured and OCR is complete. "
                "Please open the Melanated AZ Bot privately to edit/fill in "
                "the Event information."
            ),
            parse_mode="HTML",
        )
        await _schedule_public_edit_prompt_cleanup(context, sent)
        return

    url = f"https://t.me/{username}?start=eventocr_{submission_id}"
    sent = await context.bot.send_message(
        chat_id=EVENT_CHAT_ID,
        message_thread_id=EVENT_TOPIC_ID,
        text=(
            "📸 <b>EVENT FLYER RECEIVED</b>\n\n"
            "The flyer was captured and OCR is complete. "
            "Tap the button below to open the <b>Melanated AZ Bot</b> "
            "privately and edit/fill in the Event information.\n\n"
            "Nothing will be posted publicly until you confirm it and an admin approves it."
        ),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📝 OPEN MELANATED AZ BOT — EDIT FLYER", url=url)]]
        ),
    )
    await _schedule_public_edit_prompt_cleanup(context, sent)


async def _send_private_event_editor(context, user_id, submission_id):
    row = _get_submission(submission_id)
    if not row or int(row["user_id"]) != int(user_id):
        await context.bot.send_message(
            chat_id=user_id,
            text="⚠️ I couldn't find that Event submission. Please resend the flyer in the Events topic.",
        )
        return True

    if row["status"] not in {"member_input", "awaiting_confirmation"}:
        await context.bot.send_message(
            chat_id=user_id,
            text="⚠️ That Event submission is no longer editable.",
        )
        return True

    fields = _fields(row)
    missing = _missing(fields)
    context.user_data["event_ocr_submission_id"] = int(submission_id)
    if missing:
        context.user_data["event_ocr_waiting_for"] = missing[0]
    else:
        context.user_data.pop("event_ocr_waiting_for", None)

    caption = (
        "📝 <b>EDIT YOUR EVENT FLYER</b>\n\n"
        + _format_fields(fields)
        + "\n\nReview the information below. I will ask only for information that is missing."
    )

    try:
        if row["media_type"] == "photo":
            await context.bot.send_photo(
                chat_id=user_id,
                photo=row["file_id"],
                caption=caption,
                parse_mode="HTML",
                reply_markup=_member_keyboard(submission_id, website_missing=not fields.get("website")),
            )
        else:
            await context.bot.send_video(
                chat_id=user_id,
                video=row["file_id"],
                caption=caption,
                parse_mode="HTML",
                reply_markup=_member_keyboard(submission_id, website_missing=not fields.get("website")),
            )
    except TelegramError:
        logger.exception("Could not send Event flyer to private bot chat | submission=%s", submission_id)
        await context.bot.send_message(
            chat_id=user_id,
            text=caption,
            parse_mode="HTML",
            reply_markup=_member_keyboard(submission_id, website_missing=not fields.get("website")),
        )

    if missing:
        prompts = {
            "event": "🎉 <b>Event Name</b>\n\nPlease enter the name/title of the Event.",
            "date": "📅 <b>Date</b>\n\nPlease enter the Event date.",
            "time": "⏰ <b>Time</b>\n\nPlease enter the Event start time (and end time if applicable).",
            "location": "📍 <b>Location</b>\n\nPlease enter the Event venue/location.",
            "price": (
                "💵 <b>Price</b>\n\n"
                "Please enter the full pricing information. "
                "You may enter multiple prices, early-bird pricing, promo codes, "
                "or a pricing table. If it is free, type <b>Free</b>."
            ),
            "website": (
                "🌐 <b>Website</b>\n\n"
                "OCR did not find a website on this flyer. "
                "Please enter the website manually. "
                "You can enter a full URL or a domain such as example.com. "
                "This field is optional; tap <b>CONFIRM &amp; SUBMIT</b> "
                "if the event has no website."
            ),
        }
        await context.bot.send_message(
            chat_id=user_id,
            text=prompts[missing[0]],
            parse_mode="HTML",
        )
    else:
        _update_submission(submission_id, status="awaiting_confirmation")

    return True


async def handle_event_start(update, context):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or message.chat.type != "private":
        return

    args = getattr(context, "args", None) or []
    if not args:
        return

    token = args[0].lower()

    if token.startswith("eventadmin_"):
        try:
            submission_id = int(token.split("_", 1)[1])
        except (ValueError, IndexError):
            return

        try:
            from admin import is_admin
            if not await is_admin(user.id, context):
                await message.reply_text("⛔ You are not authorized to edit Events.")
                return
        except Exception:
            logger.exception("Event OCR admin start authorization failed")
            await message.reply_text("⛔ Unable to verify admin access.")
            return

        row = _get_submission(submission_id)
        if not row or row["status"] != "pending_admin":
            await message.reply_text("⚠️ This Event is no longer pending admin approval.")
            return

        fields = _fields(row)
        context.user_data["event_ocr_admin_submission_id"] = submission_id
        context.user_data["event_ocr_admin_waiting_for"] = FIELD_ORDER[0]
        await message.reply_text(
            "✏️ <b>ADMIN EVENT EDIT</b>\n\n"
            + _format_fields(fields)
            + "\n\nEnter the corrected <b>Event Name</b>. "
              "I will then walk you through Date, Time, Location, Price, and Website.",
            parse_mode="HTML",
        )
        raise ApplicationHandlerStop

    if not token.startswith("eventocr_"):
        return

    try:
        submission_id = int(token.split("_", 1)[1])
    except (ValueError, IndexError):
        return

    await _send_private_event_editor(context, user.id, submission_id)
    raise ApplicationHandlerStop


# ==========================================================
# MEDIA INTERCEPTION
# ==========================================================

async def _process_media(update, context):
    message = update.effective_message

    if not _is_events_topic(message):
        return False

    if not message.photo and not message.video:
        return False

    logger.info(
        "EVENT OCR RECEIVED | chat=%s | topic=%s | message=%s | media=%s | user=%s",
        message.chat_id,
        getattr(message, "message_thread_id", None),
        message.message_id,
        "photo" if message.photo else "video",
        update.effective_user.id if update.effective_user else None,
    )

    user = update.effective_user
    if not user or user.is_bot:
        return True

    submission_id = None

    try:
        if message.photo:
            image_bytes, file_id, media_type = await _download_photo(message)
            ocr_text = _ocr_image(image_bytes)
        else:
            image_bytes, file_id, media_type = await _download_video_thumbnail(message)
            ocr_text = _ocr_image(image_bytes) if image_bytes else ""
            if message.caption:
                ocr_text = "\n".join(
                    value for value in (ocr_text, message.caption) if value
                )

        if message.photo and message.caption:
            ocr_text = "\n".join(
                value for value in (ocr_text, message.caption) if value
            )

        fields = _parse_fields(ocr_text)
        submission_id = _save_submission(
            user,
            message,
            media_type,
            file_id,
            fields,
        )

        # Remove the raw flyer from the public topic while it is pending.
        try:
            await message.delete()
        except TelegramError:
            logger.warning(
                "Could not delete pending Event flyer | message=%s",
                message.message_id,
            )

        # If the member has already started the Melanated AZ Bot, open the
        # private editor immediately. Telegram does not allow a bot to start
        # a private conversation with a user who has never opened it, so the
        # public deep-link prompt remains the fallback for first-time users.
        private_editor_opened = False
        try:
            private_editor_opened = bool(
                await _send_private_event_editor(
                    context,
                    user.id,
                    submission_id,
                )
            )
        except TelegramError:
            logger.info(
                "Event private editor unavailable; using public deep link | user=%s | submission=%s",
                user.id,
                submission_id,
            )
        except Exception:
            logger.exception(
                "Event private editor attempt failed | user=%s | submission=%s",
                user.id,
                submission_id,
            )

        # Keep the member workflow private whenever Telegram allows it.
        # Only show the public Events-topic deep-link fallback when the bot
        # cannot open the private editor (for example, the member has never
        # started the bot).
        if not private_editor_opened:
            await _send_public_edit_prompt(
                context,
                submission_id,
            )

        logger.info(
            "Independent Event flyer captured | submission=%s | user=%s | "
            "ocr_chars=%s | fields=%s | missing=%s | private_editor=%s | "
            "public_fallback=%s",
            submission_id,
            user.id,
            len(ocr_text or ""),
            fields,
            _missing(fields),
            private_editor_opened,
            not private_editor_opened,
        )

        return True

    except Exception:
        logger.exception(
            "Independent Event flyer processing failed | submission=%s",
            submission_id,
        )

        try:
            await context.bot.send_message(
                chat_id=EVENT_CHAT_ID,
                message_thread_id=EVENT_TOPIC_ID,
                text=(
                    "⚠️ <b>I couldn't process that Event flyer.</b>\n\n"
                    "Please resend the flyer. If OCR cannot read it, "
                    "I will ask you for the Event Name, Date, Time, "
                    "Location, and Price manually."
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass

        return True


async def handle_event_photo(update, context):
    handled = await _process_media(update, context)
    if handled:
        logger.info("EVENT OCR PHOTO HANDLER CLAIMED | message=%s", update.effective_message.message_id)
        raise ApplicationHandlerStop


async def handle_event_video(update, context):
    handled = await _process_media(update, context)
    if handled:
        logger.info("EVENT OCR VIDEO HANDLER CLAIMED | message=%s", update.effective_message.message_id)
        raise ApplicationHandlerStop


# ==========================================================
# MEMBER TEXT / CALLBACKS
# ==========================================================

async def handle_event_text(update, context):
    message = update.effective_message
    if not message:
        return

    is_private = message.chat.type == "private"
    if not is_private and not _is_events_topic(message):
        return

    admin_submission_id = context.user_data.get("event_ocr_admin_submission_id")
    admin_field = context.user_data.get("event_ocr_admin_waiting_for")

    if is_private and admin_submission_id and admin_field:
        try:
            from admin import is_admin
            if not await is_admin(update.effective_user.id, context):
                context.user_data.pop("event_ocr_admin_submission_id", None)
                context.user_data.pop("event_ocr_admin_waiting_for", None)
                return
        except Exception:
            logger.exception("Event OCR admin edit authorization failed")
            return

        row = _get_submission(int(admin_submission_id))
        if not row or row["status"] not in {"pending_admin", "approved"}:
            context.user_data.pop("event_ocr_admin_submission_id", None)
            context.user_data.pop("event_ocr_admin_waiting_for", None)
            await message.reply_text("⚠️ This Event is no longer editable.")
            raise ApplicationHandlerStop

        value = message.text.strip()
        if not value:
            return

        fields = _fields(row)
        fields[admin_field] = value
        was_approved = row["status"] == "approved"
        _update_submission(
            int(admin_submission_id),
            fields=fields,
            status="approved" if was_approved else "pending_admin",
        )
        context.user_data.pop("event_ocr_admin_submission_id", None)
        context.user_data.pop("event_ocr_admin_waiting_for", None)

        if was_approved:
            await _republish_events_in_date_order(context, force=True)
            await _refresh_admin_details(context, int(admin_submission_id), approved=True)
        else:
            await _refresh_admin_details(context, int(admin_submission_id))

        await message.reply_text(
            "✅ <b>EVENT FIELD UPDATED</b>\n\n"
            + _format_fields(fields)
            + (
                "\n\nThe approved Event was updated and republished."
                if was_approved
                else "\n\nThe Event remains pending admin approval."
            ),
            parse_mode="HTML",
        )
        raise ApplicationHandlerStop

    submission_id = context.user_data.get("event_ocr_submission_id")
    field = context.user_data.get("event_ocr_waiting_for")

    # Recover the active Event submission if Telegram/user_data was lost
    # during the private handoff or a bot restart.
    if not submission_id:
        latest = _latest_editable_submission(update.effective_user.id) if update.effective_user else None
        if latest:
            submission_id = int(latest["id"])
            context.user_data["event_ocr_submission_id"] = submission_id
            if not field:
                fields = _fields(latest)
                missing = _missing(fields)
                if missing:
                    field = missing[0]
                    context.user_data["event_ocr_waiting_for"] = field
            logger.info(
                "Recovered Event OCR member state | submission=%s | user=%s | field=%s",
                submission_id,
                update.effective_user.id if update.effective_user else None,
                field,
            )

    if not submission_id or not field or not message.text:
        logger.info(
            "Ignored text with no active Event OCR state | user=%s | private=%s",
            update.effective_user.id if update.effective_user else None,
            is_private,
        )
        return

    row = _get_submission(int(submission_id))
    user = update.effective_user

    if (
        not row
        or not user
        or row["user_id"] != user.id
        or row["status"] not in {"member_input", "awaiting_confirmation"}
    ):
        context.user_data.pop("event_ocr_submission_id", None)
        context.user_data.pop("event_ocr_waiting_for", None)
        return

    value = message.text.strip()
    if not value:
        return

    fields = _fields(row)
    logger.info(
        "Event OCR member field received | submission=%s | user=%s | field=%s",
        submission_id,
        user.id,
        field,
    )
    fields[field] = value
    _update_submission(
        submission_id,
        fields=fields,
        status="member_input",
    )

    context.user_data.pop("event_ocr_waiting_for", None)
    if is_private:
        await _send_private_event_editor(
            context,
            user.id,
            int(submission_id),
        )
    else:
        # Never collect Event details publicly in the Events topic.
        # Re-open the private editor instead; if the user has not started
        # the bot yet, the private editor will fail and the public deep-link
        # fallback can be used.
        try:
            opened = await _send_private_event_editor(
                context,
                user.id,
                int(submission_id),
            )
        except Exception:
            logger.exception(
                "Could not reopen private Event editor | submission=%s | user=%s",
                submission_id,
                user.id,
            )
            opened = False
        if not opened:
            await _send_public_edit_prompt(
                context,
                int(submission_id),
            )
    raise ApplicationHandlerStop


async def handle_event_member_callback(update, context):
    query = update.callback_query
    user = update.effective_user

    if not query or not user:
        return

    match = re.fullmatch(
        r"event_ocr_(edit|website|confirm)_(\d+)",
        query.data or "",
    )
    if not match:
        return

    action = match.group(1)
    submission_id = int(match.group(2))
    row = _get_submission(submission_id)

    if not row or row["user_id"] != user.id:
        await query.answer(
            "This Event submission is not yours.",
            show_alert=True,
        )
        return

    if row["status"] not in {"member_input", "awaiting_confirmation"}:
        await query.answer(
            "This submission is no longer editable.",
            show_alert=True,
        )
        return

    fields = _fields(row)

    if match.group(1) == "website":
        context.user_data["event_ocr_submission_id"] = submission_id
        context.user_data["event_ocr_waiting_for"] = "website"
        await query.answer()
        await query.message.reply_text(
            "🌐 <b>Website</b>\n\n"
            "OCR did not find a website on this flyer. "
            "Please enter the website manually. "
            "You can enter a full URL or a domain such as example.com.",
            parse_mode="HTML",
        )
        return

    if match.group(1) == "edit":
        context.user_data["event_ocr_submission_id"] = submission_id
        context.user_data["event_ocr_waiting_for"] = "event"
        await query.answer()
        if query.message.chat.type == "private":
            await query.message.reply_text(
                "✏️ <b>EDIT EVENT</b>\n\n"
                + _format_fields(fields)
                + "\n\nPlease enter the <b>Event Name</b>.",
                parse_mode="HTML",
            )
        else:
            await query.message.reply_text(
                "✏️ <b>EDIT EVENT</b>\n\n"
                "Please use the private Melanated AZ Bot chat to edit the Event.",
                parse_mode="HTML",
            )
        return

    missing = _missing(fields)
    if missing:
        context.user_data["event_ocr_submission_id"] = submission_id
        context.user_data["event_ocr_waiting_for"] = missing[0]
        await query.answer(
            "Some required information is still missing.",
            show_alert=True,
        )
        if query.message.chat.type == "private":
            await _send_private_event_editor(
                context,
                user.id,
                submission_id,
            )
        else:
            await _prompt_next_missing(
                context,
                user.id,
                submission_id,
            )
        return

    await query.answer("Submitting to admins...")
    ok = await _send_to_admins(context, submission_id)

    if not ok:
        await query.answer(
            "I couldn't send the Event to the admins. Please try again.",
            show_alert=True,
        )
        return

    context.user_data.pop("event_ocr_submission_id", None)
    context.user_data.pop("event_ocr_waiting_for", None)

    try:
        await query.message.edit_text(
            "✅ <b>EVENT SUBMITTED FOR ADMIN APPROVAL</b>\n\n"
            + _format_fields(fields)
            + "\n\nThe flyer is now with the admins. "
              "It will only be posted publicly if approved.",
            parse_mode="HTML",
        )
    except Exception:
        pass


async def _refresh_admin_details(context, submission_id, approved=False):
    row = _get_submission(submission_id)
    if not row or not row["admin_details_message_id"]:
        return

    fields = _fields(row)
    submitter = (
        f"@{row['username']}"
        if row["username"]
        else (row["first_name"] or str(row["user_id"]))
    )
    try:
        await context.bot.edit_message_text(
            chat_id=ADMIN_GROUP_ID,
            message_id=int(row["admin_details_message_id"]),
            text=(
                "🔎 <b>EVENT SUBMISSION</b>\n\n"
                + _format_fields(fields)
                + f"\n\nSubmitted by: {html.escape(submitter)}\n\n"
                "Review the updated fields and approve or deny."
            ),
            parse_mode="HTML",
            reply_markup=_admin_keyboard(submission_id),
        )
    except Exception:
        logger.exception("Could not refresh Event admin details | submission=%s", submission_id)


# ==========================================================
# ADMIN APPROVAL
# ==========================================================

async def _remove_approved_event(context, submission_id):
    """Remove an active Event submission and any associated copies."""
    row = _get_submission(submission_id)
    if not row:
        return False

    removable = {
        "approved", "pending_admin", "member_input",
        "awaiting_confirmation", "admin_send_failed", "expired",
    }
    if row["status"] not in removable:
        return False

    # Explicitly clear the public Event pin before deleting the flyer.
    # Telegram pin state must be handled separately from message deletion.
    published_message_id = row["published_message_id"]
    if published_message_id:
        try:
            await context.bot.unpin_chat_message(
                chat_id=EVENT_CHAT_ID,
                message_id=int(published_message_id),
            )
            logger.info(
                "Event flyer unpinned before removal | submission=%s | message=%s",
                submission_id,
                published_message_id,
            )
        except TelegramError:
            # Already unpinned / not pinned / permission edge case should not
            # prevent the requested Event removal.
            logger.info(
                "Event flyer pin already cleared or could not be cleared | submission=%s | message=%s",
                submission_id,
                published_message_id,
            )

    for chat_id, message_id in (
        (EVENT_CHAT_ID, row["published_message_id"]),
        (ADMIN_GROUP_ID, row["admin_message_id"]),
        (ADMIN_GROUP_ID, row["admin_details_message_id"]),
    ):
        if message_id:
            try:
                await context.bot.delete_message(
                    chat_id=chat_id,
                    message_id=int(message_id),
                )
            except TelegramError:
                logger.info(
                    "Event copy already gone | submission=%s | message=%s",
                    submission_id,
                    message_id,
                )

    with _db() as conn:
        conn.execute(
            "DELETE FROM event_submissions WHERE id=?",
            (int(submission_id),),
        )
        conn.commit()

    logger.info(
        "Event submission removed | submission=%s | previous_status=%s",
        submission_id,
        row["status"],
    )
    return True


def _admin_date_calendar(submission_id, year, month):
    """Build an admin-only inline calendar for selecting an event date."""
    month = max(1, min(12, int(month)))
    year = max(2020, min(2100, int(year)))
    prev_year, prev_month = (year, month - 1) if month > 1 else (year - 1, 12)
    next_year, next_month = (year, month + 1) if month < 12 else (year + 1, 1)
    rows = [
        [
            InlineKeyboardButton("◀️", callback_data=f"event_ocr_admin_calendar_{submission_id}_{prev_year}_{prev_month}"),
            InlineKeyboardButton(f"{calendar.month_name[month]} {year}", callback_data=f"event_ocr_admin_calendar_{submission_id}_{year}_{month}"),
            InlineKeyboardButton("▶️", callback_data=f"event_ocr_admin_calendar_{submission_id}_{next_year}_{next_month}"),
        ],
        [InlineKeyboardButton(day, callback_data=f"event_ocr_admin_calendar_{submission_id}_{year}_{month}") for day in ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")],
    ]
    for week in calendar.monthcalendar(year, month):
        row = []
        for day in week:
            if day:
                chosen = datetime(year, month, day).date()
                row.append(InlineKeyboardButton(str(day), callback_data=f"event_ocr_admin_day_{submission_id}_{chosen.strftime('%Y%m%d')}"))
            else:
                row.append(InlineKeyboardButton("·", callback_data=f"event_ocr_admin_calendar_{submission_id}_{year}_{month}"))
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def handle_event_admin_callback(update, context):
    query = update.callback_query
    user = update.effective_user

    if not query or not user:
        return

    data = query.data or ""
    if data == "event_ocr_admin_calendar_noop":
        await query.answer()
        return
    match = re.fullmatch(
        r"event_ocr_admin_(edit|calendar|day|remove(?:_confirm|_cancel)?|approve|deny)(?:_(event|date|time|location|price|website))?_(\d+)(?:_(\d{4})_(\d{1,2})|_(\d{8}))?",
        data,
    )
    if not match:
        return

    action = match.group(1)
    field_name = match.group(2)
    submission_id = int(match.group(3))
    calendar_year = int(match.group(4)) if match.group(4) else None
    calendar_month = int(match.group(5)) if match.group(5) else None
    selected_day = match.group(6)

    try:
        from admin import is_admin

        if not await is_admin(user.id, context):
            await query.answer("⛔ You are not authorized.", show_alert=True)
            return
    except Exception:
        logger.exception("Independent Event admin authorization failed")
        await query.answer("⛔ Unable to verify admin access.", show_alert=True)
        return

    row = _get_submission(submission_id)

    if not row:
        await query.answer("Event submission not found.", show_alert=True)
        return

    if action == "calendar":
        if row["status"] not in {"pending_admin", "approved", "expired", "member_input", "awaiting_confirmation", "admin_send_failed"}:
            await query.answer("This Event is no longer editable.", show_alert=True)
            return
        now = datetime.now(ARIZONA_TZ)
        await query.answer()
        await query.edit_message_text(
            "📅 <b>SELECT EVENT DATE</b>\nChoose the correct date.",
            parse_mode="HTML",
            reply_markup=_admin_date_calendar(submission_id, calendar_year or now.year, calendar_month or now.month),
        )
        return

    if action == "day":
        if row["status"] not in {"pending_admin", "approved", "expired", "member_input", "awaiting_confirmation", "admin_send_failed"}:
            await query.answer("This Event is no longer editable.", show_alert=True)
            return
        try:
            chosen = datetime.strptime(selected_day or "", "%Y%m%d").date()
        except ValueError:
            await query.answer("Invalid calendar date.", show_alert=True)
            return
        fields = _fields(row)
        fields["date"] = f"{chosen.strftime('%B')} {chosen.day}, {chosen.year}"
        new_status = "approved" if row["status"] == "expired" else row["status"]
        _update_submission(submission_id, fields=fields, status=new_status)
        await query.answer("Event date saved.")
        if new_status == "approved":
            await _republish_events_in_date_order(context)
        await query.edit_message_text(
            "✅ <b>EVENT DATE UPDATED</b>\n\n" + _format_fields(fields),
            parse_mode="HTML",
            reply_markup=_admin_keyboard(submission_id, approved=(new_status == "approved")),
        )
        return

    if action == "remove":
        if row["status"] not in {"approved", "pending_admin", "member_input", "awaiting_confirmation", "admin_send_failed", "expired"}:
            await query.answer("This Event submission cannot be removed.", show_alert=True)
            return

        fields = _fields(row)
        await query.answer()
        try:
            await query.edit_message_text(
                "⚠️ <b>REMOVE APPROVED EVENT?</b>\n\n"
                + _format_fields(fields)
                + "\n\nThis will permanently remove the Event submission and any published/admin copies associated with it.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("🗑️ YES, REMOVE EVENT", callback_data=f"event_ocr_admin_remove_confirm_{submission_id}"),
                    ],
                    [
                        InlineKeyboardButton("↩️ CANCEL", callback_data=f"event_ocr_admin_remove_cancel_{submission_id}"),
                    ],
                ]),
            )
        except Exception:
            pass
        return

    if action == "remove_confirm":
        if row["status"] not in {"approved", "pending_admin", "member_input", "awaiting_confirmation", "admin_send_failed", "expired"}:
            await query.answer("This Event submission is no longer removable.", show_alert=True)
            return
        fields = _fields(row)
        if await _remove_approved_event(context, submission_id):
            await _republish_events_in_date_order(context)
            await query.answer("Event removed.")
            try:
                await query.edit_message_text(
                    "🗑️ <b>EVENT REMOVED</b>\n\n" + _format_fields(fields),
                    parse_mode="HTML",
                )
            except Exception:
                pass
        else:
            await query.answer("Event could not be removed.", show_alert=True)
        return

    if action == "remove_cancel":
        await query.answer("Removal cancelled.")
        try:
            await query.edit_message_text(
                "✅ <b>EVENT REMOVAL CANCELLED</b>\n\n"
                + _format_fields(row and _fields(row) or {}),
                parse_mode="HTML",
                reply_markup=_admin_keyboard(submission_id, approved=True),
            )
        except Exception:
            pass
        return

    if action == "edit":
        if row["status"] not in {
            "pending_admin",
            "approved",
            "member_input",
            "awaiting_confirmation",
            "admin_send_failed",
            "expired",
        }:
            await query.answer("This Event is no longer editable.", show_alert=True)
            return

        if field_name:
            if field_name == "date":
                now = datetime.now(ARIZONA_TZ)
                await query.answer("Opening date calendar...")
                try:
                    await context.bot.send_message(
                        chat_id=user.id,
                        text="📅 <b>EDIT EVENT DATE</b>\nSelect the correct date below.",
                        parse_mode="HTML",
                        reply_markup=_admin_date_calendar(submission_id, now.year, now.month),
                    )
                except TelegramError:
                    await query.answer("I couldn't message you privately. Start the Melanated AZ Bot first, then try again.", show_alert=True)
                return
            context.user_data["event_ocr_admin_submission_id"] = submission_id
            context.user_data["event_ocr_admin_waiting_for"] = field_name
            await query.answer(f"Editing {FIELD_LABELS[field_name]}...")
            try:
                await context.bot.send_message(
                    chat_id=user.id,
                    text=(
                        f"✏️ <b>{FIELD_LABELS[field_name]}</b>\n\n"
                        "Enter the corrected value for this field."
                    ),
                    parse_mode="HTML",
                )
            except TelegramError:
                context.user_data.pop("event_ocr_admin_submission_id", None)
                context.user_data.pop("event_ocr_admin_waiting_for", None)
                await query.answer(
                    "I couldn't message you privately. Start the Melanated AZ Bot first, then try again.",
                    show_alert=True,
                )
            return

        await query.answer("Use the individual field buttons to edit this Event.")
        return

    if row["status"] != "pending_admin":
        await query.answer("This Event has already been processed.", show_alert=True)
        return

    fields = _fields(row)

    if action == "deny":
        _update_submission(submission_id, status="denied")
        await query.answer("Event denied.")
        try:
            await query.edit_message_text(
                "❌ <b>EVENT DENIED</b>\n\n" + _format_fields(fields),
                parse_mode="HTML",
            )
        except Exception:
            pass
        await _notify_submitter(
            context,
            row,
            "❌ Your Event flyer was not approved by the admins.",
        )
        return

    await query.answer("Publishing Event...")
    try:
        _update_submission(submission_id, status="approved")
        await _republish_events_in_date_order(context, force=True)
        try:
            await query.edit_message_text(
                "✅ <b>EVENT APPROVED & PUBLISHED</b>\n\n"
                + _format_fields(fields)
                + "\n\n✏️ Use the buttons below to edit any field after approval.",
                parse_mode="HTML",
                reply_markup=_admin_keyboard(submission_id, approved=True),
            )
        except Exception:
            pass
        await _notify_submitter(
            context,
            row,
            "✅ Your Event flyer was approved and posted in the Events topic.",
        )
        logger.info("Independent Event approved | submission=%s", submission_id)
    except Exception:
        logger.exception("Independent Event publication failed | submission=%s", submission_id)
        _update_submission(submission_id, status="pending_admin")
        await query.answer("Publishing failed. Check the Render logs.", show_alert=True)


async def _notify_submitter(context, row, text):
    try:
        await context.bot.send_message(
            chat_id=row["user_id"],
            text=text,
        )
    except TelegramError:
        logger.info(
            "Could not DM Event submitter | user_id=%s",
            row["user_id"],
        )


# ==========================================================
# CHRONOLOGICAL PUBLICATION
# ==========================================================

def _parse_event_date(raw):
    raw = str(raw or "").strip()
    if not raw:
        return None

    # Normalize ordinal suffixes attached directly to a day number:
    # 1st, 2nd, 3rd, 21st. The previous word-boundary expression missed these.
    cleaned = re.sub(r"(?i)(?<=\d)(st|nd|rd|th)\b", "", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"(?i)^date\s*[:\-]?\s*", "", cleaned).strip()

    # Remove a leading weekday commonly included in manually entered dates.
    cleaned = re.sub(
        r"(?i)^(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|"
        r"Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)\s*,?\s*",
        "",
        cleaned,
    ).strip()

    # If a date field contains a range or extra details, use its first date.
    month_names = (
        r"January|February|March|April|May|June|July|August|September|October|"
        r"November|December|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
    )
    month_match = re.search(
        rf"(?i)\b({month_names})\s+(\d{{1,2}})(?:\s*[-–—]|\s+to\b|\s+through\b|,)",
        cleaned,
    )
    if month_match:
        tail = cleaned[month_match.end():]
        year_match = re.search(r"\b(20\d{2}|19\d{2})\b", tail)
        if year_match:
            year = int(year_match.group(1))
        else:
            today = datetime.now(ARIZONA_TZ).date()
            year = today.year
            for month_format in ("%B %d %Y", "%b %d %Y"):
                try:
                    candidate_date = datetime.strptime(f"{month_match.group(1)} {month_match.group(2)} {year}", month_format).date()
                    if candidate_date < today:
                        year += 1
                    break
                except ValueError:
                    continue
        candidate = f"{month_match.group(1)} {month_match.group(2)}, {year}"
        for fmt in ("%B %d, %Y", "%b %d, %Y"):
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                pass

    numeric_match = re.search(
        r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b",
        cleaned,
    )
    if numeric_match:
        month, day, year = numeric_match.groups()
        if year:
            year = int(year)
            if year < 100:
                year += 2000 if year < 70 else 1900
        else:
            today = datetime.now(ARIZONA_TZ).date()
            year = today.year
            try:
                if datetime(year, int(month), int(day)).date() < today:
                    year += 1
            except ValueError:
                pass
        try:
            return datetime(int(year), int(month), int(day)).date()
        except ValueError:
            pass

    # Prefer explicit year-bearing formats.
    for fmt in (
        "%Y-%m-%d", "%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y",
        "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%m-%d-%y",
    ):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            pass

    # Month/day without a year: use the next occurrence in Arizona time.
    today = datetime.now(ARIZONA_TZ).date()
    for fmt in ("%B %d", "%b %d", "%m/%d", "%m-%d"):
        try:
            candidate = datetime.strptime(f"{cleaned} {today.year}", f"{fmt} %Y").date()
            if candidate < today:
                candidate = datetime.strptime(f"{cleaned} {today.year + 1}", f"{fmt} %Y").date()
            return candidate
        except ValueError:
            pass

    return None


def _parse_event_end_date(raw):
    """Return the last calendar date covered by an Event date field.

    A single-date Event ends on that date. For multi-day ranges, expiration
    uses the range's final date while chronological sorting continues to use
    _parse_event_date() (the start date).
    """
    raw = str(raw or "").strip()
    if not raw:
        return None

    cleaned = re.sub(r"(?i)(?<=\d)(st|nd|rd|th)\b", "", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    unlabeled = re.sub(r"(?i)^date\s*[:\-]?\s*", "", cleaned).strip()

    # Month-name ranges such as "September 26-27, 2026" or "Sep 26–27 2026".
    match = re.match(
        r"(?i)^(January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+"
        r"(\d{1,2})\s*[-–—]\s*(\d{1,2})(?:,)?\s+(\d{4})$",
        unlabeled,
    )
    if match:
        month = re.match(r"(?i)^[A-Za-z]+", unlabeled).group(0)
        return _parse_event_date(f"{month} {match.group(2)}, {match.group(4)}")

    # Numeric/full ranges such as "09/26/2026 - 09/27/2026".
    range_match = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", unlabeled)
    if range_match:
        parsed_end = _parse_event_date(range_match.group(2).strip())
        if parsed_end:
            return parsed_end

    # Ranges using "to" / "through".
    range_match = re.match(r"(?i)^(.+?)\s+(?:to|through)\s+(.+)$", unlabeled)
    if range_match:
        parsed_end = _parse_event_date(range_match.group(2).strip())
        if parsed_end:
            return parsed_end

    # Single date or any legacy format.
    return _parse_event_date(unlabeled)


def _sort_key(row):
    fields = _fields(row)
    parsed = _parse_event_date(fields.get("date"))

    if parsed is None:
        return (2, str(fields.get("date") or "").lower(), int(row["id"]))

    # Directory is ordered nearest upcoming date first.
    # Past events are removed by the expiration cleanup before publication.
    return (0, parsed.toordinal(), int(row["id"]))


def _approved_rows():
    with _db() as conn:
        return conn.execute(
            "SELECT * FROM event_submissions "
            "WHERE status='approved' ORDER BY id ASC"
        ).fetchall()


_event_rebuild_lock = asyncio.Lock()


async def _saved_event_publications_exist(context, rows):
    """Verify saved Telegram posts before trusting their IDs during startup."""
    for row in rows:
        message_id = row["published_message_id"]
        if not message_id:
            return False

        caption = "📅 <b>EVENT</b>\n\n" + _format_fields(_fields(row))
        try:
            # Editing a bot-authored media caption is an existence check that
            # does not create a second public post. Reapplying the canonical
            # caption also repairs stale text without changing the flyer.
            await context.bot.edit_message_caption(
                chat_id=EVENT_CHAT_ID,
                message_id=int(message_id),
                caption=caption,
                parse_mode="HTML",
            )
        except BadRequest as exc:
            error_text = str(exc).lower()
            if "message is not modified" in error_text or "message not modified" in error_text:
                # Telegram confirms the saved message exists and already has
                # the expected caption.
                continue
            if (
                "message to edit not found" in error_text
                or "message not found" in error_text
                or "message_id_invalid" in error_text
            ):
                logger.warning(
                    "Saved Event publication is missing | submission=%s | message=%s",
                    row["id"], message_id,
                )
                return False
            # Permission, chat, and API errors are not evidence that a post
            # was deleted. Abort rather than risking a duplicate rebuild.
            raise
        except TelegramError:
            raise

    return True


def _get_event_meta(key):
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM event_metadata WHERE key=?",
            (str(key),),
        ).fetchone()
    return row["value"] if row else None


def _set_event_meta(key, value):
    with _db() as conn:
        conn.execute(
            "INSERT INTO event_metadata(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(key), str(value)),
        )
        conn.commit()


async def _republish_events_in_date_order(context, force=False):
    """
    Refresh the date-sorted directory without replacing existing event flyers.

    Existing flyer message IDs remain stable so member replies stay attached.
    The force argument is retained for older callers; it no longer causes
    destructive reposting.
    """
    async with _event_rebuild_lock:
        approved_rows = _approved_rows()
        today = datetime.now(ARIZONA_TZ).date()
        rows = []
        expired_rows = []

        for row in approved_rows:
            event_date = _parse_event_end_date(_fields(row).get("date"))
            if event_date is not None and event_date < today:
                expired_rows.append(row)
            else:
                rows.append(row)

        # Expiration is an intentional removal; ordinary resorting never
        # deletes an active flyer.
        for row in expired_rows:
            published_id = row["published_message_id"]
            if published_id:
                try:
                    await context.bot.delete_message(
                        chat_id=EVENT_CHAT_ID,
                        message_id=int(published_id),
                    )
                except TelegramError:
                    logger.info(
                        "Expired Event flyer already gone | submission=%s | message=%s",
                        row["id"], published_id,
                    )
            with _db() as conn:
                conn.execute(
                    "UPDATE event_submissions SET status='expired', "
                    "published_message_id=NULL, updated_at=? "
                    "WHERE id=? AND status='approved'",
                    (_now(), int(row["id"])),
                )
                conn.commit()

        rows = sorted(rows, key=_sort_key)
        internal_chat_id = str(abs(EVENT_CHAT_ID))[3:]
        directory_lines = [
            "📌 <b>MELANATED AZ — UPCOMING EVENTS</b>",
            "<i>Events are listed by date. Reply directly to a flyer to keep the conversation with that event.</i>",
            "",
        ]

        for row in rows:
            fields = _fields(row)
            caption = "📅 <b>EVENT</b>\n\n" + _format_fields(fields)
            message_id = row["published_message_id"]

            # Verify and refresh the existing caption in place. This preserves
            # the original flyer message and every reply beneath it.
            if message_id:
                try:
                    await context.bot.edit_message_caption(
                        chat_id=EVENT_CHAT_ID,
                        message_id=int(message_id),
                        caption=caption,
                        parse_mode="HTML",
                    )
                except BadRequest as exc:
                    error_text = str(exc).lower()
                    if "message is not modified" in error_text or "message not modified" in error_text:
                        pass
                    elif (
                        "message to edit not found" in error_text
                        or "message not found" in error_text
                        or "message_id_invalid" in error_text
                    ):
                        logger.warning(
                            "Approved Event flyer missing; restoring only that flyer | submission=%s | message=%s",
                            row["id"], message_id,
                        )
                        message_id = None
                    else:
                        raise

            # A missing publication is restored individually. All other
            # active flyers retain their original Telegram message IDs.
            if not message_id:
                if row["media_type"] == "photo":
                    published = await context.bot.send_photo(
                        chat_id=EVENT_CHAT_ID,
                        message_thread_id=EVENT_TOPIC_ID,
                        photo=row["file_id"],
                        caption=caption,
                        parse_mode="HTML",
                    )
                else:
                    published = await context.bot.send_video(
                        chat_id=EVENT_CHAT_ID,
                        message_thread_id=EVENT_TOPIC_ID,
                        video=row["file_id"],
                        caption=caption,
                        parse_mode="HTML",
                    )
                message_id = int(published.message_id)
                _update_submission(
                    int(row["id"]),
                    status="approved",
                    published_message_id=message_id,
                )

            event_name = html.escape(str(fields.get("event") or "Untitled event"))
            date_text = html.escape(str(fields.get("date") or "Date not provided"))
            time_text = html.escape(str(fields.get("time") or "Time not provided"))
            location_text = html.escape(str(fields.get("location") or ""))
            flyer_url = (
                f"https://t.me/c/{internal_chat_id}/"
                f"{EVENT_TOPIC_ID}/{int(message_id)}"
            )
            details = f"{date_text} · {time_text}"
            if location_text:
                details += f" · {location_text}"
            directory_lines.append(
                f'• <a href="{flyer_url}">{event_name}</a> — {details}'
            )

        if not rows:
            directory_lines.append("There are no upcoming approved events right now.")

        directory_text = "\n".join(directory_lines)
        # Telegram edits do not move a message to the bottom of a topic.
        # Publish a fresh directory on each refresh so it is the latest visible
        # message, then retire the previous directory and pin the new one.
        previous_directory_id = _get_event_meta("events_directory_message_id")
        directory = await context.bot.send_message(
            chat_id=EVENT_CHAT_ID,
            message_thread_id=EVENT_TOPIC_ID,
            text=directory_text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        directory_id = int(directory.message_id)
        _set_event_meta("events_directory_message_id", directory_id)

        # Pin the new directory before removing the old one, so a failed pin
        # never leaves the topic without its canonical pinned event list.
        try:
            await context.bot.pin_chat_message(
                chat_id=EVENT_CHAT_ID,
                message_id=directory_id,
                disable_notification=True,
            )
            logger.info(
                "Upcoming Events directory pinned | topic=%s | message=%s",
                EVENT_TOPIC_ID, directory_id,
            )
        except TelegramError:
            logger.exception(
                "Upcoming Events directory posted but pin failed | topic=%s | message=%s",
                EVENT_TOPIC_ID, directory_id,
            )

        if previous_directory_id and int(previous_directory_id) != directory_id:
            try:
                await context.bot.unpin_chat_message(
                    chat_id=EVENT_CHAT_ID,
                    message_id=int(previous_directory_id),
                )
            except TelegramError:
                logger.info(
                    "Previous Upcoming Events directory was already unpinned | message=%s",
                    previous_directory_id,
                )
            try:
                await context.bot.delete_message(
                    chat_id=EVENT_CHAT_ID,
                    message_id=int(previous_directory_id),
                )
                logger.info(
                    "Previous Upcoming Events directory retired | message=%s",
                    previous_directory_id,
                )
            except TelegramError:
                logger.warning(
                    "Could not delete previous Upcoming Events directory | message=%s",
                    previous_directory_id,
                    exc_info=True,
                )

        logger.info(
            "Events directory refreshed | approved=%s | expired=%s | "
            "existing flyers preserved | directory_message=%s",
            len(rows), len(expired_rows), directory_id,
        )


# ==========================================================
# EXPIRED EVENT CLEANUP
# ==========================================================

ARIZONA_TZ = ZoneInfo("America/Phoenix")


# One confirmed legacy flyer that predates/has no matching submission row.
# Telegram's Bot API cannot enumerate historical topic messages, so only
# explicitly identified orphan posts can be cleaned up outside the database.
LEGACY_EXPIRED_EVENT_MESSAGE_IDS = (16658,)


async def remove_expired_events(context):
    """Remove past approved Event flyers; events dated today remain active."""
    today = datetime.now(ARIZONA_TZ).date()
    rows = _approved_rows()
    expired = []

    # Clean up confirmed legacy/orphan flyer posts once. The DB metadata flag
    # prevents repeated delete attempts after a successful removal.
    for message_id in LEGACY_EXPIRED_EVENT_MESSAGE_IDS:
        meta_key = f"legacy_expired_event_message_{message_id}"
        if _get_event_meta(meta_key):
            continue
        try:
            await context.bot.delete_message(
                chat_id=EVENT_CHAT_ID,
                message_id=int(message_id),
            )
            _set_event_meta(meta_key, "deleted")
            logger.info("Legacy expired Event flyer deleted | message=%s", message_id)
        except BadRequest as exc:
            error_text = str(exc).lower()
            if "message to delete not found" in error_text or "message not found" in error_text:
                _set_event_meta(meta_key, "already_gone")
                logger.info("Legacy expired Event flyer already gone | message=%s", message_id)
            else:
                logger.warning("Could not delete legacy expired Event flyer | message=%s | error=%s", message_id, exc)
        except TelegramError as exc:
            logger.warning("Could not delete legacy expired Event flyer | message=%s | error=%s", message_id, exc)

    for row in rows:
        event_date = _parse_event_end_date(_fields(row).get("date"))
        # Keep events happening today and all future events. If a date cannot
        # be parsed, leave it untouched rather than risk deleting a valid post.
        if event_date is None or event_date >= today:
            continue

        published_id = row["published_message_id"]
        if published_id:
            try:
                await context.bot.delete_message(
                    chat_id=EVENT_CHAT_ID,
                    message_id=int(published_id),
                )
            except TelegramError:
                logger.info(
                    "Expired Event publication already gone | submission=%s | message=%s",
                    row["id"],
                    published_id,
                )

        with _db() as conn:
            conn.execute(
                "UPDATE event_submissions SET status='expired', published_message_id=NULL, updated_at=? WHERE id=? AND status='approved'",
                (_now(), int(row["id"])),
            )
            conn.commit()
        expired.append(int(row["id"]))

    if expired:
        # Keep the date-sorted directory synchronized after flyer expiry.
        await _republish_events_in_date_order(context)
    logger.info(
        "Expired Event cleanup complete | removed=%s | today=%s | topic=%s",
        len(expired),
        today.isoformat(),
        EVENT_TOPIC_ID,
    )


def schedule_expired_event_cleanup(application):
    """Remove past Event flyers promptly and keep the Events topic date-clean."""
    job_queue = getattr(application, "job_queue", None)
    if job_queue is None:
        logger.warning("Expired Event cleanup skipped: JobQueue unavailable")
        return

    for job in job_queue.get_jobs_by_name("event-ocr-expired-cleanup"):
        job.schedule_removal()

    # Run shortly after startup, then hourly. The Arizona-date comparison
    # preserves events dated today and all future events.
    job_queue.run_repeating(
        remove_expired_events,
        interval=3600,
        first=60,
        name="event-ocr-expired-cleanup",
    )
    logger.info("Expired Event cleanup scheduled | first_check=60s | interval=1h | topic=%s", EVENT_TOPIC_ID)


# ==========================================================
# STARTUP SORT
# ==========================================================
async def _startup_sort_events(application):
    """One-time startup rebuild of existing approved Event OCR flyers."""
    try:
        await _republish_events_in_date_order(application)
        logger.info("Independent Events startup chronological sort complete")
    except Exception:
        logger.exception("Independent Events startup chronological sort failed")


def _schedule_startup_sort(application):
    """Schedule the one-time rebuild after the application is running."""
    job_queue = getattr(application, "job_queue", None)
    if job_queue is None:
        logger.warning("Event OCR startup sort skipped: JobQueue unavailable")
        return
    job_queue.run_once(
        _startup_sort_events,
        when=3,
        name="event_ocr_startup_sort",
    )


# ==========================================================
# INSTALLATION
# ==========================================================

def install_application(application):
    """Install ONLY the independent Event OCR handlers."""

    if getattr(application, "_melanated_event_ocr_installed", False):
        return

    _init_db()

    group = -30

    application.add_handler(
        CommandHandler(
            "start",
            handle_event_start,
        ),
        group=group,
    )