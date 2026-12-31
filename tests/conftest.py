"""Shared test setup and fixtures.

``config`` reads the environment at import time and raises when DISCORD_TOKEN
is missing, so the environment has to be ready before anything imports it --
hence the work at module scope here rather than inside a fixture.
"""

import os
import sys
import tempfile
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# config.py calls load_dotenv() on import. python-dotenv is in
# requirements.txt, but a bare dev venv often lacks it; a stub keeps the suite
# runnable either way and stops a developer's real .env leaking into a test.
try:
    import dotenv  # noqa: F401
except ImportError:  # pragma: no cover - depends on the local venv
    stub = types.ModuleType("dotenv")
    stub.load_dotenv = lambda *args, **kwargs: False
    sys.modules["dotenv"] = stub

os.environ["DISCORD_TOKEN"] = "test-token"
os.environ.setdefault("REMINDER_TIMEZONE", "Asia/Taipei")
# Never let a test run reach the real database, and keep the placeholder out
# of the working tree. Tests that touch SQLite get their own tmp_path file.
os.environ["DB_PATH"] = str(
    Path(tempfile.gettempdir()) / "keyword_notifier_tests_unused.db"
)


class FakeUser:
    """Stands in for discord.User: records DMs, can refuse them."""

    def __init__(self, uid: int, refuse_dm: bool = False):
        self.id = uid
        self.name = f"user{uid}"
        self.bot = False
        self.refuse_dm = refuse_dm
        self.dms: list[dict] = []

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"

    async def send(self, **kwargs):
        if self.refuse_dm:
            import discord

            raise discord.Forbidden(
                types.SimpleNamespace(status=403, reason="Forbidden"),
                "Cannot send messages to this user",
            )
        self.dms.append(kwargs)


def make_role(role_id: int, guild_id: int, name: str = "Team", mentionable: bool = True):
    """A real discord.Role, built offline; an id equal to the guild's is @everyone.

    Real rather than faked so a misspelt attribute in the code under test
    fails here instead of in production.
    """
    import discord

    return discord.Role(
        guild=types.SimpleNamespace(id=guild_id),
        state=None,
        data={
            "id": str(role_id),
            "name": "@everyone" if role_id == guild_id else name,
            "mentionable": mentionable,
        },
    )


class FakeMember:
    """A guild member whose Mention Everyone permission is fixed."""

    def __init__(self, uid: int, mention_everyone: bool = False):
        self.id = uid
        self.mention_everyone = mention_everyone


class FakeGuild:
    """Roles and members; ``uncached`` members can only be fetched."""

    def __init__(self, gid: int = 1, roles=(), members=(), uncached=()):
        self.id = gid
        self._roles = {role.id: role for role in roles}
        self._members = {member.id: member for member in members}
        self._uncached = {member.id: member for member in uncached}

    def get_role(self, rid):
        return self._roles.get(rid)

    def get_member(self, uid):
        return self._members.get(uid)

    async def fetch_member(self, uid):
        member = self._members.get(uid) or self._uncached.get(uid)
        if member is None:
            raise LookupError(f"no such member {uid}")
        return member


class FakeChannel:
    def __init__(self, fail: bool = False, guild=None):
        self.fail = fail
        self.guild = guild
        self.sent: list[dict] = []

    def permissions_for(self, member):
        return types.SimpleNamespace(mention_everyone=member.mention_everyone)

    async def send(self, **kwargs):
        if self.fail:
            raise RuntimeError("channel send failed")
        self.sent.append(kwargs)


def make_reminder_bot(db_path, users=None, channel=None, guild=None):
    """A minimal stand-in for MyBot carrying only ReminderMixin."""
    import sqlite3

    from reminder import ReminderMixin

    class Harness(ReminderMixin):
        def __init__(self):
            self.db_path = str(db_path)
            self.users = users if users is not None else {}
            self.channel = channel
            self.guild = guild if guild is not None else getattr(channel, "guild", None)

        def get_user(self, uid):
            return self.users.get(uid)

        def get_guild(self, gid):
            if self.guild is not None and self.guild.id == gid:
                return self.guild
            return None

        async def fetch_user(self, uid):
            user = self.users.get(uid)
            if user is None:
                raise LookupError(f"no such user {uid}")
            return user

        def get_channel(self, cid):
            return self.channel

        async def fetch_channel(self, cid):
            if self.channel is None:
                raise LookupError(f"no such channel {cid}")
            return self.channel

    harness = Harness()
    conn = sqlite3.connect(str(db_path))
    harness.ensure_reminder_schema(conn)
    conn.commit()
    conn.close()
    return harness


@pytest.fixture
def reminder_bot(tmp_path):
    """ReminderMixin wired to a fresh database, with Alice/Bob/Eve present."""
    users = {111: FakeUser(111), 222: FakeUser(222), 333: FakeUser(333)}
    channel = FakeChannel()
    harness = make_reminder_bot(tmp_path / "reminders.db", users, channel)
    harness.channel = channel
    return harness
