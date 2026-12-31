"""Slash-command registration and the /remind_cancel autocomplete.

Importing ``commands`` registers every command against ``bot.tree``, which is
also what validates each callback's signature and parameter types -- so these
tests catch a bad annotation that only Discord would otherwise reject.
"""

import asyncio
import time
import types
from datetime import datetime, timezone

import discord
import pytest
from discord import app_commands

import commands as commands_module  # noqa: F401  (registers the commands)
from bot import bot
from conftest import FakeGuild, FakeMember, FakeUser, make_role

ALICE, BOB = 111, 222
GUILD, CHANNEL = 1, 9
TEAM, STAFF = 5001, 5002


@pytest.fixture(scope="module")
def registered():
    return {command.name: command for command in bot.tree.walk_commands()}


@pytest.mark.parametrize("name", ["draw", "remind", "remind_list", "remind_cancel"])
def test_command_is_registered(registered, name):
    assert name in registered


def test_notify_was_renamed_not_duplicated(registered):
    assert "notify" not in registered
    # The unrelated keyword-subscription family must survive the rename.
    for name in ("notify_add", "notify_list", "notify_remove", "notify_cooldown"):
        assert name in registered


def test_every_command_has_a_description(registered):
    missing = [name for name, cmd in registered.items() if not cmd.description]
    assert missing == []


def test_draw_signature(registered):
    params = registered["draw"].parameters
    assert [p.name for p in params] == ["options", "count"]
    assert params[0].required is True
    assert params[1].required is False
    assert params[1].type is discord.AppCommandOptionType.integer


def test_remind_signature(registered):
    params = registered["remind"].parameters
    assert [p.name for p in params] == ["target", "time", "message", "delivery"]
    # One picker for people and roles alike, @everyone included.
    assert params[0].type is discord.AppCommandOptionType.mentionable
    assert params[0].required is True
    assert params[1].required is True
    assert params[2].required is False


def test_descriptions_fit_discord_limits(registered):
    # Discord rejects the whole sync if any description runs over 100.
    for name, command in registered.items():
        assert len(command.description) <= 100, name
        for param in getattr(command, "parameters", []):
            assert 1 <= len(param.description) <= 100, (name, param.name)


def test_remind_delivery_is_an_optional_choice(registered):
    delivery = registered["remind"].parameters[3]
    assert delivery.required is False
    assert delivery.type is discord.AppCommandOptionType.string
    assert [choice.value for choice in delivery.choices] == ["dm", "public"]
    # Discord caps a choice name at 100 characters.
    assert all(len(choice.name) <= 100 for choice in delivery.choices)


def test_delivery_labels_cover_every_mode():
    from commands import _DELIVERY_LABELS
    from reminder import DELIVERY_MODES

    assert set(_DELIVERY_LABELS) == set(DELIVERY_MODES)


def test_remind_cancel_signature(registered):
    params = registered["remind_cancel"].parameters
    assert [p.name for p in params] == ["reminder_id"]
    assert params[0].type is discord.AppCommandOptionType.integer
    assert params[0].autocomplete is True


def test_remind_list_takes_no_arguments(registered):
    assert registered["remind_list"].parameters == []


# ---- autocomplete ----------------------------------------------------------


def _interaction(user_id):
    return types.SimpleNamespace(user=types.SimpleNamespace(id=user_id))


@pytest.fixture
def wired_bot(tmp_path, monkeypatch):
    """Point the real bot object at a scratch database."""
    import sqlite3

    db = tmp_path / "autocomplete.db"
    monkeypatch.setattr(bot, "db_path", str(db), raising=False)
    conn = sqlite3.connect(str(db))
    bot.ensure_reminder_schema(conn)
    conn.commit()
    conn.close()
    return bot


def test_autocomplete_lists_only_your_pending_reminders(wired_bot):
    import time

    from commands import _pending_reminder_autocomplete

    mine = wired_bot.add_reminder_sync(
        creator_id=ALICE, target_id=BOB, guild_id=1, channel_id=9,
        message="買牛奶", due_ts=int(time.time()) + 600,
    )
    wired_bot.add_reminder_sync(
        creator_id=BOB, target_id=BOB, guild_id=1, channel_id=9,
        message="別人的", due_ts=int(time.time()) + 600,
    )

    choices = asyncio.run(_pending_reminder_autocomplete(_interaction(ALICE), ""))
    assert [c.value for c in choices] == [mine]
    assert isinstance(choices[0].value, int)
    assert "買牛奶" in choices[0].name


def test_autocomplete_filters_on_typed_text(wired_bot):
    import time

    from commands import _pending_reminder_autocomplete

    wired_bot.add_reminder_sync(
        creator_id=ALICE, target_id=ALICE, guild_id=1, channel_id=9,
        message="買牛奶", due_ts=int(time.time()) + 600,
    )
    inter = _interaction(ALICE)
    assert asyncio.run(_pending_reminder_autocomplete(inter, "牛奶"))
    assert asyncio.run(_pending_reminder_autocomplete(inter, "不存在的字")) == []


def test_autocomplete_respects_discord_limits(wired_bot):
    import time

    from commands import _pending_reminder_autocomplete

    now = int(time.time())
    for i in range(30):
        wired_bot.add_reminder_sync(
            creator_id=ALICE, target_id=ALICE, guild_id=1, channel_id=9,
            message=f"提醒內容 {i} " + "長" * 80, due_ts=now + 600 + i,
        )
    choices = asyncio.run(_pending_reminder_autocomplete(_interaction(ALICE), ""))
    assert len(choices) == 25  # Discord's maximum
    assert all(len(choice.name) <= 100 for choice in choices)


def test_autocomplete_survives_a_database_error(wired_bot, monkeypatch):
    from commands import _pending_reminder_autocomplete

    def boom(*args, **kwargs):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(bot, "list_reminders_sync", boom)
    # An autocomplete that raises just shows the user nothing; it must not
    # bubble up and break the interaction.
    assert asyncio.run(_pending_reminder_autocomplete(_interaction(ALICE), "")) == []


# ---- /remind end to end ----------------------------------------------------


class FakeResponse:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_message(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})

    async def defer(self, **kwargs):
        pass


class FakeFollowup:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)


BOT_CAN_DO_IT_ALL = discord.Permissions(
    view_channel=True, send_messages=True, embed_links=True, mention_everyone=True
)


def guild_interaction(user_id, *, may_mention_everyone=False, bot_perms=BOT_CAN_DO_IT_ALL):
    """A slash-command interaction from ``user_id`` in channel CHANNEL."""
    return types.SimpleNamespace(
        user=FakeUser(user_id),
        guild=FakeGuild(GUILD, members=[FakeMember(ALICE), FakeMember(BOB)]),
        channel=None,
        channel_id=CHANNEL,
        permissions=discord.Permissions(mention_everyone=may_mention_everyone),
        app_permissions=bot_perms,
        created_at=datetime.now(timezone.utc),
        response=FakeResponse(),
        followup=FakeFollowup(),
    )


def run_remind(registered, inter, target, *, delivery=None):
    asyncio.run(registered["remind"].callback(inter, target, "30m", "開會", delivery))
    return inter.response.sent[-1]


def fields_of(reply):
    return {field.name: field.value for field in reply["embed"].fields}


def rejected(registered, wired_bot, inter, target, **kwargs):
    """Run /remind, assert it refused privately and stored nothing."""
    reply = run_remind(registered, inter, target, **kwargs)
    assert reply["ephemeral"] is True
    assert reply["content"].startswith("❌")
    assert wired_bot.list_reminders_sync(inter.user.id) == []
    return reply["content"]


def test_remind_a_role(registered, wired_bot):
    reply = run_remind(registered, guild_interaction(ALICE), make_role(TEAM, GUILD))

    [row] = wired_bot.list_reminders_sync(ALICE)
    assert (row["target_type"], row["target_id"], row["delivery"]) == ("role", TEAM, "public")
    assert (row["guild_id"], row["channel_id"]) == (GUILD, CHANNEL)

    assert reply["ephemeral"] is False  # pinging a role is never set silently
    fields = fields_of(reply)
    assert fields["對象"] == f"<@&{TEAM}>"
    assert fields["方式"] == "📢 公開 tag"
    assert f"<#{CHANNEL}>" in fields["會通知"]


def test_remind_everyone_is_scoped_to_the_channel(registered, wired_bot):
    inter = guild_interaction(BOB, may_mention_everyone=True)
    reply = run_remind(registered, inter, make_role(GUILD, GUILD))

    [row] = wired_bot.list_reminders_sync(BOB)
    assert (row["target_type"], row["target_id"]) == ("role", GUILD)
    fields = fields_of(reply)
    assert fields["對象"] == "@everyone"
    assert f"<#{CHANNEL}>" in fields["會通知"]
    assert "不是整個伺服器" in fields["會通知"]


def test_explicit_public_delivery_is_fine_for_a_role(registered, wired_bot):
    public = app_commands.Choice(name="在這個頻道公開 tag", value="public")
    run_remind(registered, guild_interaction(ALICE), make_role(TEAM, GUILD), delivery=public)
    assert len(wired_bot.list_reminders_sync(ALICE)) == 1


def test_everyone_needs_the_permission(registered, wired_bot):
    error = rejected(registered, wired_bot, guild_interaction(ALICE), make_role(GUILD, GUILD))
    assert "@everyone" in error


def test_a_locked_role_needs_the_permission(registered, wired_bot):
    staff = make_role(STAFF, GUILD, "Staff", mentionable=False)
    error = rejected(registered, wired_bot, guild_interaction(ALICE), staff)
    assert "Staff" in error


def test_a_locked_role_the_bot_cannot_ping_is_refused(registered, wired_bot):
    staff = make_role(STAFF, GUILD, "Staff", mentionable=False)
    perms = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
    inter = guild_interaction(BOB, may_mention_everyone=True, bot_perms=perms)
    assert "Bot" in rejected(registered, wired_bot, inter, staff)


def test_a_role_cannot_be_reminded_by_dm(registered, wired_bot):
    dm = app_commands.Choice(name="私訊（預設）", value="dm")
    error = rejected(
        registered, wired_bot, guild_interaction(ALICE), make_role(TEAM, GUILD), delivery=dm
    )
    assert "私訊" in error


def test_a_channel_the_bot_cannot_post_in_is_refused(registered, wired_bot):
    perms = discord.Permissions(view_channel=True, embed_links=True, mention_everyone=True)
    inter = guild_interaction(ALICE, bot_perms=perms)
    assert "Bot" in rejected(registered, wired_bot, inter, make_role(TEAM, GUILD))


def test_a_role_cannot_be_reminded_outside_a_server(registered, wired_bot):
    inter = guild_interaction(ALICE)
    inter.guild = None
    rejected(registered, wired_bot, inter, make_role(TEAM, GUILD))


def test_reminding_a_member_is_unchanged(registered, wired_bot):
    reply = run_remind(registered, guild_interaction(ALICE), FakeUser(BOB))

    [row] = wired_bot.list_reminders_sync(ALICE)
    assert (row["target_type"], row["target_id"], row["delivery"]) == ("user", BOB, "dm")
    fields = fields_of(reply)
    assert fields["對象"] == f"<@{BOB}>"
    assert "會通知" not in fields
    assert reply["ephemeral"] is False


def test_reminding_yourself_stays_private(registered, wired_bot):
    reply = run_remind(registered, guild_interaction(ALICE), FakeUser(ALICE))
    assert reply["ephemeral"] is True
    assert wired_bot.list_reminders_sync(ALICE)[0]["target_type"] == "user"


# ---- role reminders in /remind_list and autocomplete -----------------------


def add_role_reminder(wired_bot, role_id):
    return wired_bot.add_reminder_sync(
        creator_id=ALICE, target_id=role_id, guild_id=GUILD, channel_id=CHANNEL,
        message="開會", due_ts=int(time.time()) + 600,
        delivery="public", target_type="role",
    )


@pytest.fixture
def known_roles(wired_bot, monkeypatch):
    guild = FakeGuild(GUILD, roles=[make_role(GUILD, GUILD), make_role(TEAM, GUILD, "dev_team")])
    monkeypatch.setattr(wired_bot, "get_guild", lambda gid: guild if gid == GUILD else None)


def test_remind_list_names_roles_without_pinging_them(registered, wired_bot, known_roles):
    add_role_reminder(wired_bot, TEAM)
    add_role_reminder(wired_bot, GUILD)

    inter = guild_interaction(ALICE)
    asyncio.run(registered["remind_list"].callback(inter))
    text = "\n".join(inter.followup.sent)

    assert "@dev\\_team" in text  # plain, markdown-escaped name
    assert "@\u200beveryone" in text  # shown, but cannot ping anyone
    assert "@everyone" not in text
    assert "<@&" not in text  # a role mention breaks outside its server


def test_autocomplete_labels_role_reminders(wired_bot, known_roles):
    from commands import _pending_reminder_autocomplete

    add_role_reminder(wired_bot, TEAM)
    [choice] = asyncio.run(_pending_reminder_autocomplete(_interaction(ALICE), ""))
    assert "→ @dev_team" in choice.name


# ---- mention safety --------------------------------------------------------
#
# The bot may be given "Mention @everyone" so role reminders can ping. These
# run sends through discord.py's own payload builder with the bot's default
# allowed_mentions, exactly as channel.send and interaction replies do.


def payload_mentions(content, allowed_mentions=None):
    from discord.http import handle_message_parameters

    params = handle_message_parameters(
        content=content,
        allowed_mentions=allowed_mentions,
        previous_allowed_mentions=bot.allowed_mentions,
    )
    return params.payload["allowed_mentions"]


def test_outside_text_can_never_mass_ping():
    # e.g. a long /summarize posts the video title as plain message content.
    sent = payload_mentions(f"📝 **@everyone @here 重大公告 <@&{TEAM}>**")
    assert "everyone" not in sent["parse"]
    assert "roles" not in sent["parse"] and "roles" not in sent


def test_people_are_still_pinged_by_default():
    assert "users" in payload_mentions(f"<@{ALICE}> 你好")["parse"]


@pytest.mark.parametrize(
    "role_id, expected",
    [(TEAM, {"parse": [], "roles": [TEAM]}), (GUILD, {"parse": ["everyone"]})],
)
def test_role_reminders_still_ping_through_the_default(role_id, expected):
    from reminder import role_allowed_mentions, role_mention_text

    role = make_role(role_id, GUILD)
    allowed = role_allowed_mentions(role, may_ping=True)
    assert payload_mentions(role_mention_text(role), allowed) == expected


def test_user_reminders_still_ping_only_the_user():
    sent = payload_mentions(f"<@{BOB}>", discord.AllowedMentions(users=True))
    assert sent["parse"] == ["users"]
