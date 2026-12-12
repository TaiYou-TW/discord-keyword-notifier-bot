"""Slash-command registration and the /remind_cancel autocomplete.

Importing ``commands`` registers every command against ``bot.tree``, which is
also what validates each callback's signature and parameter types -- so these
tests catch a bad annotation that only Discord would otherwise reject.
"""

import asyncio
import types

import discord
import pytest

import commands as commands_module  # noqa: F401  (registers the commands)
from bot import bot

ALICE, BOB = 111, 222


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
    assert [p.name for p in params] == ["user", "time", "message", "delivery"]
    assert params[0].type is discord.AppCommandOptionType.user
    assert params[0].required is True
    assert params[1].required is True
    assert params[2].required is False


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
