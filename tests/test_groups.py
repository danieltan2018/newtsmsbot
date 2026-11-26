"""Community invitation, membership and broadcast tests against DynamoDB."""
import asyncio
import time
from types import SimpleNamespace

import pytest

import groups

SONG = "TSMS 28"


class FakeBot:
    def __init__(self, fail_for=()):
        self.invitations = []
        self.accepted = 0
        self.sent = []          # (chat_id, text)
        self.fail_for = set(fail_for)

    async def send_message(self, chat_id, text, **kw):
        assert isinstance(chat_id, int), "Telegram chat IDs must be JSON-serializable integers"
        if chat_id in self.fail_for:
            from telegram.error import Forbidden
            raise Forbidden("bot was blocked by the user")
        self.sent.append((chat_id, text))
        markup = kw.get("reply_markup")
        if markup:
            button = markup.inline_keyboard[0][0]
            if button.callback_data.startswith("CJ "):
                self.invitations.append((chat_id, button.callback_data.split()[1]))


def make_ctx(fail_for=()):
    return SimpleNamespace(bot=FakeBot(fail_for))


LOGS = []


def save_log(user, event, request, response):
    LOGS.append((user.id, event, request, response))


def user(uid):
    return SimpleNamespace(id=uid, full_name=f"User {uid}", username=None)


def register(dynamo, *uids):
    for uid in uids:
        dynamo.Table("test_users").put_item(Item={"id": uid, "name": f"User {uid}", "phone": "65", "state": 3})


def db_user(dynamo, uid):
    return dynamo.Table("test_users").get_item(Key={"id": uid})


def active_group(dynamo, uid):
    row = db_user(dynamo, uid)
    return groups.get_active_group(uid, row) if "Item" in row else None


class JoinQuery:
    def __init__(self):
        self.answers = []
        self.confirmations = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)

    async def edit_message_text(self, text, **kwargs):
        self.confirmations.append((text, kwargs["reply_markup"]))


def accept(uid, window, save=save_log, query=None):
    query = query or JoinQuery()
    asyncio.run(groups.accept_invitation(query, save, user(uid), window))
    return query


def accept_new_invitations(ctx, save=save_log):
    bot = ctx.bot
    for uid, window in bot.invitations[bot.accepted:]:
        accept(uid, window, save)
    bot.accepted = len(bot.invitations)


def search(dynamo, ctx, uid, song=SONG, *, accept_invites=True, save=save_log):
    asyncio.run(groups.process_search_event(ctx, save, user(uid), song, active_group(dynamo, uid)))
    if accept_invites:
        accept_new_invitations(ctx, save)
    return active_group(dynamo, uid)


def group_records(dynamo):
    return [record for record in dynamo.Table("test_groups").scan()["Items"]
            if not record["id"].startswith("invite:")]


def advance_clock(monkeypatch, seconds):
    later = time.time() + seconds
    monkeypatch.setattr(groups.time, "time", lambda: later)


@pytest.fixture(autouse=True)
def _reset_logs():
    LOGS.clear()


def test_three_searchers_are_invited_and_join_only_on_acceptance(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        assert search(dynamo, ctx, uid, accept_invites=False) is None
    assert sorted(ctx.bot.invitations) == [(uid, ctx.bot.invitations[0][1]) for uid in (1, 2, 3)]
    assert [row[1] for row in LOGS].count("COMMUNITY_INVITE") == 3
    assert not any(row[1] == "COMMUNITY_JOIN" for row in LOGS)
    window = ctx.bot.invitations[0][1]
    first = accept(1, window)
    second = accept(2, window)
    assert first.confirmations == second.confirmations
    assert active_group(dynamo, 1) == active_group(dynamo, 2) == window
    assert active_group(dynamo, 3) is None
    assert groups.community_snapshot(window, 1)["users"] == {1, 2}
    assert [row[1] for row in LOGS].count("COMMUNITY_CREATE") == 1
    assert [row[1] for row in LOGS].count("COMMUNITY_JOIN") == 2


def test_same_user_searching_three_times_does_not_form(dynamo):
    register(dynamo, 1)
    ctx = make_ctx()
    for _ in range(3):
        assert search(dynamo, ctx, 1) is None


def test_logging_outage_does_not_abort_membership_changes(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()

    def fail(*args):
        raise RuntimeError("log storage unavailable")

    for uid in (1, 2, 3):
        asyncio.run(groups.process_search_event(ctx, fail, user(uid), SONG, active_group(dynamo, uid)))
    accept_new_invitations(ctx, fail)
    assert len({active_group(dynamo, uid) for uid in (1, 2, 3)}) == 1
    assert active_group(dynamo, 1)
    assert {uid for uid, _ in ctx.bot.sent} == {1, 2, 3}


def test_two_searchers_then_window_expires(dynamo, monkeypatch):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    search(dynamo, ctx, 1); search(dynamo, ctx, 2)
    advance_clock(monkeypatch, groups.RECENTS_TTL_SECONDS + 1)
    assert search(dynamo, ctx, 3) is None                              # fresh window, count restarts


def test_fourth_late_searcher_joins_existing_group(dynamo):
    register(dynamo, 1, 2, 3, 4)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    g = groups.get_active_group(1, db_user(dynamo, 1))
    assert search(dynamo, ctx, 4) == g


@pytest.mark.parametrize("editions", [
    ("TSMS 24", "HGG 523", "TSMS 24"),
    ("HGG 500", "TSMS 579", "HGG 500"),
    ("TSMS 607", "TSMS 652", "TSMS 607"),
])
def test_equivalent_editions_form_and_join_one_community(dynamo, editions):
    register(dynamo, 1, 2, 3, 4)
    ctx = make_ctx()
    for uid, edition in enumerate(editions, 1):
        gid = search(dynamo, ctx, uid, edition)
    assert gid
    assert {active_group(dynamo, uid) for uid in (1, 2, 3)} == {gid}
    assert search(dynamo, ctx, 4, editions[1]) == gid
    assert len(dynamo.Table("test_recents").scan()["Items"]) == 1
    # Analytics continue to record the requested edition, not the shared key.
    assert [row[2] for row in LOGS if row[1] == "COMMUNITY_CREATE"] == [editions[2]]
    assert [row[2] for row in LOGS if row[1] == "COMMUNITY_JOIN"][-1] == editions[1]


def test_different_title_wordings_do_not_reach_formation_threshold(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid, song in [(1, "TSMS 729"), (2, "HGG 704"), (3, "TSMS 729")]:
        assert search(dynamo, ctx, uid, song) is None


def test_equivalent_edition_formation_contenders_reuse_one_group(dynamo):
    register(dynamo, 1, 2, 3)
    now = int(time.time())
    for uid, song in [(1, "TSMS 24"), (2, "HGG 523"), (3, "TSMS 24")]:
        groups._record_search(song, uid, now)
    window = dynamo.Table("test_recents").get_item(Key={"song": groups.community_song_key("TSMS 24")})["Item"]
    assert groups._form_group("HGG 523", now, None, None, window)
    assert groups._form_group("TSMS 24", now, None, None, window) is None
    assert len(group_records(dynamo)) == 1


def test_equivalent_edition_claim_checks_legacy_markers(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    gid = active_group(dynamo, 1)
    dynamo.Table("test_groups").update_item(
        Key={"id": gid}, UpdateExpression="SET sent = :sent",
        ExpressionAttributeValues={":sent": {"HGG 500"}},
    )
    assert groups.try_mark_sent(gid, "TSMS 579", 1) is None


def broadcast(dynamo, ctx, sender, song):
    """The tail of group_send: mark sent, then open the invitation."""
    g = active_group(dynamo, sender)
    members = groups.try_mark_sent(g, song, sender)
    assert members is not None
    invited = asyncio.run(groups.invite_recent_searchers(ctx, save_log, g, song, exclude=members))
    accept_new_invitations(ctx)
    return invited


def test_member_searches_do_not_invite_anyone(dynamo):
    register(dynamo, 1, 2, 3, 9)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    search(dynamo, ctx, 1, song="HGG 12")                              # member browsing
    assert search(dynamo, ctx, 9, song="HGG 12") is None
    row = dynamo.Table("test_recents").get_item(Key={"song": groups.community_song_key("HGG 12")})["Item"]
    assert "group" not in row and {int(u) for u in row["users"]} == {1, 9}   # recorded, but browsing doesn't tag group


def test_broadcast_song_invites_later_searchers(dynamo):
    register(dynamo, 1, 2, 3, 9)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    g = active_group(dynamo, 1)
    assert broadcast(dynamo, ctx, 1, "HGG 12") == 0                    # nobody had searched it yet
    assert search(dynamo, ctx, 9, song="HGG 12") == g                  # latecomer joins at once
    assert any(c == 9 and "Join this Community" in t for c, t in ctx.bot.sent)
    assert len(group_records(dynamo)) == 1


def test_broadcast_joins_people_who_searched_just_before(dynamo):
    register(dynamo, 1, 2, 3, 8, 9)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    g = active_group(dynamo, 1)
    search(dynamo, ctx, 8, song="HGG 12"); search(dynamo, ctx, 9, song="HGG 12")
    assert broadcast(dynamo, ctx, 1, "HGG 12") == 2
    assert active_group(dynamo, 8) == g and active_group(dynamo, 9) == g


def test_invitation_window_expires(dynamo, monkeypatch):
    register(dynamo, 1, 2, 3, 9)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    broadcast(dynamo, ctx, 1, "HGG 12")
    advance_clock(monkeypatch, groups.SENT_TAG_TTL_SECONDS + 1)
    assert search(dynamo, ctx, 9, song="HGG 12") is None


def test_expired_row_with_old_tag_is_replaced_on_broadcast(dynamo, monkeypatch):
    register(dynamo, 1, 2, 3, 4, 5, 6, 8)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid, song="TSMS 1")
    search(dynamo, ctx, 8, song="HGG 12")                              # 8 searched long ago
    broadcast(dynamo, ctx, 1, "HGG 12")                                # g1 invitation, now stale
    advance_clock(monkeypatch, groups.SENT_TAG_TTL_SECONDS + 1)
    for uid in (4, 5, 6): search(dynamo, ctx, uid, song="TSMS 2")
    g2 = active_group(dynamo, 4)
    assert broadcast(dynamo, ctx, 4, "HGG 12") == 0                    # stale searcher 8 not invited
    row = dynamo.Table("test_recents").get_item(Key={"song": groups.community_song_key("HGG 12")})["Item"]
    assert row["group"] == g2 and "users" not in row


def test_first_live_invitation_wins(dynamo):
    register(dynamo, 1, 2, 3, 4, 5, 6, 9)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid, song="TSMS 1")
    for uid in (4, 5, 6): search(dynamo, ctx, uid, song="TSMS 2")
    g1 = active_group(dynamo, 1)
    broadcast(dynamo, ctx, 1, "HGG 12")
    broadcast(dynamo, ctx, 4, "HGG 12")
    assert search(dynamo, ctx, 9, song="HGG 12") == g1


def test_user_is_never_in_two_groups(dynamo):
    register(dynamo, 1, 2, 3, 4, 5, 6)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid, song="TSMS 1")
    for uid in (4, 5, 6): search(dynamo, ctx, uid, song="TSMS 2")
    g1, g2 = active_group(dynamo, 1), active_group(dynamo, 4)
    broadcast(dynamo, ctx, 1, "HGG 12")                                # g1 invites on HGG 12
    assert search(dynamo, ctx, 4, song="HGG 12") == g2                 # g2 member stays in g2
    for item in group_records(dynamo):
        members = {int(u) for u in item["users"]}
        assert not (4 in members and item["id"] == g1)


@pytest.mark.parametrize("offset", [0, 1])
def test_concurrent_formation_race_yields_one_group(dynamo, offset):
    """Two requests both see the threshold reached and both try to form a group:
    exactly one group survives and everyone lands in it."""
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    now = int(time.time())
    for uid in (1, 2, 3):
        groups._record_search(SONG, uid, now)
    window = dynamo.Table("test_recents").get_item(Key={"song": SONG})["Item"]
    first = groups._form_group(SONG, now, save_log, user(1), window)
    assert first
    assert groups._form_group(SONG, now + offset, save_log, user(2), window) is None
    assert [g["id"] for g in group_records(dynamo)] == [first]
    assert all(active_group(dynamo, uid) is None for uid in (1, 2, 3))
    assert [row[1] for row in LOGS] == ["COMMUNITY_CREATE"]


def test_redelivered_update_is_idempotent(dynamo):
    """Telegram may deliver the same update twice: no duplicate DMs or groups."""
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    sent_before = len(ctx.bot.sent)
    search(dynamo, ctx, 3)
    assert len(ctx.bot.sent) == sent_before
    assert len(group_records(dynamo)) == 1


def test_expired_window_is_replaced_not_resurrected(dynamo, monkeypatch):
    register(dynamo, 1, 2, 3, 4)
    ctx = make_ctx()
    search(dynamo, ctx, 1); search(dynamo, ctx, 2)
    advance_clock(monkeypatch, groups.RECENTS_TTL_SECONDS + 1)
    search(dynamo, ctx, 3)
    row = dynamo.Table("test_recents").get_item(Key={"song": SONG})["Item"]
    assert {int(u) for u in row["users"]} == {3}                       # stale users 1, 2 dropped
    assert search(dynamo, ctx, 4) is None


def test_unmark_sent_allows_retry(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    g = active_group(dynamo, 1)
    assert groups.try_mark_sent(g, SONG, 1) is not None
    groups.unmark_sent(g, SONG)
    assert groups.try_mark_sent(g, SONG, 1) is not None


def test_broadcast_once_and_not_to_sender(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    g = groups.get_active_group(1, db_user(dynamo, 1))
    members = groups.try_mark_sent(g, SONG, 1)
    assert members == {1, 2, 3}
    assert groups.try_mark_sent(g, SONG, 1) is None                        # second send of same song blocked
    assert groups.try_mark_sent(g, "TSMS 2", 1) == {1, 2, 3}


def test_leave_removes_membership(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    g = groups.get_active_group(2, db_user(dynamo, 2))
    groups.leave_group(2, g)
    assert groups.get_active_group(2, db_user(dynamo, 2)) is None
    assert groups.try_mark_sent(g, "X 1", 1) == {1, 3}


def test_expired_group_is_cleared_lazily(dynamo, monkeypatch):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3): search(dynamo, ctx, uid)
    g = groups.get_active_group(1, db_user(dynamo, 1))
    advance_clock(monkeypatch, groups.GROUP_TTL_SECONDS + 1)
    assert groups.get_active_group(1, db_user(dynamo, 1)) is None
    assert groups.try_mark_sent(g, "X 1", 1) is None
    assert "group" not in db_user(dynamo, 1)["Item"]


def test_failed_invitation_does_not_join_and_logs_error(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx(fail_for={2})
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    assert active_group(dynamo, 2) is None
    assert any(row[0] == 2 and row[1] == "ERROR" and row[3]["action"] == "COMMUNITY_INVITE" for row in LOGS)


def test_deleted_user_row_is_not_resurrected(dynamo):
    register(dynamo, 1, 2)          # user 3 searched earlier but their row was deleted by an admin
    ctx = make_ctx()
    search(dynamo, ctx, 1); search(dynamo, ctx, 2); search(dynamo, ctx, 3)
    assert "Item" not in dynamo.Table("test_users").get_item(Key={"id": 3})


def test_invitation_join_records_song_and_reason(dynamo):
    register(dynamo, 1, 2, 3, 4)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    broadcast(dynamo, ctx, 1, "TSMS 29")
    LOGS.clear()
    search(dynamo, ctx, 4, "TSMS 29")
    invitation, joined = LOGS
    assert invitation[:3] == (4, "COMMUNITY_INVITE", "TSMS 29")
    assert joined == (4, "COMMUNITY_JOIN", "TSMS 29", {**invitation[3], "reason": "invitation"})
    assert joined[3]["community_id"] == active_group(dynamo, 4)
    assert joined[3]["source"] == "broadcast"


def test_leave_logs_once_with_reason(dynamo):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    gid = active_group(dynamo, 1)
    LOGS.clear()
    groups.leave_group(1, gid, save_log, user(1))
    groups.leave_group(1, gid, save_log, user(1))
    assert LOGS == [(1, "COMMUNITY_LEAVE", None,
                     {"community_id": gid, "reason": "user_request"})]


@pytest.mark.parametrize("deleted", [False, True])
def test_expiry_clears_pointer_without_dynamo_log(dynamo, monkeypatch, deleted):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    stale = db_user(dynamo, 1)
    if deleted:
        dynamo.Table("test_groups").delete_item(Key={"id": stale["Item"]["group"]})
    else:
        advance_clock(monkeypatch, groups.GROUP_TTL_SECONDS + 1)
    LOGS.clear()
    assert groups.get_active_group(1, stale) is None
    assert groups.get_active_group(1, stale) is None
    assert LOGS == []
    assert "group" not in db_user(dynamo, 1)["Item"]


def test_stale_expiry_preserves_new_membership(dynamo):
    register(dynamo, 1)
    dynamo.Table("test_users").update_item(
        Key={"id": 1}, UpdateExpression="SET #g = :g",
        ExpressionAttributeNames={"#g": "group"}, ExpressionAttributeValues={":g": "new"})
    stale = {"Item": {"id": 1, "group": "old"}}
    assert groups.get_active_group(1, stale) is None
    assert db_user(dynamo, 1)["Item"]["group"] == "new"
    assert LOGS == []


def test_lifecycle_rows_retain_eight_field_schema(dynamo, monkeypatch):
    import lambda_function as lf
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, save=lf.saveLog)
    gid = active_group(dynamo, 1)
    groups.leave_group(1, gid, lf.saveLog, user(1))
    stale = db_user(dynamo, 2)
    advance_clock(monkeypatch, groups.GROUP_TTL_SECONDS + 1)
    groups.get_active_group(2, stale)
    rows = dynamo.Table("test_logs").scan()["Items"]
    assert len(rows) == 8
    assert {r["event"] for r in rows} == {
        "COMMUNITY_CREATE", "COMMUNITY_INVITE", "COMMUNITY_JOIN", "COMMUNITY_LEAVE"}
    fields = {"user_id", "name", "username", "timestamp", "timestamp_iso", "event", "request", "response"}
    assert all(set(r) == fields for r in rows)


def test_confirmation_failure_preserves_join_and_logs_error(dynamo):
    from telegram.error import NetworkError

    class FailingQuery(JoinQuery):
        async def edit_message_text(self, text, **kwargs):
            assert LOGS[-1][1] == "COMMUNITY_JOIN"
            raise NetworkError("timeout")

    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, accept_invites=False)
    window = ctx.bot.invitations[0][1]
    accept(1, window, query=FailingQuery())
    assert active_group(dynamo, 1) == window
    assert LOGS[-1][1] == "ERROR"
    assert LOGS[-1][3]["action"] == "COMMUNITY_JOIN_CONFIRMATION"


def test_community_log_failure_cooldown_and_context_reset(monkeypatch):
    from db import community_log_write
    calls = []

    def fail(*args):
        assert community_log_write.get()
        calls.append(args)
        raise RuntimeError("database unavailable")

    groups.safe_log(fail, user(1), "COMMUNITY_SEND", SONG, {})
    assert not community_log_write.get()
    groups.safe_log(fail, user(2), "COMMUNITY_RECEIVE", SONG, {})
    assert len(calls) == 1  # don't stall every recipient during an outage
    monkeypatch.setattr(groups, "_log_retry_at", 0.0)
    groups.safe_log(save_log, user(1), "COMMUNITY_SEND", SONG, {})
    assert len(LOGS) == 1 and not community_log_write.get()


def test_only_community_logs_use_bounded_client(dynamo):
    import db
    config = db.community_dynamodb.meta.client.meta.config
    assert config.connect_timeout == config.read_timeout == 0.5
    assert config.retries["total_max_attempts"] == 1
    assert db.table("logs").meta.client is db.dynamodb.meta.client
    observed = []

    def inspect(*args):
        observed.append(db.table("logs").meta.client)
        # State operations must retain their ordinary client even inside a log call.
        assert db.table("users").meta.client is db.dynamodb.meta.client

    groups.safe_log(inspect, user(1), "COMMUNITY_SEND", SONG, {})
    assert observed == [db.community_dynamodb.meta.client]
    assert db.table("logs").meta.client is db.dynamodb.meta.client


def test_competing_broadcast_preserves_invitation_without_retry_writes(dynamo, monkeypatch):
    from unittest.mock import Mock
    groups.tag_sent_song("community-a", SONG, 1000)
    recents = dynamo.Table("test_recents")
    before = recents.get_item(Key={"song": SONG})["Item"]
    spy = Mock(wraps=recents)
    original = groups.table
    monkeypatch.setattr(groups, "table", lambda name: spy if name == "recents" else original(name))
    assert groups.tag_sent_song("community-b", SONG, 1000 + groups.SENT_TAG_TTL_SECONDS - 10) is None
    assert recents.get_item(Key={"song": SONG})["Item"] == before
    assert before["ttl"] == 1000 + groups.SENT_TAG_TTL_SECONDS
    assert spy.update_item.call_count == 1
    spy.put_item.assert_not_called()


@pytest.mark.parametrize("seconds,forms", [(60, True), (107, True), (119, True), (120, False), (121, False)])
def test_two_minute_formation_boundary(dynamo, monkeypatch, seconds, forms):
    register(dynamo, 1, 2, 3)
    now = int(time.time())
    monkeypatch.setattr(groups.time, "time", lambda: now)
    ctx = make_ctx()
    assert search(dynamo, ctx, 1) is None
    monkeypatch.setattr(groups.time, "time", lambda: now + 59)
    assert search(dynamo, ctx, 2) is None
    monkeypatch.setattr(groups.time, "time", lambda: now + seconds)
    gid = search(dynamo, ctx, 3)
    assert bool(gid) is forms
    if forms:
        assert {active_group(dynamo, uid) for uid in (1, 2, 3)} == {gid}
    else:
        assert active_group(dynamo, 1) is active_group(dynamo, 2) is None
        assert dynamo.Table("test_recents").get_item(Key={"song": SONG})["Item"]["users"] == {3}


@pytest.mark.parametrize("seconds,joins", [(107, True), (119, True), (149, True), (150, False)])
def test_formation_invitation_gives_fresh_two_minute_window(dynamo, monkeypatch, seconds, joins):
    register(dynamo, 1, 2, 3, 9)
    now = int(time.time())
    monkeypatch.setattr(groups.time, "time", lambda: now)
    ctx = make_ctx()
    search(dynamo, ctx, 1)
    monkeypatch.setattr(groups.time, "time", lambda: now + 30)
    search(dynamo, ctx, 2)
    gid = search(dynamo, ctx, 3)
    assert gid
    monkeypatch.setattr(groups.time, "time", lambda: now + seconds)
    assert search(dynamo, ctx, 9) == (gid if joins else None)
    assert active_group(dynamo, 1) == gid


@pytest.mark.parametrize("seconds,joins", [(60, True), (107, True), (119, True), (120, False), (121, False)])
def test_two_minute_broadcast_join_boundary(dynamo, monkeypatch, seconds, joins):
    register(dynamo, 1, 2, 3, 9)
    now = int(time.time())
    monkeypatch.setattr(groups.time, "time", lambda: now)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    gid = active_group(dynamo, 1)
    broadcast(dynamo, ctx, 1, "HGG 12")
    monkeypatch.setattr(groups.time, "time", lambda: now + seconds)
    assert search(dynamo, ctx, 9, song="HGG 12") == (gid if joins else None)


def test_founder_expires_without_second_acceptance(dynamo, monkeypatch):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, accept_invites=False)
    window = ctx.bot.invitations[0][1]
    accept(1, window)
    assert active_group(dynamo, 1) == window
    advance_clock(monkeypatch, groups.SENT_TAG_TTL_SECONDS)
    assert active_group(dynamo, 1) is None
    assert accept(2, window).answers == ["This invitation has expired."]


def test_invite_is_recipient_bound_and_cannot_be_reused_after_leave(dynamo):
    register(dynamo, 1, 2, 3, 4)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, accept_invites=False)
    window = ctx.bot.invitations[0][1]
    assert accept(4, window).answers == ["This invitation is no longer available."]
    accept(1, window)
    assert accept(1, window).answers == ["You’re already in this Community."]
    groups.leave_group(1, window)
    assert accept(1, window).answers == ["This invitation is no longer available."]
    accept(2, window)
    assert active_group(dynamo, 2) == window


@pytest.mark.parametrize("title,expected", [
    ("DON'T BE AFRAID", "Don't Be Afraid"),
    ("DON’T BE AFRAID", "Don’t Be Afraid"),
    ("GOD'S LOVE & MERCY", "God's Love & Mercy"),
    ("THE EVER-LASTING WORD", "The Ever-Lasting Word"),
])
def test_join_message_title_preserves_apostrophe_casing(dynamo, monkeypatch, title, expected):
    monkeypatch.setitem(groups.TITLES, SONG, title)
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    assert len(ctx.bot.sent) == 3
    assert all(expected in text for _, text in ctx.bot.sent)


def test_recent_searchers_in_other_communities_do_not_meet_threshold(dynamo):
    register(dynamo, 1, 2, 3, 4, 5, 6)
    ctx = make_ctx()
    for uid in (1, 2):
        search(dynamo, ctx, uid, SONG)
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, 'TSMS 29')
    ctx.bot.sent.clear()
    LOGS.clear()
    assert search(dynamo, ctx, 4, SONG) is None
    assert ctx.bot.sent == [] and LOGS == []
    assert len(group_records(dynamo)) == 1
    assert search(dynamo, ctx, 5, SONG) is None
    gid = search(dynamo, ctx, 6, SONG)
    assert {active_group(dynamo, u) for u in (4, 5, 6)} == {gid}
    assert {uid for uid, _ in ctx.bot.sent} == {4, 5, 6}


def test_expiry_cleanup_loses_to_concurrent_ttl_refresh(dynamo, monkeypatch):
    register(dynamo, 1)
    now = int(time.time())
    users = dynamo.Table('test_users')
    gt = dynamo.Table('test_groups')
    users.put_item(Item={'id': 1, 'group': 'g'})
    gt.put_item(Item={'id': 'g', 'ttl': now - 1, 'users': {1, 2}})
    real_transact = groups._transact

    def refreshed_before_cleanup(items):
        gt.update_item(Key={'id': 'g'}, UpdateExpression='SET #t = :t',
                       ExpressionAttributeNames={'#t': 'ttl'},
                       ExpressionAttributeValues={':t': now + 3600})
        return real_transact(items)

    monkeypatch.setattr(groups, '_transact', refreshed_before_cleanup)
    assert active_group(dynamo, 1) == 'g'
    assert db_user(dynamo, 1)['Item']['group'] == 'g'


def test_membership_lookup_ignores_eventually_consistent_missing_snapshot(dynamo, monkeypatch):
    from unittest.mock import Mock
    register(dynamo, 1)
    dynamo.Table('test_users').put_item(Item={'id': 1, 'group': 'g'})
    gt = dynamo.Table('test_groups')
    gt.put_item(Item={'id': 'g', 'users': {1}, 'ttl': int(time.time()) + 3600})
    spy = Mock(wraps=gt)
    spy.get_item.side_effect = lambda **kwargs: gt.get_item(**kwargs) if kwargs.get('ConsistentRead') else {}
    original = groups.table
    monkeypatch.setattr(groups, 'table', lambda name: spy if name == 'groups' else original(name))
    assert active_group(dynamo, 1) == 'g'
    assert db_user(dynamo, 1)['Item']['group'] == 'g'


def test_transaction_service_failure_is_not_treated_as_contention(dynamo, monkeypatch):
    from botocore.exceptions import ClientError
    client = dynamo.meta.client
    def unavailable(**kwargs):
        raise ClientError({'Error': {'Code': 'TransactionCanceledException'},
                           'CancellationReasons': [{'Code': 'ProvisionedThroughputExceeded'}]},
                          'TransactWriteItems')
    monkeypatch.setattr(client, 'transact_write_items', unavailable)
    with pytest.raises(ClientError):
        groups._transact([groups._membership_update(1, 'g')])


def test_replaced_formation_window_does_not_join_old_searchers(dynamo, monkeypatch):
    register(dynamo, 1, 2, 3, 4, 5, 6)
    now = int(time.time())
    for uid in (1, 2, 3):
        groups._record_search(SONG, uid, now)
    real_transact = groups._transact
    def replace_before_commit(items):
        dynamo.Table('test_recents').put_item(Item={
            'song': SONG, 'users': {4, 5, 6}, 'timestamp': now + 1, 'ttl': now + 61})
        return real_transact(items)
    monkeypatch.setattr(groups, '_transact', replace_before_commit)
    window = dynamo.Table('test_recents').get_item(Key={'song': SONG})['Item']
    assert groups._form_group(SONG, now, None, None, window) is None
    assert group_records(dynamo) == []
    assert all('group' not in db_user(dynamo, uid)['Item'] for uid in range(1, 7))


def test_group_rollover_when_threshold_members_search_new_song(dynamo):
    register(dynamo, 1, 2, 3, 4)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    gid = active_group(dynamo, 1)
    assert gid

    # Member 1 searches new song
    search(dynamo, ctx, 1, song="HGG 52")
    recents = dynamo.Table("test_recents").get_item(Key={"song": groups.community_song_key("HGG 52")})["Item"]
    assert "group" not in recents

    # Member 2 searches new song
    search(dynamo, ctx, 2, song="HGG 52")
    recents = dynamo.Table("test_recents").get_item(Key={"song": groups.community_song_key("HGG 52")})["Item"]
    assert "group" not in recents

    # Member 3 searches new song -> threshold reached! Rollover triggers!
    search(dynamo, ctx, 3, song="HGG 52")
    recents = dynamo.Table("test_recents").get_item(Key={"song": groups.community_song_key("HGG 52")})["Item"]
    assert recents.get("group") == gid

    # Existing members stay in the same group
    assert {active_group(dynamo, u) for u in (1, 2, 3)} == {gid}

    # An ungrouped newcomer searches HGG 52 and joins the existing community via invitation
    assert search(dynamo, ctx, 4, song="HGG 52") == gid
    members = {int(u) for u in dynamo.Table("test_groups").get_item(Key={"id": gid})["Item"]["users"]}
    assert members == {1, 2, 3, 4}

    # Verify rollover log
    rollovers = [l for l in LOGS if l[1] == "COMMUNITY_ROLLOVER"]
    assert len(rollovers) == 1
    assert rollovers[0][2] == "HGG 52" and rollovers[0][3] == {"community_id": gid}


def test_group_rollover_extends_group_ttl(dynamo, monkeypatch):
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    now = int(time.time())
    monkeypatch.setattr(groups.time, "time", lambda: now)
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    gid = active_group(dynamo, 1)
    group_row = dynamo.Table("test_groups").get_item(Key={"id": gid})["Item"]
    assert int(group_row["ttl"]) == now + groups.GROUP_TTL_SECONDS

    # 10 minutes later, members search a new song
    later = now + 600
    monkeypatch.setattr(groups.time, "time", lambda: later)
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, song="TSMS 50")

    refreshed_row = dynamo.Table("test_groups").get_item(Key={"id": gid})["Item"]
    assert int(refreshed_row["ttl"]) == later + groups.GROUP_TTL_SECONDS


def test_group_ttl_default_is_twenty_minutes():
    assert groups.GROUP_TTL_SECONDS == 1200


def test_rollover_invites_earlier_ungrouped_searcher(dynamo):
    register(dynamo, 1, 2, 3, 9)
    ctx = make_ctx()
    # Form Group G
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    gid = active_group(dynamo, 1)

    # Ungrouped User 9 searches the new song FIRST
    search(dynamo, ctx, 9, song="HGG 80")
    assert active_group(dynamo, 9) is None

    # Group members 1, 2, 3 search the new song -> triggers rollover
    search(dynamo, ctx, 1, song="HGG 80")
    search(dynamo, ctx, 2, song="HGG 80")
    search(dynamo, ctx, 3, song="HGG 80")

    # User 9 who searched earlier must be invited and joined into Group G
    assert active_group(dynamo, 9) == gid
    members = {int(u) for u in dynamo.Table("test_groups").get_item(Key={"id": gid})["Item"]["users"]}
    assert members == {1, 2, 3, 9}


def test_rollover_excludes_members_of_other_active_groups(dynamo):
    register(dynamo, 1, 2, 3, 4, 5, 6)
    ctx = make_ctx()
    # Form Group A (1, 2, 3) and Group B (4, 5, 6)
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, song="TSMS 1")
    gid_a = active_group(dynamo, 1)

    for uid in (4, 5, 6):
        search(dynamo, ctx, uid, song="TSMS 2")
    gid_b = active_group(dynamo, 4)

    # Member of Group B searches a song
    search(dynamo, ctx, 4, song="TSMS 10")

    # Group A members search TSMS 10 -> triggers rollover for Group A
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, song="TSMS 10")

    # Group B member 4 must remain in Group B, not joined to Group A
    assert active_group(dynamo, 4) == gid_b
    assert active_group(dynamo, 1) == gid_a




def test_concurrent_first_acceptances_extend_ttl_once(dynamo, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(groups.time, "time", lambda: now)
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, accept_invites=False)
    window = ctx.bot.invitations[0][1]
    transact = groups._transact

    def another_user_accepts_first(items):
        monkeypatch.setattr(groups, "_transact", transact)
        assert groups._join_invitation(window, user(2))[0] == "joined"
        return transact(items)

    monkeypatch.setattr(groups, "_transact", another_user_accepts_first)
    assert groups._join_invitation(window, user(1))[0] == "joined"
    group = group_records(dynamo)[0]
    assert group["users"] == {1, 2}
    assert group["ttl"] == now + groups.GROUP_TTL_SECONDS
    assert "founding" not in group

    monkeypatch.setattr(groups.time, "time", lambda: now + 30)
    assert groups._join_invitation(window, user(3))[0] == "joined"
    assert group_records(dynamo)[0]["ttl"] == group["ttl"]


def test_broadcast_foundation_song_opens_fresh_window_without_reinviting(dynamo, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(groups.time, "time", lambda: now)
    register(dynamo, 1, 2, 3, 4)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, accept_invites=False)
    window = ctx.bot.invitations[0][1]
    accept(1, window)
    accept(2, window)
    ctx.bot.accepted = len(ctx.bot.invitations)
    monkeypatch.setattr(groups.time, "time", lambda: now + 90)
    assert broadcast(dynamo, ctx, 1, SONG) == 0
    assert len(ctx.bot.invitations) == 3

    monkeypatch.setattr(groups.time, "time", lambda: now + 121)
    assert accept(3, window).answers == ["This invitation has expired."]
    assert search(dynamo, ctx, 4) == window
    row = dynamo.Table("test_recents").get_item(Key={"song": SONG})["Item"]
    assert row["source"] == "broadcast"
    assert row["window_id"] != window
    assert row["ttl"] == now + 90 + groups.SENT_TAG_TTL_SECONDS


@pytest.mark.parametrize("competing_change", ["tag", "leave"])
def test_rollover_loses_atomically_if_window_or_membership_changes(dynamo, monkeypatch, competing_change):
    now = int(time.time())
    monkeypatch.setattr(groups.time, "time", lambda: now)
    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid)
    gid = active_group(dynamo, 1)
    initial_ttl = group_records(dynamo)[0]["ttl"]

    later = now + 600
    monkeypatch.setattr(groups.time, "time", lambda: later)
    song = "HGG 52"
    for uid in (1, 2):
        search(dynamo, ctx, uid, song)
    transact = groups._transact

    def compete(items):
        monkeypatch.setattr(groups, "_transact", transact)
        if competing_change == "tag":
            groups.tag_sent_song("winning-group", song, later)
        else:
            groups.leave_group(1, gid)
        return transact(items)

    monkeypatch.setattr(groups, "_transact", compete)
    search(dynamo, ctx, 3, song)
    assert group_records(dynamo)[0]["ttl"] == initial_ttl
    assert not any(row[1] == "COMMUNITY_ROLLOVER" for row in LOGS)
    recents = dynamo.Table("test_recents").get_item(
        Key={"song": groups.community_song_key(song)})["Item"]
    assert recents.get("group") == ("winning-group" if competing_change == "tag" else None)


def test_repeat_tap_repairs_failed_confirmation_without_another_join(dynamo):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.error import NetworkError

    class FailingQuery(JoinQuery):
        async def edit_message_text(self, text, **kwargs):
            raise NetworkError("timeout")

    register(dynamo, 1, 2, 3)
    ctx = make_ctx()
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, accept_invites=False)
    window = ctx.bot.invitations[0][1]
    accept(1, window, query=FailingQuery())
    repeat = JoinQuery()
    repeat.message = SimpleNamespace(reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton("Join Community", callback_data=f"CJ {window}"),
    ]]))
    accept(1, window, query=repeat)
    assert repeat.answers == ["You’re already in this Community."]
    assert repeat.confirmations[0][1].inline_keyboard[0][0].text == "View Community Members"
    assert sum(row[1] == "COMMUNITY_JOIN" for row in LOGS) == 1


def test_rate_limited_invite_can_retry_after_cooldown(dynamo, monkeypatch):
    from telegram.error import RetryAfter

    class RateLimitedBot(FakeBot):
        tries = 0

        async def send_message(self, chat_id, text, **kwargs):
            if chat_id == 1:
                self.tries += 1
                if self.tries == 1:
                    raise RetryAfter(5)
            await super().send_message(chat_id, text, **kwargs)

    now = int(time.time())
    monkeypatch.setattr(groups.time, "time", lambda: now)
    ctx = SimpleNamespace(bot=RateLimitedBot())
    register(dynamo, 1, 2, 3)
    for uid in (1, 2, 3):
        search(dynamo, ctx, uid, accept_invites=False)
    assert {uid for uid, _ in ctx.bot.invitations} == {2, 3}
    monkeypatch.setattr(groups.time, "time", lambda: now + 4)
    search(dynamo, ctx, 1, accept_invites=False)
    assert ctx.bot.tries == 1
    monkeypatch.setattr(groups.time, "time", lambda: now + 5)
    search(dynamo, ctx, 1, accept_invites=False)
    search(dynamo, ctx, 1, accept_invites=False)
    assert ctx.bot.tries == 2
    assert [uid for uid, _ in ctx.bot.invitations].count(1) == 1
    assert [row[1] for row in LOGS if row[0] == 1] == ["ERROR", "COMMUNITY_INVITE"]


def test_roster_batches_names_and_retries_only_unprocessed_keys(dynamo, monkeypatch):
    client = dynamo.meta.client
    original = client.batch_get_item
    seen = []
    register(dynamo, 1, 2, 3)

    def partial(**kwargs):
        request = kwargs["RequestItems"]["test_users"]
        seen.append([key["id"] for key in request["Keys"]])
        if len(seen) == 1:
            result = original(RequestItems={"test_users": {**request, "Keys": request["Keys"][1:]}})
            result["UnprocessedKeys"] = {"test_users": {**request, "Keys": request["Keys"][:1]}}
            return result
        return original(**kwargs)

    monkeypatch.setattr(client, "batch_get_item", partial)
    assert asyncio.run(groups.community_member_names({1, 2, 3, 4})) == [
        "Name unavailable", "User 1", "User 2", "User 3",
    ]
    assert seen == [[1, 2, 3, 4], [1]]


def test_invitation_timeout_does_not_send_a_potential_duplicate(dynamo):
    from telegram.error import TimedOut

    class TimingOutBot(FakeBot):
        tries = 0

        async def send_message(self, chat_id, text, **kwargs):
            if chat_id == 1:
                self.tries += 1
                raise TimedOut()
            await super().send_message(chat_id, text, **kwargs)

    register(dynamo, 1, 2, 3)
    ctx = SimpleNamespace(bot=TimingOutBot())
    for uid in (1, 2, 3, 1):
        search(dynamo, ctx, uid, accept_invites=False)
    assert ctx.bot.tries == 1
    assert [row[1] for row in LOGS if row[0] == 1] == ["ERROR"]
