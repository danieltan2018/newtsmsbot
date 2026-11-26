"""Temporary, opt-in Communities for people looking up the same hymn."""

import asyncio
import logging
import os
import time
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from math import ceil
from re import sub
from types import SimpleNamespace
from uuid import uuid4

import templates
from botocore.exceptions import ClientError
from boto3.dynamodb.types import TypeDeserializer
from cache import TITLES
from db import community_log_write, table
from lookup import COMMUNITY_SONG_KEYS
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter, TelegramError

logger = logging.getLogger()

GROUP_FORMATION_THRESHOLD = int(os.getenv("GROUP_FORMATION_THRESHOLD", "3"))
RECENTS_TTL_SECONDS = int(os.getenv("RECENTS_TTL_SECONDS", "120"))
GROUP_TTL_SECONDS = int(os.getenv("GROUP_TTL_SECONDS", "1200"))
SENT_TAG_TTL_SECONDS = int(os.getenv("SENT_TAG_TTL_SECONDS", str(RECENTS_TTL_SECONDS)))
_log_retry_at = 0.0

# Generated directly from the normalized title groups in TITLES_LOOKUP.
# Keep original song IDs in messages and logs; only coordination keys are shared.
_song_families = {}
for _edition, _canonical in COMMUNITY_SONG_KEYS.items():
    _song_families.setdefault(_canonical, set()).add(_edition)


def community_song_key(song_number):
    return COMMUNITY_SONG_KEYS.get(song_number, song_number)


def _is_condition_failure(e):
    return e.response["Error"]["Code"] == "ConditionalCheckFailedException"


def _transact(items):
    """False only for a failed condition; service failures must remain visible."""
    for attempt in range(3):
        try:
            table("users").meta.client.transact_write_items(TransactItems=items)
            return True
        except ClientError as error:
            if error.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            codes = {r["Code"] for r in error.response.get("CancellationReasons", [])}
            if codes <= {"None", "ConditionalCheckFailed"} and "ConditionalCheckFailed" in codes:
                return False
            if codes <= {"None", "TransactionConflict"} and attempt < 2:
                continue
            raise


def _membership_update(user_id, group_id):
    return {"Update": {
        "TableName": table("users").name, "Key": {"id": user_id},
        "UpdateExpression": "SET #g = :g",
        "ConditionExpression": "attribute_exists(id) AND attribute_not_exists(#g)",
        "ExpressionAttributeNames": {"#g": "group"},
        "ExpressionAttributeValues": {":g": group_id},
    }}


def log_user(user_id):
    """An affected user's identity without a database lookup for display names."""
    return SimpleNamespace(id=user_id, full_name=None, username=None)


def safe_log(save_log, user, event, request, response):
    """Best-effort writes with short SDK timeouts and a brief outage cooldown."""
    global _log_retry_at
    if time.monotonic() < _log_retry_at:
        return
    token = community_log_write.set(True)
    try:
        save_log(user, event, request, response)
    except Exception:
        _log_retry_at = time.monotonic() + 10
        logger.exception("Community log write failed event=%s user=%s; pausing logs for 10s",
                         event, user.id)
    finally:
        community_log_write.reset(token)


# --------------------------------------------------------------------------- #
# Membership
# --------------------------------------------------------------------------- #
def get_active_group(user_id, dbUser):
    """The user's live group id, clearing a pointer to an expired/deleted group."""
    group_id = dbUser["Item"].get("group")
    if not group_id:
        return None
    group = table("groups").get_item(Key={"id": group_id}, ConsistentRead=True).get("Item")
    now = int(time.time())
    if group and int(group.get("ttl", 0)) > now:
        return group_id
    cleared = _transact([
        {"ConditionCheck": {
            "TableName": table("groups").name, "Key": {"id": group_id},
            "ConditionExpression": "attribute_not_exists(id) OR attribute_not_exists(#ttl) OR #ttl <= :now",
            "ExpressionAttributeNames": {"#ttl": "ttl"},
            "ExpressionAttributeValues": {":now": now},
        }},
        {"Update": {
            "TableName": table("users").name, "Key": {"id": user_id},
            "UpdateExpression": "REMOVE #g", "ConditionExpression": "#g = :g",
            "ExpressionAttributeNames": {"#g": "group"},
            "ExpressionAttributeValues": {":g": group_id},
        }},
    ])
    if cleared:
        logger.info("Community membership cleared user=%s reason=expired_or_missing", user_id)
        return None
    # A broadcast may have refreshed the group between the read and cleanup.
    current = table("users").get_item(Key={"id": user_id}, ConsistentRead=True).get("Item", {})
    group = table("groups").get_item(Key={"id": group_id}, ConsistentRead=True).get("Item", {})
    return group_id if current.get("group") == group_id and group.get("ttl", 0) > int(time.time()) else None


def _clear_membership(user_id, group_id):
    """Clear only this membership; a concurrent new membership must survive."""
    try:
        table("users").update_item(
            Key={"id": user_id}, UpdateExpression="REMOVE #g",
            ConditionExpression="#g = :g",
            ExpressionAttributeNames={"#g": "group"},
            ExpressionAttributeValues={":g": group_id},
        )
        return True
    except ClientError as error:
        if _is_condition_failure(error):
            return False
        raise


def community_snapshot(group_id, user_id):
    row = table("groups").get_item(Key={"id": group_id}, ConsistentRead=True).get("Item", {})
    if row.get("ttl", 0) <= int(time.time()) or user_id not in row.get("users", set()):
        return {}
    return row


async def community_member_names(member_ids):
    users = table("users")
    ids = sorted(member_ids)
    names = {}
    for offset in range(0, len(ids), 100):
        pending = {users.name: {
            "Keys": [{"id": uid} for uid in ids[offset:offset + 100]],
            "ProjectionExpression": "id, #n",
            "ExpressionAttributeNames": {"#n": "name"},
        }}
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(0.05 * (2 ** (attempt - 1)))
            result = users.meta.client.batch_get_item(RequestItems=pending)
            names.update((row["id"], " ".join((row.get("name") or "").split()))
                         for row in result.get("Responses", {}).get(users.name, ()))
            pending = result.get("UnprocessedKeys")
            if not pending:
                break
    return sorted((names.get(uid) or "Name unavailable" for uid in ids), key=str.casefold)


def _song_title(song_number):
    return sub(r"[^\W\d_]+(?:['’][^\W\d_]+)*", lambda match: match[0].capitalize(),
               TITLES.get(song_number, song_number))


def community_token(group_id):
    return sha256(group_id.encode()).hexdigest()[:24]


def _invitation_key(window_id, user_id):
    return {"id": f"invite:{window_id}:{user_id}"}


def _join_invitation(window_id, user):
    key = _invitation_key(window_id, user.id)
    for _ in range(3):
        invitation = table("groups").get_item(Key=key, ConsistentRead=True).get("Item")
        if not invitation:
            return "unavailable", None
        group_id = invitation["group"]
        account = table("users").get_item(Key={"id": user.id}, ConsistentRead=True)
        if "Item" not in account:
            return "unavailable", None
        active = get_active_group(user.id, account)
        if active == group_id:
            return "already_joined", invitation
        if invitation.get("consumed"):
            return "unavailable", None
        now = int(time.time())
        if invitation["ttl"] <= now:
            return "expired", None
        if active:
            return "other_community", None

        group = table("groups").get_item(Key={"id": group_id}, ConsistentRead=True).get("Item", {})
        if group.get("ttl", 0) <= now:
            return "expired", None
        members = group.get("users", set())
        condition = "attribute_exists(id) AND #ttl > :now"
        names = {"#ttl": "ttl", "#u": "users"}
        values = {":now": now, ":member": {user.id}}
        update = "ADD #u :member"
        # Only the first transition from one to two members extends the founding TTL.
        names["#founding"] = "founding"
        if group.get("founding"):
            condition += " AND attribute_exists(#founding)"
            if members:
                condition += " AND size(#u) = :one"
                values.update({":one": 1, ":expires": now + GROUP_TTL_SECONDS})
                update = "SET #ttl = :expires REMOVE #founding ADD #u :member"
            else:
                condition += " AND attribute_not_exists(#u)"
        else:
            condition += " AND attribute_not_exists(#founding)"

        if _transact([
            _membership_update(user.id, group_id),
            {"Update": {
                "TableName": table("groups").name, "Key": {"id": group_id},
                "UpdateExpression": update, "ConditionExpression": condition,
                "ExpressionAttributeNames": names, "ExpressionAttributeValues": values,
            }},
            {"Update": {
                "TableName": table("groups").name, "Key": key,
                "UpdateExpression": "SET #used = :yes",
                "ConditionExpression": "#ttl > :now AND attribute_not_exists(#used)",
                "ExpressionAttributeNames": {"#ttl": "ttl", "#used": "consumed"},
                "ExpressionAttributeValues": {":yes": True, ":now": now},
            }},
        ]):
            return "joined", invitation
    return "unavailable", None


async def accept_invitation(query, save_log, user, window_id):
    status, invitation = _join_invitation(window_id, user)
    if status not in {"joined", "already_joined"}:
        await query.answer(templates.community_join_alerts[status], show_alert=True)
        return
    group_id = invitation["group"]
    song = invitation["song"]
    source = invitation["source"]
    details = {"community_id": group_id, "window_id": window_id, "source": source}
    if status == "joined":
        safe_log(save_log, user, "COMMUNITY_JOIN", song,
                 {**details, "reason": "formation" if source == "formation" else "invitation"})
    try:
        if status == "already_joined":
            await query.answer(templates.community_join_alerts[status], show_alert=True)
        else:
            await query.answer()
    except TelegramError:
        logger.warning("Could not answer Community join callback")
    if status == "already_joined":
        markup = getattr(getattr(query, "message", None), "reply_markup", None)
        if not markup or not any(button.callback_data == f"CJ {window_id}"
                                 for row in markup.inline_keyboard for button in row):
            return
    text = templates.community_joined.format(title=_song_title(song))
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(
        templates.community_members_button, callback_data=f"CM {community_token(group_id)}"
    )]])
    try:
        await query.edit_message_text(text, reply_markup=markup, connect_timeout=2, read_timeout=2,
                                      write_timeout=2, pool_timeout=2)
    except TelegramError as error:
        logger.warning("Could not edit Community join confirmation")
        safe_log(save_log, user, "ERROR", song, {
            **details, "action": "COMMUNITY_JOIN_CONFIRMATION", "error": type(error).__name__,
        })


async def _invite(context, save_log, uid, row, song_number, *, check_membership=True):
    now = int(time.time())
    if not row.get("window_id") or row["ttl"] <= now:
        return False
    if check_membership:
        account = table("users").get_item(Key={"id": uid}, ConsistentRead=True)
        if "Item" not in account or get_active_group(uid, account):
            return False
    invitation = {
        **_invitation_key(row["window_id"], uid), "group": row["group"],
        "source": row["source"], "song": song_number, "ttl": row["ttl"],
    }
    invitations = table("groups")
    try:
        invitations.put_item(
            Item=invitation,
            ConditionExpression="attribute_not_exists(id) OR retry_after <= :now",
            ExpressionAttributeValues={":now": now},
        )
    except ClientError as error:
        if _is_condition_failure(error):
            return False
        raise
    details = {"community_id": row["group"], "window_id": row["window_id"], "source": row["source"]}
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(
        templates.community_join_button, callback_data=f"CJ {row['window_id']}"
    )]])
    try:
        await context.bot.send_message(
            chat_id=int(uid), text=templates.community_invitation.format(title=_song_title(song_number)),
            reply_markup=markup, protect_content=True,
            connect_timeout=2, read_timeout=2, write_timeout=2, pool_timeout=2,
        )
    except TelegramError as error:
        logger.warning("Could not send Community invitation")
        safe_log(save_log, log_user(uid), "ERROR", song_number, {
            **details, "action": "COMMUNITY_INVITE", "error": type(error).__name__,
        })
        # Telegram explicitly rejected a rate-limited send. A later lookup may
        # retry after the cooldown. Ambiguous timeouts keep the original claim.
        if isinstance(error, RetryAfter):
            delay = error.retry_after
            if isinstance(delay, timedelta):
                delay = delay.total_seconds()
            retry_at = ceil(time.time() + delay)
            if retry_at < row["ttl"]:
                invitations.update_item(
                    Key=_invitation_key(row["window_id"], uid),
                    UpdateExpression="SET retry_after = :retry",
                    ConditionExpression="attribute_exists(id)",
                    ExpressionAttributeValues={":retry": retry_at},
                )
        return False
    safe_log(save_log, log_user(uid), "COMMUNITY_INVITE", song_number, details)
    return True


def leave_group(user_id, group_id, save_log=None, user=None, reason="user_request"):
    removed = _transact([
        {"Update": {
            "TableName": table("groups").name, "Key": {"id": group_id},
            "UpdateExpression": "DELETE #u :u",
            "ConditionExpression": "attribute_exists(id)",
            "ExpressionAttributeNames": {"#u": "users"},
            "ExpressionAttributeValues": {":u": {user_id}},
        }},
        {"Update": {
            "TableName": table("users").name, "Key": {"id": user_id},
            "UpdateExpression": "REMOVE #g", "ConditionExpression": "#g = :g",
            "ExpressionAttributeNames": {"#g": "group"},
            "ExpressionAttributeValues": {":g": group_id},
        }},
    ])
    if not removed:
        # Deleted group IDs are never reused. Avoid recreating an empty group.
        group = table("groups").get_item(Key={"id": group_id}, ConsistentRead=True).get("Item")
        if not group:
            removed = _clear_membership(user_id, group_id)
    if save_log and removed:
        safe_log(save_log, user or log_user(user_id), "COMMUNITY_LEAVE", None,
                 {"community_id": group_id, "reason": reason})


def try_mark_sent(group_id, song_number, sender_id):
    """Reserve a song and return members; None means inactive or already sent.
    A singleton snapshot is returned without reserving the song.
    The atomic claim checks membership and prevents duplicate broadcasts."""
    original_song = song_number
    song_number = community_song_key(song_number)
    # Existing groups may contain a marker written under an older edition ID.
    # Check every equivalent ID in the same atomic claim, without another read.
    editions = sorted(_song_families.get(song_number, {original_song}))
    sent_values = {f":edition{i}": edition for i, edition in enumerate(editions)}
    unsent = " AND ".join(f"NOT contains(#s, {key})" for key in sent_values)
    now = int(time.time())
    try:
        response = table("groups").update_item(
            Key={"id": group_id},
            UpdateExpression="ADD #s :s SET #ttl = :ttl",
            ConditionExpression=(
                "attribute_exists(id) AND #ttl > :now AND contains(#u, :sender) "
                "AND size(#u) > :one "
                f"AND (attribute_not_exists(#s) OR ({unsent}))"
            ),
            ExpressionAttributeNames={"#s": "sent", "#ttl": "ttl", "#u": "users"},
            ExpressionAttributeValues={
                ":s": {song_number},
                ":ttl": Decimal(now + GROUP_TTL_SECONDS),
                ":now": Decimal(now),
                **sent_values,
                ":sender": sender_id,
                ":one": 1,
            },
            ReturnValues="ALL_NEW",
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as e:
        if _is_condition_failure(e):
            old = {k: TypeDeserializer().deserialize(v)
                   for k, v in e.response.get("Item", {}).items()}
            if old.get("users") == {sender_id} and old.get("ttl", 0) > now:
                return {sender_id}
            return None
        raise
    return {int(u) for u in response["Attributes"].get("users", set())}


def unmark_sent(group_id, song_number):
    """Undo try_mark_sent when the broadcast reached nobody, so it can be retried."""
    try:
        table("groups").update_item(
            Key={"id": group_id},
            UpdateExpression="DELETE #s :s",
            ConditionExpression="attribute_exists(id)",
            ExpressionAttributeNames={"#s": "sent"},
            ExpressionAttributeValues={":s": {community_song_key(song_number)}},
        )
    except ClientError as e:
        if not _is_condition_failure(e):
            raise


# --------------------------------------------------------------------------- #
# Search events and group formation
# --------------------------------------------------------------------------- #
def _record_search(song_number, user_id, now):
    """Atomically adds the user to the song's current window and returns the
    row as it is after the write. A window that has expired is replaced."""
    song_number = community_song_key(song_number)
    names = {"#u": "users", "#ttl": "ttl", "#ts": "timestamp"}
    values = {":u": {user_id}, ":now": Decimal(now), ":ttl": Decimal(now + RECENTS_TTL_SECONDS)}
    expr = "ADD #u :u SET #ts = if_not_exists(#ts, :now), #ttl = if_not_exists(#ttl, :ttl)"
    for _ in range(2):
        try:
            return table("recents").update_item(
                Key={"song": song_number},
                UpdateExpression=expr,
                ConditionExpression="attribute_not_exists(song) OR #ttl > :now",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )["Attributes"]
        except ClientError as e:
            if not _is_condition_failure(e):
                raise
        # The row exists but its window has expired: start a fresh one. If
        # someone else replaces it first, loop once and add ourselves to theirs.
        fresh = {"song": song_number, "timestamp": Decimal(now), "users": {user_id},
                 "ttl": Decimal(now + RECENTS_TTL_SECONDS)}
        try:
            table("recents").put_item(
                Item=fresh,
                ConditionExpression="attribute_not_exists(song) OR #ttl <= :now",
                ExpressionAttributeNames={"#ttl": "ttl"},
                ExpressionAttributeValues={":now": Decimal(now)},
            )
            return fresh
        except ClientError as e:
            if not _is_condition_failure(e):
                raise
    return table("recents").get_item(Key={"song": song_number}, ConsistentRead=True)["Item"]


def tag_sent_song(group_id, song_number, now):
    """Open a broadcast window without overriding a different Community’s live tag."""
    song_key = community_song_key(song_number)
    recents = table("recents")
    ttl = now + SENT_TAG_TTL_SECONDS
    window_id = uuid4().hex
    for _ in range(2):
        try:
            return recents.update_item(
                Key={"song": song_key},
                UpdateExpression="SET #g = :g, #ttl = :ttl, #ts = if_not_exists(#ts, :now), window_id = :w, #source = :source",
                ConditionExpression="(attribute_not_exists(song) OR #ttl > :now) AND attribute_not_exists(#g)",
                ExpressionAttributeNames={"#g": "group", "#ttl": "ttl", "#ts": "timestamp", "#source": "source"},
                ExpressionAttributeValues={
                    ":g": group_id, ":ttl": ttl, ":now": now, ":w": window_id, ":source": "broadcast",
                },
                ReturnValues="ALL_NEW",
            )["Attributes"]
        except ClientError as error:
            if not _is_condition_failure(error):
                raise

        old = recents.get_item(Key={"song": song_key}, ConsistentRead=True).get("Item", {})
        if old.get("ttl", 0) > now:
            if old.get("group") != group_id:
                if old.get("group"):
                    return None
                continue
            if old.get("source") == "broadcast":
                return old
            # A broadcast can reopen its own formation or rollover song.
            # Prior searchers already had an invitation in the earlier window.
            try:
                return recents.update_item(
                    Key={"song": song_key},
                    UpdateExpression="SET #ttl = :ttl, window_id = :w, #source = :source REMOVE #u",
                    ConditionExpression="#g = :g AND #ttl = :previous_ttl AND "
                                        "(attribute_not_exists(#source) OR #source <> :source)",
                    ExpressionAttributeNames={"#g": "group", "#ttl": "ttl", "#source": "source", "#u": "users"},
                    ExpressionAttributeValues={
                        ":g": group_id, ":ttl": ttl, ":previous_ttl": old["ttl"], ":w": window_id,
                        ":source": "broadcast",
                    },
                    ReturnValues="ALL_NEW",
                )["Attributes"]
            except ClientError as error:
                if not _is_condition_failure(error):
                    raise
                continue
        fresh = {"song": song_key, "timestamp": now, "ttl": ttl, "group": group_id,
                 "window_id": window_id, "source": "broadcast"}
        try:
            recents.put_item(Item=fresh, ConditionExpression="attribute_not_exists(song) OR #ttl <= :now",
                             ExpressionAttributeNames={"#ttl": "ttl"},
                             ExpressionAttributeValues={":now": now})
            return fresh
        except ClientError as error:
            if not _is_condition_failure(error):
                raise
    return None


def _tag_search_window(group_id, song_number, now, window, window_id, source):
    return {"Update": {
        "TableName": table("recents").name, "Key": {"song": community_song_key(song_number)},
        "UpdateExpression": "SET #g = :g, #ttl = :deadline, window_id = :window, #source = :source",
        "ConditionExpression": "attribute_not_exists(#g) AND #ts = :ts AND #ttl = :ttl AND #ttl > :now",
        "ExpressionAttributeNames": {"#g": "group", "#ttl": "ttl", "#ts": "timestamp", "#source": "source"},
        "ExpressionAttributeValues": {
            ":g": group_id, ":ts": window["timestamp"], ":ttl": window["ttl"], ":now": now,
            ":deadline": now + SENT_TAG_TTL_SECONDS, ":window": window_id, ":source": source,
        },
    }}


def _form_group(song_number, now, save_log, user, window):
    """Publish an empty Community and its founding invitation window together."""
    group_id = uuid4().hex
    if _transact([
        {"Put": {
            "TableName": table("groups").name,
            "Item": {"id": group_id, "song": song_number, "created": now,
                     "ttl": now + SENT_TAG_TTL_SECONDS, "founding": True, "opt_in": True},
            "ConditionExpression": "attribute_not_exists(id)",
        }},
        _tag_search_window(group_id, song_number, now, window, group_id, "formation"),
    ]):
        if save_log:
            safe_log(save_log, user, "COMMUNITY_CREATE", song_number, {"community_id": group_id})
        return group_id
    return None


def _rollover(group_id, song_number, now, window, matching_members):
    """Extend the group only if the same search window can be tagged."""
    member_checks = {f":member{i}": uid for i, uid in enumerate(matching_members)}
    window_id = uuid4().hex
    if not _transact([
        {"Update": {
            "TableName": table("groups").name, "Key": {"id": group_id},
            "UpdateExpression": "SET #ttl = :expiry",
            "ConditionExpression": (
                "attribute_exists(opt_in) AND #ttl > :now AND " +
                " AND ".join(f"contains(#u, {placeholder})" for placeholder in member_checks)
            ),
            "ExpressionAttributeNames": {"#ttl": "ttl", "#u": "users"},
            "ExpressionAttributeValues": {":expiry": now + GROUP_TTL_SECONDS, ":now": now, **member_checks},
        }},
        _tag_search_window(group_id, song_number, now, window, window_id, "rollover"),
    ]):
        return None
    return window_id


async def _invite_searchers(context, save_log, row, song_number, candidates):
    invited = 0
    for offset in range(0, len(candidates), 8):
        invited += sum(await asyncio.gather(*(
            _invite(context, save_log, uid, row, song_number)
            for uid in candidates[offset:offset + 8]
        )))
    return invited


async def invite_recent_searchers(context, saveLog, group_id, song_number, exclude=frozenset()):
    now = int(time.time())
    group = table("groups").get_item(Key={"id": group_id}, ConsistentRead=True).get("Item", {})
    if not group.get("opt_in") or group["ttl"] <= now:
        return 0
    row = tag_sent_song(group_id, song_number, now)
    if row:
        return await _invite_searchers(context, saveLog, row, song_number, sorted(set(row.get("users", ())) - exclude))
    return 0


async def process_search_event(context, saveLog, user, song_number, active_group_id):
    now = int(time.time())
    for _ in range(2):
        row = _record_search(song_number, user.id, now)
        group_id = row.get("group")
        if not group_id:
            break
        if active_group_id:
            return
        group = table("groups").get_item(Key={"id": group_id}, ConsistentRead=True).get("Item", {})
        if group.get("ttl", 0) > now:
            await _invite(context, saveLog, user.id, row, song_number, check_membership=False)
            return
        # Reset only this song's stale tag. Concurrent searches must keep a newer window.
        try:
            table("recents").put_item(
                Item={"song": community_song_key(song_number), "timestamp": now,
                      "ttl": now + RECENTS_TTL_SECONDS, "users": {user.id}},
                ConditionExpression="#g = :g",
                ExpressionAttributeNames={"#g": "group"},
                ExpressionAttributeValues={":g": group_id},
            )
        except ClientError as error:
            if not _is_condition_failure(error):
                raise
    else:
        return

    users = sorted(row.get("users", set()))
    if len(users) < GROUP_FORMATION_THRESHOLD:
        return

    group_candidates = {}
    ungrouped = []
    for uid in users:
        account = table("users").get_item(Key={"id": uid}, ConsistentRead=True)
        if "Item" not in account:
            continue
        gid = get_active_group(uid, account)
        if gid:
            group_candidates.setdefault(gid, set()).add(uid)
        else:
            ungrouped.append(uid)

    rollover_threshold = max(2, GROUP_FORMATION_THRESHOLD)
    for gid, members in group_candidates.items():
        if len(members) < rollover_threshold:
            continue
        window_id = _rollover(gid, song_number, now, row, sorted(members)[:rollover_threshold])
        if window_id:
            if saveLog:
                safe_log(saveLog, user, "COMMUNITY_ROLLOVER", song_number, {"community_id": gid})
            invitation = table("recents").get_item(Key={"song": community_song_key(song_number)},
                                                   ConsistentRead=True).get("Item", {})
            if invitation.get("window_id") == window_id:
                await _invite_searchers(context, saveLog, invitation, song_number,
                                        sorted(set(invitation.get("users", ())) - members))
            return

    if len(ungrouped) < GROUP_FORMATION_THRESHOLD:
        return
    formed = _form_group(song_number, now, saveLog, user, row)
    if formed:
        invitation = table("recents").get_item(Key={"song": community_song_key(song_number)},
                                                ConsistentRead=True).get("Item", {})
        if invitation.get("group") == formed:
            await _invite_searchers(context, saveLog, invitation, song_number,
                                    sorted(invitation.get("users", set())))
    else:
        # A concurrent opener may have published the invite after this search.
        winning_row = table("recents").get_item(Key={"song": community_song_key(song_number)},
                                                ConsistentRead=True).get("Item", {})
        if winning_row.get("group"):
            await _invite(context, saveLog, user.id, winning_row, song_number)
