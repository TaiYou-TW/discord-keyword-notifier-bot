"""Reminders aimed at a role -- @everyone included -- and the rules around them.

Discord only notifies people who can see the channel a mention is posted in,
so a role reminder posted in its origin channel is already scoped to that
channel's audience. What these tests pin down is everything around that: the
bot pings exactly the role it was asked to, and only if the creator could
have pinged it themselves -- checked again when it fires -- and a reminder
that cannot be posted reaches its creator instead of vanishing.
"""

import asyncio
import time

import pytest

from conftest import (
    FakeChannel,
    FakeGuild,
    FakeMember,
    FakeUser,
    make_reminder_bot,
    make_role,
)
from reminder import (
    DELIVERY_DM,
    DELIVERY_PUBLIC,
    TARGET_ROLE,
    TARGET_USER,
    role_allowed_mentions,
    role_mention_text,
    role_ping_needs_permission,
    role_target_error,
)

GUILD = 1
CHANNEL = 9
ALICE = 111  # an ordinary member
BOB = 222  # holds "Mention @everyone, @here and All Roles"
TEAM = 5001  # a role anyone may ping
STAFF = 5002  # a role the server has not made mentionable
GONE = 5999  # a role deleted since the reminder was set

EVERYONE_ROLE = make_role(GUILD, GUILD)
TEAM_ROLE = make_role(TEAM, GUILD, "Team", mentionable=True)
STAFF_ROLE = make_role(STAFF, GUILD, "Staff", mentionable=False)


def make_bot(tmp_path, *, channel_fails=False, refuse_dm=False, **guild_kwargs):
    guild_kwargs.setdefault(
        "members", [FakeMember(ALICE), FakeMember(BOB, mention_everyone=True)]
    )
    guild = FakeGuild(GUILD, roles=[EVERYONE_ROLE, TEAM_ROLE, STAFF_ROLE], **guild_kwargs)
    users = {
        ALICE: FakeUser(ALICE, refuse_dm=refuse_dm),
        BOB: FakeUser(BOB, refuse_dm=refuse_dm),
    }
    channel = FakeChannel(fail=channel_fails, guild=guild)
    return make_reminder_bot(tmp_path / "roles.db", users, channel)


@pytest.fixture
def role_bot(tmp_path):
    return make_bot(tmp_path)


def add_role(bot, role_id, creator=ALICE, due_in=-5, **overrides):
    fields = dict(
        creator_id=creator,
        target_id=role_id,
        guild_id=GUILD,
        channel_id=CHANNEL,
        message="開會",
        due_ts=int(time.time()) + due_in,
        delivery=DELIVERY_PUBLIC,
        target_type=TARGET_ROLE,
    )
    fields.update(overrides)
    return bot.add_reminder_sync(**fields)


def deliver_next(bot):
    row = bot._claim_due_reminders_sync(int(time.time()))[0]
    return asyncio.run(bot._deliver_reminder(row))


def nobody_was_dmed(bot):
    return all(user.dms == [] for user in bot.users.values())


def failure_note(dm):
    return next(f for f in dm["embed"].fields if f.name == "⚠️ 沒能在頻道送出")


# ---- the rules -------------------------------------------------------------


def test_a_mentionable_role_needs_no_permission():
    assert role_ping_needs_permission(TEAM_ROLE) is False


def test_a_locked_role_needs_the_permission():
    assert role_ping_needs_permission(STAFF_ROLE) is True


def test_everyone_always_needs_the_permission():
    # Whatever its flag says: Discord never lets anyone @everyone for free.
    assert role_ping_needs_permission(make_role(GUILD, GUILD, mentionable=True))


def test_everyone_is_written_out_literally():
    # Role.mention would give <@&guild_id>, which does not ping @everyone.
    assert role_mention_text(EVERYONE_ROLE) == "@everyone"
    assert role_mention_text(TEAM_ROLE) == f"<@&{TEAM}>"


def test_allowed_mentions_name_exactly_one_role():
    allowed = role_allowed_mentions(TEAM_ROLE, may_ping=True).to_dict()
    assert allowed == {"parse": [], "roles": [TEAM]}


def test_allowed_mentions_for_everyone():
    allowed = role_allowed_mentions(EVERYONE_ROLE, may_ping=True).to_dict()
    assert allowed == {"parse": ["everyone"]}


@pytest.mark.parametrize("role", [TEAM_ROLE, STAFF_ROLE, EVERYONE_ROLE])
def test_allowed_mentions_without_permission_ping_nobody(role):
    assert role_allowed_mentions(role, may_ping=False).to_dict() == {"parse": []}


@pytest.mark.parametrize(
    "role, author_may, bot_may, expected",
    [
        (TEAM_ROLE, False, False, None),  # anyone may ping a mentionable role
        (STAFF_ROLE, False, False, "你在這個頻道需要"),  # the author is asked first
        (STAFF_ROLE, False, True, "你在這個頻道需要"),
        (STAFF_ROLE, True, False, "Bot"),
        (STAFF_ROLE, True, True, None),
        (EVERYONE_ROLE, False, True, "你在這個頻道需要"),
        (EVERYONE_ROLE, True, False, "Bot"),
        (EVERYONE_ROLE, True, True, None),
    ],
)
def test_role_target_error(role, author_may, bot_may, expected):
    error = role_target_error(
        role,
        author_can_mention_everyone=author_may,
        bot_can_mention_everyone=bot_may,
    )
    if expected is None:
        assert error is None
    else:
        assert error and expected in error


# ---- storage ---------------------------------------------------------------


def test_role_reminder_is_stored_as_a_public_post(role_bot):
    add_role(role_bot, TEAM, due_in=600)
    [row] = role_bot.list_reminders_sync(ALICE)
    assert row["target_type"] == TARGET_ROLE
    assert row["target_id"] == TEAM
    assert row["delivery"] == DELIVERY_PUBLIC


def test_reminders_default_to_a_user_target(role_bot):
    role_bot.add_reminder_sync(
        creator_id=ALICE, target_id=BOB, guild_id=GUILD, channel_id=CHANNEL,
        message="", due_ts=int(time.time()) + 600,
    )
    assert role_bot.list_reminders_sync(ALICE)[0]["target_type"] == TARGET_USER


def test_a_role_cannot_be_dmed(role_bot):
    with pytest.raises(ValueError):
        add_role(role_bot, TEAM, delivery=DELIVERY_DM)


@pytest.mark.parametrize("missing", ["guild_id", "channel_id"])
def test_a_role_reminder_needs_a_guild_channel(role_bot, missing):
    with pytest.raises(ValueError):
        add_role(role_bot, TEAM, **{missing: 0})


def test_unknown_target_type_is_rejected(role_bot):
    with pytest.raises(ValueError):
        add_role(role_bot, TEAM, target_type="channel")


def test_role_reminders_list_only_for_their_creator(role_bot):
    rid = add_role(role_bot, TEAM, due_in=600)
    assert [r["id"] for r in role_bot.list_reminders_sync(ALICE)] == [rid]
    assert role_bot.list_reminders_sync(BOB) == []


def test_only_the_creator_can_cancel_a_role_reminder(role_bot):
    rid = add_role(role_bot, TEAM, due_in=600)
    assert role_bot.cancel_reminder_sync(rid, BOB) == "not_found"
    assert role_bot.cancel_reminder_sync(rid, ALICE) == "cancelled"


def test_a_role_id_is_never_taken_for_a_user_id(role_bot):
    """Snowflakes don't collide in practice; the type check keeps it explicit."""
    rid = add_role(role_bot, BOB, due_in=600)  # a "role" whose id is Bob's
    assert role_bot.list_reminders_sync(BOB) == []
    assert role_bot.cancel_reminder_sync(rid, BOB) == "not_found"


def test_role_reminders_count_toward_the_creators_quota(role_bot):
    add_role(role_bot, TEAM, due_in=600)
    assert role_bot.count_pending_reminders_sync(ALICE) == 1


# ---- delivery --------------------------------------------------------------


def test_pings_the_role_in_the_channel(role_bot):
    add_role(role_bot, TEAM)
    assert deliver_next(role_bot) == "sent"

    [post] = role_bot.channel.sent
    assert post["content"] == f"<@&{TEAM}>"
    assert post["allowed_mentions"].to_dict() == {"parse": [], "roles": [TEAM]}
    assert post["embed"].description == "開會"
    assert post["embed"].footer.text == f"由 user{ALICE} 設定"
    # A role reminder is a channel post; nobody gets a DM.
    assert nobody_was_dmed(role_bot)


def test_everyone_is_posted_in_the_channel_it_was_set_in(role_bot):
    """Posted in the origin channel, @everyone reaches only the people who
    can see that channel -- Discord scopes it, no per-member pinging."""
    add_role(role_bot, GUILD, creator=BOB)
    assert deliver_next(role_bot) == "sent"

    [post] = role_bot.channel.sent
    assert post["content"] == "@everyone"
    assert post["allowed_mentions"].to_dict() == {"parse": ["everyone"]}
    assert nobody_was_dmed(role_bot)


def test_locked_role_pings_while_the_creator_still_may(role_bot):
    add_role(role_bot, STAFF, creator=BOB)
    deliver_next(role_bot)
    assert role_bot.channel.sent[0]["allowed_mentions"].to_dict()["roles"] == [STAFF]


@pytest.mark.parametrize("role_id", [STAFF, GUILD])
def test_no_ping_once_the_creator_cannot_ping_it(role_bot, role_id):
    """Set before Alice lost the permission (or before the role was locked):
    the reminder still posts, but the bot does not ping on her behalf."""
    add_role(role_bot, role_id, creator=ALICE)
    assert deliver_next(role_bot) == "sent"
    assert role_bot.channel.sent[0]["allowed_mentions"].to_dict() == {"parse": []}


def test_no_ping_once_the_creator_left_the_server(role_bot):
    add_role(role_bot, STAFF, creator=999)
    assert deliver_next(role_bot) == "sent"
    assert role_bot.channel.sent[0]["allowed_mentions"].to_dict() == {"parse": []}


def test_the_permission_check_fetches_an_uncached_member(tmp_path):
    bot = make_bot(
        tmp_path,
        members=[FakeMember(ALICE)],
        uncached=[FakeMember(BOB, mention_everyone=True)],
    )
    add_role(bot, STAFF, creator=BOB)
    deliver_next(bot)
    assert bot.channel.sent[0]["allowed_mentions"].to_dict()["roles"] == [STAFF]


def test_a_deleted_role_is_reported_to_the_creator(role_bot):
    add_role(role_bot, GONE)
    assert deliver_next(role_bot) == "failed"

    # No post pinging a role that no longer exists.
    assert role_bot.channel.sent == []
    [dm] = role_bot.users[ALICE].dms
    assert dm["embed"].description == "開會"
    assert f"身分組 {GONE}" in failure_note(dm).value


def test_a_channel_failure_is_reported_to_the_creator(tmp_path):
    bot = make_bot(tmp_path, channel_fails=True)
    add_role(bot, TEAM)
    assert deliver_next(bot) == "failed"

    [dm] = bot.users[ALICE].dms
    assert "@Team" in failure_note(dm).value
    assert bot.users[BOB].dms == []


def test_an_unreachable_creator_still_fails_without_raising(tmp_path):
    bot = make_bot(tmp_path, channel_fails=True, refuse_dm=True)
    add_role(bot, TEAM)
    assert deliver_next(bot) == "failed"


def test_a_missing_channel_is_reported_to_the_creator(tmp_path):
    users = {ALICE: FakeUser(ALICE)}
    bot = make_reminder_bot(tmp_path / "r.db", users, channel=None)
    add_role(bot, TEAM)
    assert deliver_next(bot) == "failed"
    assert len(users[ALICE].dms) == 1


# ---- labels ----------------------------------------------------------------


@pytest.mark.parametrize(
    "role_id, label",
    [(TEAM, "@Team"), (GUILD, "@everyone"), (GONE, f"身分組 {GONE}")],
)
def test_role_label(role_bot, role_id, label):
    row = {"target_id": role_id, "guild_id": GUILD, "target_type": TARGET_ROLE}
    assert role_bot.reminder_role_label(row) == label


def test_role_label_without_the_guild(tmp_path):
    bot = make_reminder_bot(tmp_path / "r.db")
    row = {"target_id": TEAM, "guild_id": GUILD, "target_type": TARGET_ROLE}
    assert bot.reminder_role_label(row) == f"身分組 {TEAM}"
