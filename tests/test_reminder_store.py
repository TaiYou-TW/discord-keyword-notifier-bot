"""Reminder storage, cancellation rules, and the delivery path."""

import asyncio
import time

import pytest

from conftest import FakeChannel, FakeUser, make_reminder_bot
from reminder import DELIVERY_DM, DELIVERY_PUBLIC

ALICE, BOB, EVE = 111, 222, 333


def add(
    bot,
    creator=ALICE,
    target=ALICE,
    message="喝水",
    due_in=3600,
    channel_id=9,
    delivery=DELIVERY_DM,
):
    return bot.add_reminder_sync(
        creator_id=creator,
        target_id=target,
        guild_id=1,
        channel_id=channel_id,
        message=message,
        due_ts=int(time.time()) + due_in,
        delivery=delivery,
    )


def claim_one(bot):
    return bot._claim_due_reminders_sync(int(time.time()))[0]


# ---- listing ---------------------------------------------------------------


def test_list_covers_both_directions_and_sorts_by_due(reminder_bot):
    mine = add(reminder_bot, ALICE, ALICE, due_in=10)
    for_bob = add(reminder_bot, ALICE, BOB, due_in=20)
    from_bob = add(reminder_bot, BOB, ALICE, due_in=30)

    assert [r["id"] for r in reminder_bot.list_reminders_sync(ALICE)] == [
        mine,
        for_bob,
        from_bob,
    ]
    assert sorted(r["id"] for r in reminder_bot.list_reminders_sync(BOB)) == sorted(
        [for_bob, from_bob]
    )
    assert reminder_bot.list_reminders_sync(EVE) == []


def test_list_excludes_finished_reminders(reminder_bot):
    rid = add(reminder_bot)
    reminder_bot._finish_reminder_sync(rid, "sent")
    assert reminder_bot.list_reminders_sync(ALICE) == []


# ---- cancelling ------------------------------------------------------------


def test_creator_can_cancel(reminder_bot):
    rid = add(reminder_bot, ALICE, BOB)
    assert reminder_bot.cancel_reminder_sync(rid, ALICE) == "cancelled"
    assert reminder_bot.list_reminders_sync(ALICE) == []


def test_target_can_cancel_a_reminder_aimed_at_them(reminder_bot):
    """Nobody should be stuck receiving a ping someone else scheduled."""
    rid = add(reminder_bot, ALICE, BOB)
    assert reminder_bot.cancel_reminder_sync(rid, BOB) == "cancelled"


def test_stranger_cannot_cancel_and_learns_nothing(reminder_bot):
    rid = add(reminder_bot, ALICE, BOB)
    # "not_found" rather than "forbidden": the reply must not reveal that this
    # id exists, or the command becomes an id oracle.
    assert reminder_bot.cancel_reminder_sync(rid, EVE) == "not_found"
    assert len(reminder_bot.list_reminders_sync(ALICE)) == 1


def test_unknown_id_is_not_found(reminder_bot):
    assert reminder_bot.cancel_reminder_sync(99999, ALICE) == "not_found"


def test_cancelling_twice_reports_state(reminder_bot):
    rid = add(reminder_bot)
    assert reminder_bot.cancel_reminder_sync(rid, ALICE) == "cancelled"
    assert reminder_bot.cancel_reminder_sync(rid, ALICE) == "already_done"


def test_cannot_cancel_mid_delivery(reminder_bot):
    rid = add(reminder_bot, due_in=-5)
    reminder_bot._claim_due_reminders_sync(int(time.time()))  # marks it 'sending'
    assert reminder_bot.cancel_reminder_sync(rid, ALICE) == "already_done"


def test_cancelled_reminder_is_never_delivered(reminder_bot):
    rid = add(reminder_bot, due_in=-5)
    reminder_bot.cancel_reminder_sync(rid, ALICE)
    assert reminder_bot._claim_due_reminders_sync(int(time.time()) + 10) == []


def test_cancelling_frees_the_per_user_quota(reminder_bot):
    rid = add(reminder_bot)
    assert reminder_bot.count_pending_reminders_sync(ALICE) == 1
    reminder_bot.cancel_reminder_sync(rid, ALICE)
    assert reminder_bot.count_pending_reminders_sync(ALICE) == 0


def test_quota_counts_only_your_own_reminders(reminder_bot):
    add(reminder_bot, BOB, ALICE)
    assert reminder_bot.count_pending_reminders_sync(ALICE) == 0
    assert reminder_bot.count_pending_reminders_sync(BOB) == 1


# ---- the queue -------------------------------------------------------------


def test_claiming_is_exclusive(reminder_bot):
    add(reminder_bot, due_in=-5)
    now = int(time.time())
    assert len(reminder_bot._claim_due_reminders_sync(now)) == 1
    # A second sweep must not pick the same row up again.
    assert reminder_bot._claim_due_reminders_sync(now) == []


def test_future_reminders_are_not_claimed(reminder_bot):
    add(reminder_bot, due_in=3600)
    assert reminder_bot._claim_due_reminders_sync(int(time.time())) == []


def test_restart_requeues_rows_left_mid_delivery(reminder_bot):
    add(reminder_bot, due_in=-5)
    reminder_bot._claim_due_reminders_sync(int(time.time()))  # crash happens here
    assert reminder_bot._recover_sending_reminders_sync() == 1
    assert len(reminder_bot._claim_due_reminders_sync(int(time.time()))) == 1


# ---- delivery --------------------------------------------------------------


def test_delivers_by_dm(reminder_bot):
    add(reminder_bot, ALICE, BOB, message="喝水", due_in=-5)
    row = reminder_bot._claim_due_reminders_sync(int(time.time()))[0]

    assert asyncio.run(reminder_bot._deliver_reminder(row)) == "sent"
    dms = reminder_bot.users[BOB].dms
    assert len(dms) == 1
    assert dms[0]["embed"].description == "喝水"
    assert reminder_bot.channel.sent == []


def test_falls_back_to_the_channel_when_dms_are_closed(tmp_path):
    users = {ALICE: FakeUser(ALICE), BOB: FakeUser(BOB, refuse_dm=True)}
    channel = FakeChannel()
    bot = make_reminder_bot(tmp_path / "r.db", users, channel)
    add(bot, ALICE, BOB, due_in=-5)
    row = bot._claim_due_reminders_sync(int(time.time()))[0]

    assert asyncio.run(bot._deliver_reminder(row)) == "sent"
    assert len(channel.sent) == 1
    assert channel.sent[0]["content"] == f"<@{BOB}>"
    assert channel.sent[0]["embed"].description == "喝水"


def test_failure_on_both_paths_is_reported(tmp_path):
    users = {ALICE: FakeUser(ALICE), BOB: FakeUser(BOB, refuse_dm=True)}
    bot = make_reminder_bot(tmp_path / "r.db", users, FakeChannel(fail=True))
    add(bot, ALICE, BOB, due_in=-5)
    row = bot._claim_due_reminders_sync(int(time.time()))[0]

    assert asyncio.run(bot._deliver_reminder(row)) == "failed"


def test_unresolvable_target_fails_without_raising(tmp_path):
    bot = make_reminder_bot(tmp_path / "r.db", {ALICE: FakeUser(ALICE)}, FakeChannel())
    add(bot, ALICE, 999, due_in=-5)
    row = bot._claim_due_reminders_sync(int(time.time()))[0]

    assert asyncio.run(bot._deliver_reminder(row)) == "failed"


def test_late_delivery_is_flagged(reminder_bot):
    add(reminder_bot, ALICE, BOB, message="遲到", due_in=-3600)
    row = reminder_bot._claim_due_reminders_sync(int(time.time()))[0]
    asyncio.run(reminder_bot._deliver_reminder(row))

    embed = reminder_bot.users[BOB].dms[0]["embed"]
    assert "⚠️ 延遲送達" in [field.name for field in embed.fields]


def test_on_time_delivery_is_not_flagged(reminder_bot):
    add(reminder_bot, ALICE, BOB, due_in=-1)
    row = reminder_bot._claim_due_reminders_sync(int(time.time()))[0]
    asyncio.run(reminder_bot._deliver_reminder(row))

    embed = reminder_bot.users[BOB].dms[0]["embed"]
    assert "⚠️ 延遲送達" not in [field.name for field in embed.fields]


def test_embed_credits_whoever_set_it(reminder_bot):
    add(reminder_bot, ALICE, BOB, due_in=-5)
    row = reminder_bot._claim_due_reminders_sync(int(time.time()))[0]
    asyncio.run(reminder_bot._deliver_reminder(row))
    assert "user111" in reminder_bot.users[BOB].dms[0]["embed"].footer.text

    add(reminder_bot, BOB, BOB, due_in=-5)
    row = reminder_bot._claim_due_reminders_sync(int(time.time()))[0]
    asyncio.run(reminder_bot._deliver_reminder(row))
    assert "你自己" in reminder_bot.users[BOB].dms[-1]["embed"].footer.text


def test_empty_message_still_delivers(reminder_bot):
    add(reminder_bot, ALICE, BOB, message="", due_in=-5)
    row = reminder_bot._claim_due_reminders_sync(int(time.time()))[0]
    assert asyncio.run(reminder_bot._deliver_reminder(row)) == "sent"
    assert reminder_bot.users[BOB].dms[0]["embed"].description


# ---- delivery mode ---------------------------------------------------------


def test_default_delivery_is_dm(reminder_bot):
    add(reminder_bot)
    assert reminder_bot.list_reminders_sync(ALICE)[0]["delivery"] == DELIVERY_DM


def test_delivery_mode_is_stored(reminder_bot):
    add(reminder_bot, delivery=DELIVERY_PUBLIC)
    assert reminder_bot.list_reminders_sync(ALICE)[0]["delivery"] == DELIVERY_PUBLIC


def test_unknown_delivery_mode_is_rejected(reminder_bot):
    with pytest.raises(ValueError):
        add(reminder_bot, delivery="carrier-pigeon")


def test_public_mode_posts_in_the_channel_and_does_not_dm(reminder_bot):
    add(reminder_bot, ALICE, BOB, due_in=-5, delivery=DELIVERY_PUBLIC)
    row = claim_one(reminder_bot)

    assert asyncio.run(reminder_bot._deliver_reminder(row)) == "sent"
    assert len(reminder_bot.channel.sent) == 1
    assert reminder_bot.channel.sent[0]["content"] == f"<@{BOB}>"
    # The point of public mode: it must not quietly DM instead.
    assert reminder_bot.users[BOB].dms == []


def test_public_mode_mentions_are_allowed(reminder_bot):
    add(reminder_bot, ALICE, BOB, due_in=-5, delivery=DELIVERY_PUBLIC)
    asyncio.run(reminder_bot._deliver_reminder(claim_one(reminder_bot)))

    mentions = reminder_bot.channel.sent[0]["allowed_mentions"]
    assert mentions.users is True


def test_public_mode_falls_back_to_dm(tmp_path):
    """A deleted channel must not swallow the reminder."""
    users = {ALICE: FakeUser(ALICE), BOB: FakeUser(BOB)}
    bot = make_reminder_bot(tmp_path / "r.db", users, FakeChannel(fail=True))
    add(bot, ALICE, BOB, due_in=-5, delivery=DELIVERY_PUBLIC)

    assert asyncio.run(bot._deliver_reminder(claim_one(bot))) == "sent"
    assert len(users[BOB].dms) == 1


def test_dm_mode_still_prefers_the_dm(reminder_bot):
    add(reminder_bot, ALICE, BOB, due_in=-5, delivery=DELIVERY_DM)
    asyncio.run(reminder_bot._deliver_reminder(claim_one(reminder_bot)))

    assert len(reminder_bot.users[BOB].dms) == 1
    assert reminder_bot.channel.sent == []


def test_public_mode_with_no_channel_still_dms(tmp_path):
    users = {ALICE: FakeUser(ALICE), BOB: FakeUser(BOB)}
    bot = make_reminder_bot(tmp_path / "r.db", users, None)
    add(bot, ALICE, BOB, due_in=-5, channel_id=0, delivery=DELIVERY_PUBLIC)

    assert asyncio.run(bot._deliver_reminder(claim_one(bot))) == "sent"
    assert len(users[BOB].dms) == 1


def test_both_routes_failing_in_public_mode_reports_failure(tmp_path):
    users = {ALICE: FakeUser(ALICE), BOB: FakeUser(BOB, refuse_dm=True)}
    bot = make_reminder_bot(tmp_path / "r.db", users, FakeChannel(fail=True))
    add(bot, ALICE, BOB, due_in=-5, delivery=DELIVERY_PUBLIC)

    assert asyncio.run(bot._deliver_reminder(claim_one(bot))) == "failed"


# ---- schema migration ------------------------------------------------------


def test_delivery_column_is_added_to_an_existing_table(tmp_path):
    """Databases created before this feature must migrate in place."""
    import sqlite3

    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            creator_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL DEFAULT 0,
            channel_id INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '',
            due_ts INTEGER NOT NULL,
            created_ts INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        )
        """
    )
    conn.execute(
        "INSERT INTO reminders (creator_id, target_id, message, due_ts, created_ts) "
        "VALUES (?, ?, ?, ?, ?)",
        (ALICE, BOB, "舊的提醒", int(time.time()) + 600, int(time.time())),
    )
    conn.commit()

    bot = make_reminder_bot(db)  # runs ensure_reminder_schema
    conn.close()

    rows = bot.list_reminders_sync(ALICE)
    assert len(rows) == 1
    assert rows[0]["message"] == "舊的提醒"
    # Everything that existed before the option was a DM to a user.
    assert rows[0]["delivery"] == DELIVERY_DM
    assert rows[0]["target_type"] == "user"


def test_target_type_column_is_added_to_a_table_with_delivery(tmp_path):
    """A database from the version that added delivery, but not roles."""
    import sqlite3

    db = tmp_path / "with_delivery.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            creator_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL DEFAULT 0,
            channel_id INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '',
            due_ts INTEGER NOT NULL,
            created_ts INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            delivery TEXT NOT NULL DEFAULT 'dm'
        )
        """
    )
    conn.execute(
        "INSERT INTO reminders "
        "(creator_id, target_id, message, due_ts, created_ts, delivery) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ALICE, BOB, "公開的", int(time.time()) + 600, int(time.time()), "public"),
    )
    conn.commit()

    bot = make_reminder_bot(db)
    conn.close()

    [row] = bot.list_reminders_sync(BOB)
    assert row["delivery"] == DELIVERY_PUBLIC  # untouched
    assert row["target_type"] == "user"
    # Still the target's to cancel, as before the migration.
    assert bot.cancel_reminder_sync(row["id"], BOB) == "cancelled"


def test_migration_is_idempotent(tmp_path):
    import sqlite3

    db = tmp_path / "twice.db"
    bot = make_reminder_bot(db)
    conn = sqlite3.connect(str(db))
    bot.ensure_reminder_schema(conn)  # second run must not raise
    bot.ensure_reminder_schema(conn)
    conn.commit()
    columns = [r[1] for r in conn.execute("PRAGMA table_info(reminders)")]
    conn.close()
    assert columns.count("delivery") == 1
    assert columns.count("target_type") == 1
