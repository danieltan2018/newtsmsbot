import asyncio
import base64
import hmac
import html
import json
import logging
import os
import random
import re
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from time import monotonic
from urllib.parse import quote

import ai
import boto3
import groups
import templates
from cache import CA_LINKS, CHORDS, MP3, PIANO, SCORES, SGM_LINKS, SONGS, TITLES, VIDEOS
from db import bounded_log_write, table
from lookup import SONGS_LOOKUP, TITLES_LOOKUP
from rapidfuzz import fuzz, process
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaPhoto,
    KeyboardButton,
    LinkPreviewOptions,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    constants,
)
from telegram.error import BadRequest, Forbidden, InvalidToken, NetworkError, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ExtBot,
    MessageHandler,
    filters,
)
from unidecode import unidecode

logger = logging.getLogger()
logger.setLevel("INFO")
# HTTPX's INFO request logs include Telegram URLs containing the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)

BOT_TOKEN = os.getenv("BOT_TOKEN")
# Public prefix for externally hosted choir videos.
VIDEOS_URL_PREFIX = os.getenv("VIDEOS_URL_PREFIX", "")
# Empty disables webhook-secret validation for legacy integrations.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
# Queue Function URL updates before acknowledging Telegram; fall back inline
# if queueing fails.
ASYNC_HANDOFF = os.getenv("ASYNC_HANDOFF", "1") != "0"
ASYNC_KEY = "asyncUpdate"
COMMUNITY_ENABLED = os.getenv("COMMUNITY_ENABLED", "false").lower() == "true"

ALPHA_ONLY = re.compile("[^A-Z ]")
SONG_NUMBER = re.compile(r"(?:(?P<book>[A-Z]+)\s*)?(?P<number>[0-9]+)")
SONG_BOOKS = frozenset(key.partition(" ")[0] for key in SONGS)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

_invocation_deadline = ContextVar("invocation_deadline", default=None)
GET_ME_TIMEOUT_SECONDS = 5
HANDLER_RESERVE_SECONDS = 15


class TelegramStartupFailure(Exception):
    def __init__(self, outcome, attempts, started, error):
        super().__init__("Telegram getMe startup failed")
        self.fields = {
            "feature": "telegram_startup",
            "outcome": outcome,
            "attempts": attempts,
            "elapsed_ms": round((monotonic() - started) * 1000),
            "error_type": type(error).__name__,
        }


class StartupRetryBot(ExtBot):
    async def initialize(self):
        try:
            await super().initialize()
        except (Exception, asyncio.CancelledError) as error:
            # PTB's Application.shutdown can skip the bot after partial initialization.
            try:
                await self.shutdown()
            except Exception as cleanup_error:
                logger.warning("Telegram startup cleanup failed: %s", type(cleanup_error).__name__)
            if isinstance(error, InvalidToken):
                # PTB includes the rejected token in its initialization exception.
                raise InvalidToken("Telegram rejected the configured bot token") from None
            raise

    async def get_me(self, **kwargs):
        get_me = super().get_me

        async def attempt():
            async with asyncio.timeout(GET_ME_TIMEOUT_SECONDS):
                return await get_me(**kwargs)

        started = monotonic()
        try:
            return await attempt()
        except (TimedOut, TimeoutError) as first_error:
            deadline = _invocation_deadline.get()
            delay = random.uniform(0.25, 0.5)
            needed = GET_ME_TIMEOUT_SECONDS + HANDLER_RESERVE_SECONDS
            if deadline is not None and deadline - monotonic() < delay + needed:
                raise TelegramStartupFailure("skipped_for_deadline", 1, started, first_error) from None
            await asyncio.sleep(delay)
            if deadline is not None and deadline - monotonic() < needed:
                raise TelegramStartupFailure("skipped_for_deadline", 1, started, first_error) from None

        try:
            bot_user = await attempt()
        except (TelegramError, TimeoutError) as error:
            raise TelegramStartupFailure("exhausted", 2, started, error) from None

        logger.warning("Telegram getMe startup recovered", extra={
            "feature": "telegram_startup",
            "outcome": "recovered",
            "attempts": 2,
            "elapsed_ms": round((monotonic() - started) * 1000),
        })
        return bot_user


app = Application.builder().bot(StartupRetryBot(BOT_TOKEN)).build()


# --------------------------------------------------------------------------- #
# Persistence helpers
# --------------------------------------------------------------------------- #
def saveLog(user, event, request, response):
    now = datetime.now(timezone.utc)
    table("logs").put_item(
        Item={
            "user_id": user.id,
            "name": user.full_name,
            "username": user.username,
            "timestamp": Decimal(str(now.timestamp())),
            "timestamp_iso": now.astimezone(timezone(timedelta(hours=8))).isoformat(),
            "event": event,
            "request": request,
            "response": response,
        }
    )


def getDbUser(user):
    return table("users").get_item(Key={"id": user.id})


def video_url(obj):
    # Object names may contain spaces or reserved characters.
    return VIDEOS_URL_PREFIX + quote(obj)


# --------------------------------------------------------------------------- #
# Reply helpers
# --------------------------------------------------------------------------- #
async def require_registration(update: Update, dbUser, action) -> bool:
    if "Item" in dbUser:
        return True
    await update.effective_chat.send_message(templates.not_registered)
    saveLog(update.effective_user, "NOT_REGISTERED", action, None)
    return False


async def reply_and_log(update: Update, text, event, request=None, response=None, **kwargs):
    await update.message.reply_html(text, **kwargs)
    saveLog(update.effective_user, event, request, response)


async def send_and_log(update: Update, text, event, request=None, response=None, **kwargs):
    await update.effective_chat.send_message(
        text=text, parse_mode=constants.ParseMode.HTML, **kwargs
    )
    saveLog(update.effective_user, event, request, response)


async def updateState(update: Update, dbUser) -> None:
    user = update.effective_user
    phone = dbUser["Item"]["phone"].lstrip("+")
    state = dbUser["Item"]["state"]
    if state != templates.current_version:
        table("users").update_item(
            Key={"id": user.id},
            UpdateExpression="SET phone = :phone, #st = :state",
            ExpressionAttributeValues={
                ":phone": phone,
                ":state": templates.current_version,
            },
            ExpressionAttributeNames={"#st": "state"},
        )
        await reply_and_log(update, templates.changelog, "CHANGELOG", response=templates.current_version)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    contact_keyboard = KeyboardButton(text="REGISTER", request_contact=True)
    reply_markup = ReplyKeyboardMarkup(
        [[contact_keyboard]],
        one_time_keyboard=True,
        input_field_placeholder="Use button below to register",
    )
    await reply_and_log(update, templates.start, "START", reply_markup=reply_markup)


async def contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    contact = update.message.contact
    phone = contact.phone_number.lstrip("+")
    if user.id == contact.user_id and phone.startswith(templates.allowed_phone):
        # Preserve Community membership when re-registering.
        table("users").update_item(
            Key={"id": user.id},
            UpdateExpression="SET #n = :name, phone = :phone, #st = :state",
            ExpressionAttributeNames={"#n": "name", "#st": "state"},
            ExpressionAttributeValues={
                ":name": user.full_name,
                ":phone": phone,
                ":state": templates.current_version,
            },
        )
        await reply_and_log(
            update, templates.welcome, "CONTACT", request=phone, response="Allowed",
            reply_markup=ReplyKeyboardRemove(),
        )
    else:
        await reply_and_log(
            update,
            "Sorry, our automated security check does not allow you to use this bot.",
            "CONTACT", request=phone, response="Blocked",
            reply_markup=ReplyKeyboardRemove(),
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    dbUser = getDbUser(update.effective_user)
    if not await require_registration(update, dbUser, "HELP"):
        return
    await reply_and_log(
        update, templates.examples, "HELP",
        reply_markup=ReplyKeyboardRemove(), protect_content=True,
    )


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply_and_log(
        update, templates.unknown_command, "UNKNOWN_COMMAND", request=update.message.text
    )


async def leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not COMMUNITY_ENABLED:
        await update.message.reply_html(templates.community_disabled)
        logger.info("Community action disabled user=%s action=LEAVE", user.id)
        return
    dbUser = getDbUser(user)
    if not await require_registration(update, dbUser, "LEAVE"):
        return
    active_group_id = groups.get_active_group(user.id, dbUser)
    if active_group_id is None:
        await update.message.reply_html(templates.group_not_in_community)
        logger.info("Community leave blocked user=%s reason=NOT_IN_COMMUNITY", user.id)
        return
    groups.leave_group(user.id, active_group_id, saveLog, user)
    await update.message.reply_html(templates.group_left)


# --------------------------------------------------------------------------- #
# Song display and search
# --------------------------------------------------------------------------- #
def make_button(song_number, option, callback_prefix, button_text):
    if option:
        return [
            [
                InlineKeyboardButton(
                    button_text, callback_data=f"{callback_prefix} {song_number}"
                )
            ]
        ]
    return []


async def send_link_buttons(update: Update, links, source, song_number) -> None:
    keyboard = [
        [InlineKeyboardButton(key, url=value)] for key, value in links.items()
    ]
    await send_and_log(
        update, f"Links provided by {source}", "LINKS", request=source, response=song_number,
        link_preview_options=NO_PREVIEW,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


def community_send_label(count):
    return templates.group_send_button.format(n=count, s="" if count == 1 else "s")


def community_markup(group_id, song_number, recipient_count, *, show_roster=True):
    token = groups.community_token(group_id)
    keyboard = [[InlineKeyboardButton(
        community_send_label(recipient_count), callback_data=f"CS {token} {song_number}"
    )]]
    if show_roster:
        keyboard.append([InlineKeyboardButton(templates.community_members_button, callback_data=f"CM {token}")])
    return keyboard


async def send_song(
    update: Update, context: ContextTypes.DEFAULT_TYPE, song_number, dbUser, event, request
) -> None:
    active_group_id = (
        groups.get_active_group(update.effective_user.id, dbUser) if COMMUNITY_ENABLED and update.effective_chat.type == constants.ChatType.PRIVATE else None
    )
    title = TITLES[song_number]
    lyrics = SONGS[song_number]
    keyboard = []
    keyboard.extend(make_button(song_number, song_number in CHORDS, "CHORDS", "🎸 Guitar Chords"))
    keyboard.extend(make_button(song_number, song_number in SCORES, "SCORE", "🎼 Piano Score"))
    keyboard.extend(make_button(song_number, song_number in MP3, "MP3", "🔊 MIDI Soundtrack"))
    keyboard.extend(make_button(title, title in PIANO, "PIANO", "🎹 Piano Recording (Wilds)"))
    keyboard.extend(make_button(title, title in VIDEOS, "VIDEO", "🎤 Choir Recording (Lyric Video)"))
    if lyrics.count("\n\n") > 0:
        keyboard.extend(make_button(song_number, True, "PPT", "💻 Generate PowerPoint"))
        keyboard.extend(make_button(song_number, True, "EXPLAIN", "💭 Explain Song"))
    if active_group_id:
        group = groups.community_snapshot(active_group_id, update.effective_user.id)
        if group:
            keyboard.extend(community_markup(active_group_id, song_number, len(group["users"]) - 1,
                                             show_roster=group.get("opt_in", False)))
    await update.effective_chat.send_message(
        text=lyrics, parse_mode=constants.ParseMode.HTML,
        link_preview_options=NO_PREVIEW,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    if song_number in CA_LINKS:
        await send_link_buttons(update, CA_LINKS[song_number], "cityalight.com", song_number)
    if song_number in SGM_LINKS:
        await send_link_buttons(update, SGM_LINKS[song_number], "sovereigngracemusic.com", song_number)
    # Preserve the live success-log payload and timing: after lyrics and links
    # have all been sent. SONG callbacks record only the song number.
    response = song_number if event == "CALLBACK" else f"{song_number} {title}"
    saveLog(update.effective_user, event, request, response)
    if COMMUNITY_ENABLED and update.effective_chat.type == constants.ChatType.PRIVATE:
        await groups.process_search_event(context, saveLog, update.effective_user, song_number, active_group_id)


async def search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    dbUser = getDbUser(user)
    if not await require_registration(update, dbUser, "SEARCH"):
        return
    raw_message = update.message.text
    message = unidecode(raw_message).replace("\n", " ").strip().upper()
    hint = False
    song_number = None
    results = []
    number_match = SONG_NUMBER.fullmatch(message)
    # Only a known book code or a bare number is an explicit song ID.
    # Numbered titles with other prefixes still take the ordinary title/lyrics path.
    if number_match and (
        number_match["book"] is None or number_match["book"] in SONG_BOOKS
    ):
        book = number_match["book"] or "TSMS"
        raw_number = number_match["number"]
        literal = f"{book} {raw_number}"
        canonical = f"{book} {raw_number.lstrip('0') or '0'}"
        # Explicit book lookups preserve the entered digits even if spacing
        # varies. Bare numbers keep the legacy default-book canonical priority.
        if number_match["book"] is None:
            candidates = (canonical, literal)
        else:
            candidates = (message, literal, canonical)
        song_number = next((key for key in candidates if key in SONGS), None)
        hint = number_match["book"] == "TSMS"
        # A missing explicit ID is not a title or lyric query.
    elif message in SONGS:
        song_number = message
    else:  # match title
        clean_message = ALPHA_ONLY.sub("", message).strip()
        if clean_message in TITLES_LOOKUP:
            results = TITLES_LOOKUP.get(clean_message).copy()
            song_number = results.pop(0)
        else:  # search
            if len(clean_message) > 200:
                await reply_and_log(
                    update, "<i>Please shorten your search</i>", "SEARCH_TOO_LONG", request=raw_message
                )
                return
            await update.message.reply_chat_action(constants.ChatAction.TYPING)
            query = process.extract(
                clean_message,
                SONGS_LOOKUP,
                scorer=fuzz.partial_ratio,
                score_cutoff=85,
                limit=10,
            )
            results = [t[2] for t in query]

    if song_number:
        await send_song(update, context, song_number, dbUser, "SEARCH_HIT", raw_message)
        if hint:
            await reply_and_log(
                update,
                "<i>Hint: Get to TSMS songs faster by typing the song number without 'TSMS'</i>",
                "SEARCH_HINT", request=raw_message, response=song_number,
            )
    if results:
        keyboard = []
        for number in results:
            keyboard.extend(make_button(number, True, "SONG", f"{number} {TITLES[number]}"))
        if song_number:
            await reply_and_log(
                update, "<i>This song is also found in:</i>", "SEARCH_ALSO_FOUND",
                request=raw_message, response=f"{len(results)} results",
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
        else:
            await reply_and_log(
                update, "<i>Showing up to 10 search results:</i>", "SEARCH_RESULTS",
                request=raw_message, response=f"{len(results)} results",
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
    elif not song_number:
        await reply_and_log(
            update, "<i>No matches found</i>\n\nType /help for instructions", "SEARCH_NONE",
            request=raw_message,
        )
    await updateState(update, dbUser)


# --------------------------------------------------------------------------- #
# PowerPoint
# --------------------------------------------------------------------------- #
def make_ppt(song_number):
    # Keep slide dependencies off the normal cold-start path.
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
    from pptx.util import Inches, Pt

    prs = Presentation()
    prs.slide_width = Inches(16)
    prs.slide_height = Inches(9)

    title = TITLES.get(song_number)
    text = SONGS.get(song_number)
    text = text.split("\n\n")
    text.pop(0)
    text = list(filter(None, text))

    originallen = len(text)
    chorus = None
    for i in range(originallen):
        stanza = text[i]
        if stanza.startswith("Chorus:") or stanza.startswith("Refrain:"):
            chorus = i
            break
    if chorus is not None:
        i = chorus + 2
        # Repeat only after a subsequent stanza; a final chorus already
        # has its own slide and must not be duplicated.
        while i <= len(text):
            text.insert(i, stanza)
            i += 2

    blank_slide_layout = prs.slide_layouts[6]
    slide = prs.slides.add_slide(blank_slide_layout)
    background = slide.background
    fill = background.fill
    fill.solid()
    fill.fore_color.rgb = RGBColor(0, 0, 0)

    txBox = slide.shapes.add_textbox(0, 0, Inches(16), Inches(9))
    tf = txBox.text_frame
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    p = tf.add_paragraph()
    p.text = title + "\n(" + song_number + ")"
    p.font.size = Pt(60)
    p.font.bold = True
    p.font.color.rgb = RGBColor(255, 255, 255)
    p.alignment = PP_ALIGN.CENTER

    for i in range(len(text)):
        blank_slide_layout = prs.slide_layouts[6]
        slide = prs.slides.add_slide(blank_slide_layout)
        background = slide.background
        fill = background.fill
        fill.solid()
        fill.fore_color.rgb = RGBColor(0, 0, 0)

        txBox = slide.shapes.add_textbox(Inches(15), 0, Inches(1), Inches(1))
        tf = txBox.text_frame
        p = tf.add_paragraph()
        p.text = "{}/{}".format(i + 1, len(text))
        p.font.size = Pt(32)
        p.font.color.rgb = RGBColor(255, 255, 255)

        txBox = slide.shapes.add_textbox(0, 0, Inches(16), Inches(9))
        tf = txBox.text_frame
        tf.vertical_anchor = MSO_ANCHOR.MIDDLE
        tf.word_wrap = True
        tf.auto_size = MSO_AUTO_SIZE.SHAPE_TO_FIT_TEXT
        p = tf.add_paragraph()
        p.text = text[i].strip()
        p.font.size = Pt(48)
        if song_number.startswith("C "):
            p.font.size = Pt(32)
        p.font.bold = True
        p.font.color.rgb = RGBColor(255, 255, 255)
        p.alignment = PP_ALIGN.CENTER
    pptxfile = BytesIO()
    pptxfile.name = song_number + ".pptx"
    prs.save(pptxfile)
    pptxfile.seek(0)
    return pptxfile


# --------------------------------------------------------------------------- #
# Callback buttons
# --------------------------------------------------------------------------- #
# Old buttons can refer to songs or media removed by a data update.
CALLBACK_LOOKUP = {
    "SONG": SONGS,
    "CHORDS": CHORDS,
    "SCORE": SCORES,
    "MP3": MP3,
    "PIANO": PIANO,
    "VIDEO": VIDEOS,
    "PPT": SONGS,
    "EXPLAIN": SONGS,
}


async def update_community_button(query, callback, text):
    message = getattr(query, "message", None)
    markup = getattr(message, "reply_markup", None)
    if not markup:
        return
    if not any(button.callback_data == callback for row in markup.inline_keyboard for button in row):
        return
    keyboard = [
        [InlineKeyboardButton(text, callback_data=callback)
         if button.callback_data == callback else button for button in row]
        for row in markup.inline_keyboard
    ]
    try:
        await query.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup(keyboard),
            connect_timeout=2, read_timeout=2, write_timeout=2, pool_timeout=2,
        )
    except TelegramError:
        logger.warning("Could not update Community send button")


async def group_send(update: Update, context: ContextTypes.DEFAULT_TYPE, user, dbUser,
                     song_number, token) -> None:
    query = update.callback_query
    if not COMMUNITY_ENABLED:
        await query.answer(text=templates.community_disabled, show_alert=True)
        logger.info("Community action disabled user=%s action=GROUP_SEND song=%s", user.id, song_number)
        return
    active_group_id = groups.get_active_group(user.id, dbUser)
    community_context = {}
    if active_group_id:
        community_context["community_id"] = active_group_id

    async def blocked(reason, text, **details):
        groups.safe_log(saveLog, user, "COMMUNITY_SEND", song_number,
                        {**community_context, "status": "blocked", "reason": reason, **details})
        await query.answer(text=text, show_alert=True)

    if active_group_id is None or groups.community_token(active_group_id) != token:
        community_context.clear()
        await blocked("NOT_IN_COMMUNITY", templates.community_stale_button)
        return
    callback = f"CS {token} {song_number}"
    # Build the message (escaped) before marking the song as sent, so a
    # failure here can never leave the song permanently "already sent".
    lyrics = SONGS[song_number] + templates.group_sent_caption.format(
        name=html.escape(user.full_name)
    )
    members = groups.try_mark_sent(active_group_id, song_number, user.id)
    if members is None:
        await blocked("ALREADY_SENT_OR_INACTIVE", templates.group_send_already)
        return
    recipients = members - {user.id}
    if not recipients:
        await blocked("NO_RECIPIENTS", templates.group_send_nobody, community_closed=False)
        await update_community_button(query, callback, community_send_label(0))
        return

    # Counts describe the membership snapshot, not confirmed delivery.
    groups.safe_log(saveLog, user, "COMMUNITY_SEND", song_number,
                    {**community_context, "status": "attempted", "recipient_count": len(recipients)})
    delivery_context = {**community_context, "sender_id": user.id}
    sender = {**delivery_context, "sender_name": user.full_name,
              "sender_username": user.username}

    async def send_to_member(member_id):
        recipient = groups.log_user(member_id)
        # This records an attempt, not confirmed delivery or a read receipt.
        groups.safe_log(saveLog, recipient, "COMMUNITY_RECEIVE", song_number, sender)
        try:
            await context.bot.send_message(
                chat_id=member_id,
                text=lyrics,
                parse_mode=constants.ParseMode.HTML,
                link_preview_options=NO_PREVIEW,
            )
        except TelegramError as error:
            logger.warning("Community send attempt failed user=%s song=%s error=%s",
                           member_id, song_number, type(error).__name__)
            groups.safe_log(saveLog, recipient, "ERROR", song_number, {
                **delivery_context, "action": "COMMUNITY_RECEIVE",
                "error": type(error).__name__,
            })
            if isinstance(error, Forbidden):
                # A failed cleanup must not cancel sends to the other members.
                try:
                    groups.leave_group(member_id, active_group_id, saveLog,
                                       reason="bot_unavailable")
                except Exception as cleanup_error:
                    logger.exception("Failed to remove unavailable Community member %s", member_id)
                    groups.safe_log(saveLog, recipient, "ERROR", song_number, {
                        **delivery_context, "action": "COMMUNITY_REMOVE",
                        "error": type(cleanup_error).__name__,
                    })
            return False
        return True

    await update_community_button(query, callback, templates.group_send_sending.format(n=len(recipients)))
    delivered = sum(await asyncio.gather(*(send_to_member(m) for m in sorted(recipients))))
    if delivered == 0:
        groups.unmark_sent(active_group_id, song_number)
    if delivered:
        label = templates.group_send_sent.format(n=delivered, s="" if delivered == 1 else "s")
    else:
        group = groups.community_snapshot(active_group_id, user.id)
        label = community_send_label(len(group.get("users", set()) - {user.id}))
    await update_community_button(query, callback, label)
    try:
        await query.answer(text=templates.group_send_done.format(n=delivered, s="" if delivered == 1 else "s"))
    except TelegramError:
        # An expired callback toast must not suppress the broadcast invitation.
        logger.warning("Could not answer Community callback song=%s", song_number)
    if delivered:
        await groups.invite_recent_searchers(
            context, saveLog, active_group_id, song_number, exclude=members
        )


def community_roster_messages(names):
    count = len(names) + 1
    text = f"{count} member{'s' if count != 1 else ''} · You"
    width = len(text)
    for name in names:
        # Keep whole names together and account for non-BMP Unicode characters.
        added_width = 2 + len(name.encode("utf-16-le")) // 2
        if width + added_width > 3800:
            yield text
            text, width = name, added_width - 2
        else:
            text += f", {name}"
            width += added_width
    yield text


async def community_callback(update, context, user, db_user, action, arg):
    query = update.callback_query
    chat = update.effective_chat
    if not COMMUNITY_ENABLED:
        await query.answer(text=templates.community_disabled, show_alert=True)
    elif not chat or chat.type != constants.ChatType.PRIVATE or chat.id != user.id:
        await query.answer(text=templates.community_private_chat, show_alert=True)
    elif action == "CJ":
        await groups.accept_invitation(query, saveLog, user, arg)
    elif action == "CS":
        token, _, song_number = arg.partition(" ")
        if song_number not in SONGS:
            await query.answer(text=templates.callback_missing, show_alert=True)
        else:
            await group_send(update, context, user, db_user, song_number, token)
    elif action == "CM":
        group_id = groups.get_active_group(user.id, db_user)
        group = {}
        if group_id and groups.community_token(group_id) == arg:
            group = groups.community_snapshot(group_id, user.id)
        if not group.get("opt_in"):
            await query.answer(text=templates.community_stale_button, show_alert=True)
            return
        try:
            await query.answer()
        except TelegramError:
            logger.warning("Could not answer Community roster callback")
        names = await groups.community_member_names(group["users"] - {user.id})
        for text in community_roster_messages(names):
            await chat.send_message(text, protect_content=True)
    else:
        # Pre-rollout buttons don't identify their original Community.
        await query.answer(text=templates.callback_invalid, show_alert=True)


async def _explanation_typing(chat):
    while True:
        try:
            async with asyncio.timeout(1):
                await chat.send_action(constants.ChatAction.TYPING)
        except (TelegramError, TimeoutError):
            pass
        await asyncio.sleep(4)


async def _explain_song(update, song_number):
    start = monotonic()
    user = update.effective_user
    query = update.callback_query
    chat = update.effective_chat
    try:
        async with asyncio.timeout(1):
            await query.answer(text=templates.explain_toast)
    except (TelegramError, TimeoutError):
        pass

    tap_log_failure = None
    log_token = bounded_log_write.set(True)
    try:
        saveLog(user, "CALLBACK", "EXPLAIN", song_number)
    except Exception as error:
        tap_log_failure = type(error).__name__
    finally:
        bounded_log_write.reset(log_token)

    deadline = _invocation_deadline.get()
    budget = ai.TIMEOUT_SECONDS if deadline is None else deadline - monotonic() - 5
    typing = asyncio.create_task(_explanation_typing(chat))
    explanation = ai.Explanation(failure_reason="unexpected_error")
    try:
        explanation = await ai.explainSong(SONGS[song_number], budget_seconds=budget)
    except Exception as error:
        # Avoid logging provider payloads or request headers in exception traces.
        explanation.failure_reason = type(error).__name__
    finally:
        typing.cancel()
        await asyncio.gather(typing, return_exceptions=True)

    outcome = "explanation_sent" if explanation.text else "fallback_sent"
    telegram_failure = None
    reply_budget = 4 if deadline is None else min(4, deadline - monotonic())
    if reply_budget <= 0:
        outcome = "telegram_send_failed"
        telegram_failure = "deadline"
    else:
        try:
            async with asyncio.timeout(reply_budget):
                await chat.send_message(explanation.message, parse_mode=constants.ParseMode.HTML)
        except (TelegramError, TimeoutError) as error:
            # PTB's BadRequest inherits NetworkError, but Telegram rejected it explicitly.
            uncertain = isinstance(error, (NetworkError, TimeoutError)) and not isinstance(error, BadRequest)
            outcome = "telegram_send_unknown" if uncertain else "telegram_send_failed"
            telegram_failure = type(error).__name__

    level = logging.INFO
    if explanation.failure_reason or telegram_failure:
        level = logging.ERROR
    elif explanation.first_http_status == 503 or tap_log_failure:
        level = logging.WARNING
    logger.log(level, "Explain Song outcome", extra={
        "feature": "explain_song",
        "outcome": outcome,
        "model": ai.MODEL,
        "attempts": explanation.attempts,
        "first_http_status": explanation.first_http_status,
        "final_http_status": explanation.final_http_status,
        "elapsed_ms": explanation.elapsed_ms,
        "total_elapsed_ms": round((monotonic() - start) * 1000),
        "failure_reason": explanation.failure_reason,
        "telegram_failure": telegram_failure,
        "tap_log_failure": tap_log_failure,
        **explanation.tokens,
    })


async def answer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    query = update.callback_query
    chat = update.effective_chat
    dbUser = getDbUser(user)
    if "Item" not in dbUser:
        # always answer the query so the button stops spinning.
        await query.answer(text=templates.not_registered, show_alert=True)
        saveLog(user, "NOT_REGISTERED", "CALLBACK", None)
        return

    action, _, arg = (query.data or "").partition(" ")
    if action in {"CJ", "CM", "CS", "GROUP_SEND"}:
        await community_callback(update, context, user, dbUser, action, arg)
        return
    lookup = CALLBACK_LOOKUP.get(action)
    if lookup is None:
        await query.answer(text=templates.callback_invalid, show_alert=True)
        saveLog(user, "CALLBACK_INVALID", query.data, None)
        return
    if arg not in lookup:
        await query.answer(text=templates.callback_missing, show_alert=True)
        saveLog(user, "CALLBACK_MISSING", query.data, None)
        return

    # VIDEO keeps its legacy action-log ordering. Explain Song acknowledges
    # its callback before attempting its best-effort tap log.
    answered = False

    if action == "SONG":
        await send_song(update, context, arg, dbUser, "CALLBACK", "SONG")
    elif action == "CHORDS":
        await send_and_log(
            update, f"<pre>{html.escape(CHORDS[arg])}</pre>", "CALLBACK", request="CHORDS", response=arg
        )
    elif action == "SCORE":
        await chat.send_action(constants.ChatAction.UPLOAD_PHOTO)
        saveLog(user, "CALLBACK", "SCORE", arg)
        await chat.send_media_group(media=[InputMediaPhoto(media=p) for p in SCORES[arg]])
    elif action == "MP3":
        await chat.send_action(constants.ChatAction.UPLOAD_DOCUMENT)
        saveLog(user, "CALLBACK", "MP3", arg)
        await chat.send_media_group(media=[InputMediaAudio(media=a) for a in MP3[arg]])
    elif action == "PIANO":
        await chat.send_action(constants.ChatAction.UPLOAD_DOCUMENT)
        saveLog(user, "CALLBACK", "PIANO", arg)
        await chat.send_audio(audio=PIANO[arg], protect_content=True)
    elif action == "VIDEO":
        await chat.send_action(constants.ChatAction.UPLOAD_VIDEO)
        saveLog(user, "CALLBACK", "VIDEO", arg)
        objects = VIDEOS[arg]
        total = len(objects)
        await query.answer(text=templates.video_toast.format(n=total, s="" if total == 1 else "s"))
        answered = True
        for count, obj in enumerate(objects, start=1):
            caption = f"{arg.title()} {count}" if total > 1 else arg.title()
            await chat.send_video(video=video_url(obj), caption=caption)
    elif action == "PPT":
        await chat.send_action(constants.ChatAction.UPLOAD_DOCUMENT)
        saveLog(user, "CALLBACK", "PPT", arg)
        await chat.send_document(document=make_ppt(arg))
    elif action == "EXPLAIN":
        await _explain_song(update, arg)
        answered = True
    if not answered:
        await query.answer()


# --------------------------------------------------------------------------- #
# Error handling and entry point
# --------------------------------------------------------------------------- #
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Notify the user when PTB routes a handler exception here.
    logger.error("Unhandled exception while processing update", exc_info=context.error)
    if not isinstance(update, Update):
        return
    notified = None
    try:
        if update.callback_query:
            await update.callback_query.answer(text=templates.generic_error, show_alert=True)
            notified = "ALERT"
        elif update.effective_chat:
            await update.effective_chat.send_message(templates.generic_error)
            notified = "MESSAGE"
    except TelegramError:
        logger.exception("Failed to notify user about the error")
    if update.effective_user:
        try:
            what = (update.callback_query.data if update.callback_query
                    else getattr(update.effective_message, "text", None))
            if update.callback_query and (what or "").partition(" ")[0] in {"CJ", "CM", "CS"}:
                what = what.partition(" ")[0]
            saveLog(update.effective_user, "ERROR", (what or "")[:200],
                    f"{type(context.error).__name__}: {str(context.error)[:150]} -> {notified}")
        except Exception:
            logger.exception("Failed to log the error")  # DynamoDB itself may be the cause


def _update_type(update: Update) -> str:
    for kind in ("message", "edited_message", "callback_query"):
        if getattr(update, kind, None):
            return kind
    return "other"


async def tg_bot_main(bot_app, event):
    async with bot_app:
        update = Update.de_json(event, bot_app.bot)
        # Raw updates can contain phone numbers and message text.
        logger.info(
            "PROCESSING UPDATE id=%s user=%s type=%s",
            update.update_id,
            update.effective_user.id if update.effective_user else None,
            _update_type(update),
        )
        await bot_app.process_update(update)


def _extract_update(event):
    """Returns (telegram_update_dict, secret_token_header_or_None).

    Supports both the Lambda Function URL / HTTP API envelope ({"body": ...,
    "headers": ...}) and bare update payloads (useful for direct invoke / testing).
    """
    if "body" not in event:
        return event, None
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    return json.loads(body), headers.get("x-telegram-bot-api-secret-token")


_lambda_client = None


def _lambda():
    global _lambda_client
    if _lambda_client is None:
        _lambda_client = boto3.client("lambda")
    return _lambda_client


def _process(update, context=None):
    remaining_ms = getattr(context, "get_remaining_time_in_millis", None)
    deadline = monotonic() + remaining_ms() / 1000 if remaining_ms else None
    token = _invocation_deadline.set(deadline)
    try:
        asyncio.run(tg_bot_main(app, update))
    except TelegramStartupFailure as error:
        logger.error("Telegram getMe startup failed before update dispatch", extra=error.fields)
    except Exception:
        # A failed update may have completed side effects; do not request replay.
        logger.exception("Failed to process update %s", update.get("update_id"))
    finally:
        _invocation_deadline.reset(token)


def _handoff(update, context):
    """Re-invokes this function asynchronously with the update. Returns False
    if that fails so the caller can fall back to processing inline."""
    try:
        _lambda().invoke(
            FunctionName=context.invoked_function_arn,
            InvocationType="Event",
            Payload=json.dumps({ASYNC_KEY: update}),
        )
        return True
    except Exception:
        logger.exception("Async handoff failed for update %s; processing inline", update.get("update_id"))
        return False


def lambda_handler(event, context):
    if "healthCheck" in event:
        return {"statusCode": 200}
    if ASYNC_KEY in event:
        # Second hop of the handoff: do the actual work.
        _process(event[ASYNC_KEY], context)
        return {"statusCode": 200}
    try:
        update, token = _extract_update(event)
    except (ValueError, UnicodeDecodeError):
        logger.warning("Rejected request with unparseable body")
        return {"statusCode": 400}
    if WEBHOOK_SECRET and not hmac.compare_digest(token or "", WEBHOOK_SECRET):
        logger.warning("Rejected request with missing/invalid webhook secret")
        return {"statusCode": 401}
    if not isinstance(update, dict) or "update_id" not in update:
        return {"statusCode": 400}
    # Only Function URL requests need the handoff; direct / test invocations
    # without a body envelope process inline.
    if ASYNC_HANDOFF and "body" in event and context is not None and _handoff(update, context):
        return {"statusCode": 200}
    _process(update, context)
    return {"statusCode": 200}


# Exclude edited messages; route unknown commands separately from searches.
MSG = filters.UpdateType.MESSAGE
app.add_handler(CommandHandler("start", start, filters=MSG))
app.add_handler(MessageHandler(filters.CONTACT & MSG, contact))
app.add_handler(CommandHandler("help", help_command, filters=MSG))
app.add_handler(CommandHandler("leave", leave, filters=MSG))
app.add_handler(MessageHandler(filters.COMMAND & MSG, unknown_command))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & MSG, search))
app.add_handler(CallbackQueryHandler(answer_callback))
app.add_error_handler(on_error)
