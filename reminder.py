"""Scheduled reminders (``/remind``, ``/remind_list``, ``/remind_cancel``).

A reminder is one row in the ``reminders`` table: who to ping, when, what to
say, and where it was set up. ``reminder_monitor`` polls for due rows every
``REMINDER_POLL_INTERVAL`` seconds, so reminders survive a restart -- anything
that fell due while the bot was down goes out on the next poll, flagged as
late.

Delivery is a DM to the target by default, falling back to the channel the
reminder was created in (mentioning them) when their DMs are closed. Passing
``delivery=public`` flips that around: the reminder is posted in the origin
channel as a mention, and only falls back to a DM if that fails. Either way
there are two chances to land, so one closed DM or one deleted channel does
not silently swallow a reminder.

A reminder can also be aimed at a role, @everyone included
(``target_type='role'``). A role has no DMs, so those are always posted in the
origin channel -- and Discord only notifies members who can see the channel a
mention is posted in, so @everyone in a private channel reaches that
channel's members, not the whole server. Pinging a role the server has not
made mentionable, or @everyone, takes the "Mention @everyone, @here and All
Roles" permission: the creator is held to that when the reminder is set and
again when it fires, so the bot never pings on anyone's behalf what they
could not ping themselves. If the post cannot be made at all (channel or role
deleted, no permission to send), the creator is told by DM instead.

Times are parsed in ``REMINDER_TIMEZONE`` (default Asia/Taipei) and stored as
UTC epoch seconds, so a container running on UTC still reads "15:00" the way
the person who typed it meant it. Everything shown back to users goes through
Discord's ``<t:...>`` markup, which each viewer sees in their own timezone.
"""

import asyncio
import sqlite3
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord

from config import (
    REMINDER_MAX_DAYS_AHEAD,
    REMINDER_MAX_PENDING_PER_USER,
    REMINDER_POLL_INTERVAL,
    REMINDER_TIMEZONE,
    logger,
)

REMINDER_SCHEMA = """
    CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        creator_id INTEGER NOT NULL,
        target_id INTEGER NOT NULL,
        guild_id INTEGER NOT NULL DEFAULT 0,
        channel_id INTEGER NOT NULL DEFAULT 0,
        message TEXT NOT NULL DEFAULT '',
        due_ts INTEGER NOT NULL,
        created_ts INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        delivery TEXT NOT NULL DEFAULT 'dm',
        target_type TEXT NOT NULL DEFAULT 'user'
    )
"""

# How a reminder reaches its target.
DELIVERY_DM = "dm"          # DM first, fall back to the origin channel
DELIVERY_PUBLIC = "public"  # mention in the origin channel, fall back to DM
DELIVERY_MODES = (DELIVERY_DM, DELIVERY_PUBLIC)

# Who a reminder is for; target_id holds a user id or a role id to match.
# A role id equal to its guild's id is @everyone.
TARGET_USER = "user"
TARGET_ROLE = "role"
TARGET_TYPES = (TARGET_USER, TARGET_ROLE)

# Columns added after the table first shipped. Each default is what every row
# written before it already was -- a DM to a user -- so no backfill is needed.
_ADDED_COLUMNS = (
    ("delivery", "TEXT NOT NULL DEFAULT 'dm'"),
    ("target_type", "TEXT NOT NULL DEFAULT 'user'"),
)

# Delivered this far past due means the bot was down; under it is poll jitter.
LATE_DELIVERY_SECONDS = 300
# Rows claimed per poll, so one backlog burst can't block the loop for minutes.
CLAIM_BATCH_SIZE = 50
MAX_MESSAGE_LENGTH = 500
# A date with no time of day means "that morning" rather than midnight.
DEFAULT_HOUR = 9


def _resolve_timezone(name: str):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        logger.warning(
            "REMINDER_TIMEZONE %r is not a known IANA timezone; using UTC", name
        )
        return timezone.utc


TZ = _resolve_timezone(REMINDER_TIMEZONE)

TIME_FORMAT_HELP = (
    "可以用：\n"
    "• 相對時間：`30m`、`2h`、`1h30m`、`30分鐘後`、`3天`、`半小時`\n"
    "• 今天／明天／後天：`明天 9:00`、`後天 下午3點`\n"
    "• 指定日期：`12/25 20:00`、`2026-12-25 20:00`、`12月25日 晚上8點`\n"
    "• 只給時間（過了就算明天）：`21:30`、`晚上9點半`"
)


class ReminderTimeError(ValueError):
    """Unparseable / unusable time. The message is user-facing."""


# ---- time parsing ----------------------------------------------------------

_UNIT_SECONDS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1, "秒": 1, "秒鐘": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "分": 60, "分鐘": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "小時": 3600, "個小時": 3600, "時": 3600, "鐘頭": 3600, "個鐘頭": 3600,
    "d": 86400, "day": 86400, "days": 86400, "天": 86400, "日": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
    "週": 604800, "周": 604800, "星期": 604800, "禮拜": 604800,
}

# Longest CJK units first so 秒鐘 wins over 秒, 分鐘 over 分, 小時 over 時.
_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*"
    r"(秒鐘|秒|分鐘|分|個小時|個鐘頭|小時|鐘頭|時|天|日|週|周|星期|禮拜|[A-Za-z]+)"
)
# Noise allowed between duration tokens ("1小時 又 30分").
_DURATION_FILLER = " \t　,，、和又與+"

_TRAILING_SUFFIX_RE = re.compile(
    r"(之後|以後|後|后|later|from\s+now)$", re.IGNORECASE
)

# Half-hour shorthands; digits are required everywhere else.
_HALF_FORMS = (
    ("半個小時", "30分"),
    ("半小時", "30分"),
    ("半個鐘頭", "30分"),
)

# Prefix -> hours to add. 凌晨/半夜 are 0 but turn 12 into 0 (see below).
_MERIDIEM_WORDS = (
    ("凌晨", 0), ("半夜", 0), ("深夜", 0),
    ("早上", 0), ("上午", 0), ("早", 0),
    ("中午", 12), ("正午", 12),
    ("下午", 12), ("午後", 12), ("傍晚", 12), ("晚上", 12), ("夜晚", 12),
    ("晚", 12),
)
_MIDNIGHT_WORDS = ("凌晨", "半夜", "深夜")

_DAY_WORDS = (
    ("大後天", 3), ("大后天", 3),
    ("後天", 2), ("后天", 2),
    ("明天", 1), ("明日", 1), ("tomorrow", 1),
    ("今天", 0), ("今日", 0), ("today", 0),
)

# 2026-12-25 / 2026/12/25 / 2026年12月25日 / 12-25 / 12/25 / 12月25日
_DATE_RE = re.compile(
    r"^(?:(\d{4})\s*[-/年]\s*)?(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?"
)


def _parse_duration(text: str) -> float | None:
    """Return total seconds if ``text`` is purely a duration, else ``None``."""
    cleaned = text.strip().lstrip("+").strip()
    cleaned = _TRAILING_SUFFIX_RE.sub("", cleaned).strip()
    if not cleaned:
        return None
    for spelled, digits in _HALF_FORMS:
        cleaned = cleaned.replace(spelled, digits)

    total = 0.0
    pos = 0
    matched = False
    for match in _DURATION_TOKEN_RE.finditer(cleaned):
        # Anything but filler between tokens means this isn't a duration.
        if cleaned[pos:match.start()].strip(_DURATION_FILLER):
            return None
        unit = match.group(2).lower()
        if unit not in _UNIT_SECONDS:
            return None
        total += float(match.group(1)) * _UNIT_SECONDS[unit]
        pos = match.end()
        matched = True

    if not matched or cleaned[pos:].strip(_DURATION_FILLER):
        return None
    return total


def _parse_time_of_day(text: str) -> tuple[int, int, int] | None:
    """Parse a clock time into ``(hour, minute, second)``, or ``None``."""
    raw = (text or "").strip().lower()
    if not raw:
        return None

    offset = 0
    midnight_word = False
    for word, add in _MERIDIEM_WORDS:
        if raw.startswith(word):
            midnight_word = word in _MIDNIGHT_WORDS
            offset = add
            raw = raw[len(word):].strip()
            break

    pm = am = False
    meridiem = re.search(r"\s*(a\.m\.|p\.m\.|am|pm)$", raw)
    if meridiem:
        pm = meridiem.group(1).startswith("p")
        am = not pm
        raw = raw[: meridiem.start()].strip()

    if not raw:
        return None

    raw = raw.replace("：", ":")
    raw = re.sub(r"[點点時时]半$", ":30", raw)   # 3點半 -> 3:30
    raw = re.sub(r"[點点時时]", ":", raw)
    raw = re.sub(r"秒$", "", raw)
    raw = raw.replace("分", ":").replace("秒", ":")
    raw = raw.rstrip(":").strip()

    if not re.fullmatch(r"\d{1,2}(?::\d{1,2}){0,2}", raw):
        return None

    parts = [int(part) for part in raw.split(":")]
    hour = parts[0]
    minute = parts[1] if len(parts) > 1 else 0
    second = parts[2] if len(parts) > 2 else 0

    if pm and hour < 12:
        hour += 12
    elif am and hour == 12:
        hour = 0
    elif offset == 12 and hour < 12:
        hour += 12
    elif midnight_word and hour == 12:
        hour = 0

    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    return hour, minute, second


def parse_reminder_time(
    raw: str,
    *,
    now: datetime | None = None,
    tz=None,
    max_days_ahead: int = REMINDER_MAX_DAYS_AHEAD,
) -> datetime:
    """Turn a user-typed time into an aware datetime, or raise.

    ``now`` is injectable so the parser is testable without freezing the clock.
    """
    tz = tz or TZ
    now = now or datetime.now(tz)
    text = (raw or "").replace("　", " ").strip()
    if not text:
        raise ReminderTimeError("請提供時間。\n" + TIME_FORMAT_HELP)

    target = None

    seconds = _parse_duration(text)
    if seconds is not None:
        if seconds <= 0:
            raise ReminderTimeError("提醒時間必須是未來的時間。")
        target = now + timedelta(seconds=seconds)

    if target is None:
        for word, days in _DAY_WORDS:
            if text.startswith(word):
                rest = text[len(word):].strip()
                clock = _parse_time_of_day(rest) if rest else (DEFAULT_HOUR, 0, 0)
                if clock is None:
                    raise ReminderTimeError(
                        f"「{rest}」看不出是幾點。\n" + TIME_FORMAT_HELP
                    )
                base = now + timedelta(days=days)
                target = base.replace(
                    hour=clock[0], minute=clock[1], second=clock[2], microsecond=0
                )
                break

    if target is None:
        match = _DATE_RE.match(text)
        if match:
            rest = text[match.end():].strip()
            clock = _parse_time_of_day(rest) if rest else (DEFAULT_HOUR, 0, 0)
            if clock is None:
                raise ReminderTimeError(
                    f"「{rest}」看不出是幾點。\n" + TIME_FORMAT_HELP
                )
            year = int(match.group(1)) if match.group(1) else now.year
            month, day = int(match.group(2)), int(match.group(3))
            try:
                target = datetime(year, month, day, *clock, tzinfo=tz)
            except ValueError:
                raise ReminderTimeError(
                    f"沒有 {year} 年 {month} 月 {day} 日這個日期。"
                ) from None
            # Year omitted and the date already passed -> assume next year.
            if match.group(1) is None and target <= now:
                try:
                    target = target.replace(year=year + 1)
                except ValueError:  # 2/29 in a non-leap year
                    raise ReminderTimeError(
                        f"明年沒有 {month} 月 {day} 日，請直接指定年份。"
                    ) from None

    if target is None:
        clock = _parse_time_of_day(text)
        if clock is not None:
            target = now.replace(
                hour=clock[0], minute=clock[1], second=clock[2], microsecond=0
            )
            if target <= now:  # that time already went by today
                target += timedelta(days=1)

    if target is None:
        raise ReminderTimeError(
            f"看不懂「{text}」這個時間。\n{TIME_FORMAT_HELP}"
        )

    target = target.replace(microsecond=0)
    if target <= now:
        raise ReminderTimeError(
            f"<t:{int(target.timestamp())}:F> 已經過去了，請給一個未來的時間。"
        )
    if target > now + timedelta(days=max_days_ahead):
        raise ReminderTimeError(f"最多只能設定 {max_days_ahead} 天內的提醒。")
    return target


# ---- role targets ----------------------------------------------------------

# The permission's name as Discord's zh-TW client shows it.
MENTION_EVERYONE_PERMISSION = "提及 @everyone、@here 和所有身分組"


def role_ping_needs_permission(role) -> bool:
    """Whether pinging ``role`` takes the Mention Everyone permission.

    Discord's own rule: a role marked mentionable can be pinged by anyone;
    any other role, and @everyone whatever its flag says, needs "Mention
    @everyone, @here and All Roles" in the channel.
    """
    return role.is_default() or not role.mentionable


def role_mention_text(role) -> str:
    """The text that pings ``role``.

    @everyone has to be written out literally: ``Role.mention`` gives
    ``<@&guild_id>`` for it, which Discord does not treat as @everyone.
    """
    return "@everyone" if role.is_default() else f"<@&{role.id}>"


def role_allowed_mentions(role, may_ping: bool) -> discord.AllowedMentions:
    """Let a post ping exactly ``role`` -- or nothing, when it may not."""
    if role.is_default():
        return discord.AllowedMentions(
            everyone=may_ping, users=False, roles=False, replied_user=False
        )
    return discord.AllowedMentions(
        everyone=False,
        users=False,
        roles=[role] if may_ping else False,
        replied_user=False,
    )


def role_target_error(
    role, *, author_can_mention_everyone: bool, bot_can_mention_everyone: bool
) -> str | None:
    """Why a reminder may not ping ``role`` in this channel, or ``None``.

    The rule is applied to both sides. Checking whoever sets the reminder
    keeps the bot -- which may well hold the permission -- from being a way
    around it; checking the bot catches a reminder that would post on time
    yet quietly notify nobody. The message is user-facing.
    """
    if not role_ping_needs_permission(role):
        return None
    if role.is_default():
        if not author_can_mention_everyone:
            return (
                f"要提醒 @everyone，你在這個頻道需要「{MENTION_EVERYONE_PERMISSION}」權限。"
            )
        if not bot_can_mention_everyone:
            return (
                "Bot 在這個頻道沒辦法 tag @everyone，到時候不會真的通知到人。"
                f"請管理員在這個頻道給 Bot「{MENTION_EVERYONE_PERMISSION}」權限。"
            )
        return None
    if not author_can_mention_everyone:
        return (
            f"身分組「{role.name}」沒有開放大家 tag，你在這個頻道需要"
            f"「{MENTION_EVERYONE_PERMISSION}」權限才能提醒它。"
        )
    if not bot_can_mention_everyone:
        return (
            f"身分組「{role.name}」沒有開放大家 tag，而 Bot 在這個頻道沒有"
            f"「{MENTION_EVERYONE_PERMISSION}」權限，到時候不會真的通知到人。"
            "請管理員給 Bot 這個權限，或在身分組設定開啟「允許任何人@提及此身分組」。"
        )
    return None


def _is_role(row: dict) -> bool:
    return row.get("target_type") == TARGET_ROLE


# ---- mixin -----------------------------------------------------------------


class ReminderMixin:
    """Reminder storage + the delivery loop. Mixed into ``MyBot``."""

    def ensure_reminder_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(REMINDER_SCHEMA)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reminders_due "
            "ON reminders(status, due_ts)"
        )
        # Tables created by an older version lack the columns added since.
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(reminders)").fetchall()
        }
        for name, definition in _ADDED_COLUMNS:
            if name not in columns:
                logger.info("Adding reminders.%s column (%s)", name, definition)
                conn.execute(f"ALTER TABLE reminders ADD COLUMN {name} {definition}")

    # ---- storage (sync; call through asyncio.to_thread) --------------------

    def add_reminder_sync(
        self,
        *,
        creator_id: int,
        target_id: int,
        guild_id: int,
        channel_id: int,
        message: str,
        due_ts: int,
        delivery: str = DELIVERY_DM,
        target_type: str = TARGET_USER,
    ) -> int:
        if delivery not in DELIVERY_MODES:
            raise ValueError(f"unknown delivery mode: {delivery!r}")
        if target_type not in TARGET_TYPES:
            raise ValueError(f"unknown target type: {target_type!r}")
        if target_type == TARGET_ROLE and (
            delivery != DELIVERY_PUBLIC or not guild_id or not channel_id
        ):
            # A role has no inbox: its reminder can only be a channel post.
            raise ValueError("a role reminder must be a public post in a guild channel")
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.execute(
                """
                INSERT INTO reminders
                    (creator_id, target_id, guild_id, channel_id, message,
                     due_ts, created_ts, status, delivery, target_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    creator_id,
                    target_id,
                    guild_id,
                    channel_id,
                    message,
                    due_ts,
                    int(time.time()),
                    delivery,
                    target_type,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid)
        finally:
            conn.close()

    def count_pending_reminders_sync(self, creator_id: int) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM reminders "
                "WHERE creator_id = ? AND status IN ('pending', 'sending')",
                (creator_id,),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def list_reminders_sync(self, user_id: int) -> list[dict]:
        """Outstanding reminders this user set, or that are aimed at them.

        A role reminder is aimed at no one person: it lists for whoever set
        it, not for every member of the role.
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM reminders "
                    "WHERE (creator_id = ? OR (target_type = ? AND target_id = ?)) "
                    "AND status IN ('pending', 'sending') "
                    "ORDER BY due_ts",
                    (user_id, TARGET_USER, user_id),
                )
            ]
        finally:
            conn.close()

    def cancel_reminder_sync(self, reminder_id: int, user_id: int) -> str:
        """Cancel one reminder; returns why it could or couldn't be done.

        Either side may cancel: the person who set it, and the person it is
        aimed at -- nobody should be stuck receiving a ping someone else
        scheduled at them. A role reminder has no one person to hand that
        to, so only whoever set it can cancel it.
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT creator_id, target_id, target_type, status "
                "FROM reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            if row is None:
                return "not_found"
            may_cancel = {int(row["creator_id"])}
            if row["target_type"] == TARGET_USER:
                may_cancel.add(int(row["target_id"]))
            if user_id not in may_cancel:
                # Don't confirm the id exists to someone unrelated to it.
                return "not_found"
            if row["status"] != "pending":
                return "already_done"
            conn.execute(
                "UPDATE reminders SET status = 'cancelled' "
                "WHERE id = ? AND status = 'pending'",
                (reminder_id,),
            )
            conn.commit()
            return "cancelled"
        finally:
            conn.close()

    def _claim_due_reminders_sync(self, now_ts: int) -> list[dict]:
        """Take due rows off the queue, marking them 'sending' before delivery.

        Claiming first means a crash mid-delivery can't double-send; the
        leftover 'sending' rows are recovered at startup instead.
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM reminders WHERE status = 'pending' "
                    "AND due_ts <= ? ORDER BY due_ts LIMIT ?",
                    (now_ts, CLAIM_BATCH_SIZE),
                )
            ]
            if rows:
                conn.executemany(
                    "UPDATE reminders SET status = 'sending' "
                    "WHERE id = ? AND status = 'pending'",
                    [(row["id"],) for row in rows],
                )
                conn.commit()
            return rows
        finally:
            conn.close()

    def _finish_reminder_sync(self, reminder_id: int, status: str) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE reminders SET status = ? WHERE id = ?",
                (status, reminder_id),
            )
            conn.commit()
        finally:
            conn.close()

    def _recover_sending_reminders_sync(self) -> int:
        """Re-queue rows left mid-flight by a crash/restart."""
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.execute(
                "UPDATE reminders SET status = 'pending' WHERE status = 'sending'"
            )
            conn.commit()
            return cursor.rowcount or 0
        finally:
            conn.close()

    # ---- delivery ----------------------------------------------------------

    def _build_reminder_embed(self, row: dict, creator_label: str) -> discord.Embed:
        due_ts = int(row["due_ts"])
        embed = discord.Embed(
            title="⏰ 提醒",
            description=row["message"] or "（沒有留下提醒內容）",
            color=0xF1C40F,
            timestamp=datetime.fromtimestamp(due_ts, tz=timezone.utc),
        )
        embed.add_field(name="預定時間", value=f"<t:{due_ts}:F>", inline=True)
        if row.get("channel_id"):
            embed.add_field(
                name="設定於", value=f"<#{int(row['channel_id'])}>", inline=True
            )
        late = int(time.time()) - due_ts
        if late > LATE_DELIVERY_SECONDS:
            embed.add_field(
                name="⚠️ 延遲送達",
                value=f"Bot 當時離線，這則提醒晚了 {late // 60} 分鐘。",
                inline=False,
            )
        embed.set_footer(text=creator_label)
        return embed

    def _creator_label(self, row: dict) -> str:
        creator_id = int(row["creator_id"])
        if not _is_role(row) and creator_id == int(row["target_id"]):
            return "你自己設定的提醒"
        creator = self.get_user(creator_id)
        creator_name = creator.name if creator else f"使用者 {creator_id}"
        return f"由 {creator_name} 設定"

    def reminder_role_label(self, row: dict) -> str:
        """Plain-text name of a role reminder's target, such as ``@Team``.

        Plain text rather than ``<@&id>``: a role mention only renders inside
        its own server, and these labels also end up in DMs and autocomplete.
        """
        role_id = int(row["target_id"])
        guild_id = int(row.get("guild_id") or 0)
        if role_id == guild_id:
            return "@everyone"
        guild = self.get_guild(guild_id) if guild_id else None
        role = guild.get_role(role_id) if guild else None
        return f"@{role.name}" if role else f"身分組 {role_id}"

    async def _deliver_reminder(self, row: dict) -> str:
        """Deliver one reminder. Never raises; returns the final status."""
        embed = self._build_reminder_embed(row, self._creator_label(row))
        if _is_role(row):
            return await self._deliver_role_reminder(row, embed)

        target_id = int(row["target_id"])
        try:
            target = self.get_user(target_id) or await self.fetch_user(target_id)
        except Exception:
            logger.exception("Reminder %s: cannot resolve target %s", row["id"], target_id)
            return "failed"

        mode = row.get("delivery") or DELIVERY_DM
        if mode == DELIVERY_PUBLIC:
            order = (self._send_reminder_public, self._send_reminder_dm)
        else:
            order = (self._send_reminder_dm, self._send_reminder_public)

        for attempt, send in enumerate(order):
            if await send(row, target, embed):
                return "sent"
            if attempt == 0:
                logger.info(
                    "Reminder %s: %s delivery failed, trying the other route",
                    row["id"],
                    mode,
                )
        return "failed"

    async def _send_reminder_dm(self, row: dict, target, embed) -> bool:
        try:
            await target.send(embed=embed)
            return True
        except discord.Forbidden:
            logger.info(
                "Reminder %s: DM to %s(%d) refused", row["id"], target, target.id
            )
        except Exception:
            logger.exception("Reminder %s: DM to %s failed", row["id"], target.id)
        return False

    async def _send_reminder_public(self, row: dict, target, embed) -> bool:
        channel_id = int(row.get("channel_id") or 0)
        if not channel_id:
            return False
        try:
            channel = (
                self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            )
            await channel.send(
                content=f"<@{int(row['target_id'])}>",
                embed=embed,
                allowed_mentions=discord.AllowedMentions(users=True),
            )
            return True
        except Exception:
            logger.exception(
                "Reminder %s: channel send to %d failed", row["id"], channel_id
            )
        return False

    async def _deliver_role_reminder(self, row: dict, embed) -> str:
        if await self._send_reminder_to_role(row, embed):
            return "sent"
        # A role has no DMs to fall back on. Tell whoever set it instead, so a
        # deleted channel or role doesn't swallow the reminder silently -- yet
        # it still counts as failed: the people it was for never saw it.
        await self._tell_creator_role_post_failed(row, embed)
        return "failed"

    async def _send_reminder_to_role(self, row: dict, embed) -> bool:
        channel_id = int(row.get("channel_id") or 0)
        role_id = int(row["target_id"])
        if not channel_id:
            return False
        try:
            channel = (
                self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            )
            role = channel.guild.get_role(role_id)
            if role is None:
                logger.warning(
                    "Reminder %s: role %d no longer exists", row["id"], role_id
                )
                return False
            may_ping = await self._creator_may_ping_role(
                channel, role, int(row["creator_id"])
            )
            if not may_ping:
                logger.warning(
                    "Reminder %s: creator %s can no longer mention role %d here; "
                    "posting without the ping",
                    row["id"], row["creator_id"], role_id,
                )
            await channel.send(
                content=role_mention_text(role),
                embed=embed,
                allowed_mentions=role_allowed_mentions(role, may_ping),
            )
            return True
        except Exception:
            logger.exception(
                "Reminder %s: posting for role %d in channel %d failed",
                row["id"], role_id, channel_id,
            )
        return False

    async def _creator_may_ping_role(self, channel, role, creator_id: int) -> bool:
        """Whether the creator could still ping ``role`` in ``channel`` now.

        Asked again at send time because roles get locked down, and people
        lose permissions or leave, between setting a reminder and its firing.
        """
        if not role_ping_needs_permission(role):
            return True
        guild = channel.guild
        member = guild.get_member(creator_id)
        if member is None:
            try:
                member = await guild.fetch_member(creator_id)
            except Exception:  # left the server, or the lookup failed: no ping
                return False
        return bool(channel.permissions_for(member).mention_everyone)

    async def _tell_creator_role_post_failed(self, row: dict, embed) -> None:
        creator_id = int(row["creator_id"])
        try:
            creator = self.get_user(creator_id) or await self.fetch_user(creator_id)
        except Exception:
            logger.exception(
                "Reminder %s: cannot resolve creator %s", row["id"], creator_id
            )
            return
        embed.add_field(
            name="⚠️ 沒能在頻道送出",
            value=(
                f"這則提醒原本要在頻道裡 tag {self.reminder_role_label(row)}，"
                "但沒能送出（頻道或身分組可能已被刪除，或 Bot 沒有發言權限），"
                "所以改私訊通知你。"
            ),
            inline=False,
        )
        if await self._send_reminder_dm(row, creator, embed):
            logger.info(
                "Reminder %s: told creator %d the role post failed",
                row["id"], creator_id,
            )

    async def reminder_monitor(self) -> None:
        await asyncio.sleep(5)  # let startup settle
        try:
            recovered = await asyncio.to_thread(self._recover_sending_reminders_sync)
            if recovered:
                logger.warning(
                    "Re-queued %d reminder(s) left mid-delivery by a restart",
                    recovered,
                )
        except Exception:
            logger.exception("Reminder recovery failed")

        while True:
            try:
                rows = await asyncio.to_thread(
                    self._claim_due_reminders_sync, int(time.time())
                )
                for row in rows:
                    status = await self._deliver_reminder(row)
                    await asyncio.to_thread(
                        self._finish_reminder_sync, row["id"], status
                    )
                    logger.info(
                        "Reminder %s for %s -> %s", row["id"], row["target_id"], status
                    )
            except Exception:
                logger.exception("Reminder monitor error")
            await asyncio.sleep(REMINDER_POLL_INTERVAL)


__all__ = [
    "DELIVERY_DM",
    "DELIVERY_MODES",
    "DELIVERY_PUBLIC",
    "MAX_MESSAGE_LENGTH",
    "MENTION_EVERYONE_PERMISSION",
    "REMINDER_MAX_PENDING_PER_USER",
    "ReminderMixin",
    "ReminderTimeError",
    "TARGET_ROLE",
    "TARGET_TYPES",
    "TARGET_USER",
    "TIME_FORMAT_HELP",
    "TZ",
    "parse_reminder_time",
    "role_allowed_mentions",
    "role_mention_text",
    "role_ping_needs_permission",
    "role_target_error",
]
