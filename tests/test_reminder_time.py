"""/remind time parsing, against a frozen clock."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from reminder import ReminderTimeError, parse_reminder_time

TZ = ZoneInfo("Asia/Taipei")
# A Saturday afternoon: late enough that 9:00 and 13:00 are already past,
# which is what makes the "roll to tomorrow" cases meaningful.
NOW = datetime(2026, 12, 12, 14, 0, 0, tzinfo=TZ)


def parse(text):
    return parse_reminder_time(text, now=NOW, tz=TZ)


def dt(year, month, day, hour, minute, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=TZ)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("30m", dt(2026, 12, 12, 14, 30)),
        ("1h30m", dt(2026, 12, 12, 15, 30)),
        ("2h", dt(2026, 12, 12, 16, 0)),
        ("45s", dt(2026, 12, 12, 14, 0, 45)),
        ("3d", dt(2026, 12, 15, 14, 0)),
        ("1w", dt(2026, 12, 19, 14, 0)),
        ("+10m", dt(2026, 12, 12, 14, 10)),
        ("30分鐘後", dt(2026, 12, 12, 14, 30)),
        ("2小時", dt(2026, 12, 12, 16, 0)),
        ("1小時30分", dt(2026, 12, 12, 15, 30)),
        ("1天2小時", dt(2026, 12, 13, 16, 0)),
        ("半小時", dt(2026, 12, 12, 14, 30)),
        ("3天", dt(2026, 12, 15, 14, 0)),
        ("1週", dt(2026, 12, 19, 14, 0)),
        ("2禮拜", dt(2026, 12, 26, 14, 0)),
    ],
)
def test_relative_durations(text, expected):
    assert parse(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("明天 9:00", dt(2026, 12, 13, 9, 0)),
        ("明天", dt(2026, 12, 13, 9, 0)),  # no clock time -> 09:00
        ("今天 18:00", dt(2026, 12, 12, 18, 0)),
        ("後天 下午3點", dt(2026, 12, 14, 15, 0)),
        ("大後天 8:30", dt(2026, 12, 15, 8, 30)),
        ("tomorrow 7:15", dt(2026, 12, 13, 7, 15)),
        ("明日 21:00", dt(2026, 12, 13, 21, 0)),
    ],
)
def test_day_words(text, expected):
    assert parse(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("12/25 20:00", dt(2026, 12, 25, 20, 0)),
        ("12-25 20:00", dt(2026, 12, 25, 20, 0)),
        ("12月25日 晚上8點", dt(2026, 12, 25, 20, 0)),
        ("2027-01-01 00:30", dt(2027, 1, 1, 0, 30)),
        ("2026/12/31 23:59", dt(2026, 12, 31, 23, 59)),
        ("2026年12月31日 10:00", dt(2026, 12, 31, 10, 0)),
        ("12-25", dt(2026, 12, 25, 9, 0)),  # date only -> 09:00
        # Year omitted and the date already went by -> next year.
        ("1/1 10:00", dt(2027, 1, 1, 10, 0)),
    ],
)
def test_absolute_dates(text, expected):
    assert parse(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("21:30", dt(2026, 12, 12, 21, 30)),
        ("21：30", dt(2026, 12, 12, 21, 30)),  # full-width colon
        ("晚上9點半", dt(2026, 12, 12, 21, 30)),
        ("下午3點", dt(2026, 12, 12, 15, 0)),
        ("3pm", dt(2026, 12, 12, 15, 0)),
        ("11:59pm", dt(2026, 12, 12, 23, 59)),
        ("23點15分", dt(2026, 12, 12, 23, 15)),
        # Already past today, so these mean tomorrow.
        ("9:00", dt(2026, 12, 13, 9, 0)),
        ("13:00", dt(2026, 12, 13, 13, 0)),
        ("中午12點", dt(2026, 12, 13, 12, 0)),
        ("凌晨12點", dt(2026, 12, 13, 0, 0)),  # midnight, not noon
        ("早上8點", dt(2026, 12, 13, 8, 0)),
    ],
)
def test_bare_clock_times(text, expected):
    assert parse(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "abc",
        "下禮拜三",  # weekday names aren't supported; must not silently misparse
        "昨天 9:00",
        "25:00",
        "12:75",
        "2/30 10:00",  # no such date
        "2020-01-01 00:00",  # in the past
        "9999-01-01 00:00",  # beyond REMINDER_MAX_DAYS_AHEAD
        "0m",  # zero-length duration
    ],
)
def test_rejections(text):
    with pytest.raises(ReminderTimeError):
        parse(text)


def test_error_message_lists_accepted_formats():
    with pytest.raises(ReminderTimeError) as excinfo:
        parse("下禮拜三")
    message = str(excinfo.value)
    assert "下禮拜三" in message
    for hint in ("相對時間", "明天", "指定日期"):
        assert hint in message


def test_max_days_ahead_is_configurable():
    assert parse_reminder_time("300d", now=NOW, tz=TZ, max_days_ahead=365)
    with pytest.raises(ReminderTimeError):
        parse_reminder_time("300d", now=NOW, tz=TZ, max_days_ahead=30)


def test_result_is_timezone_aware_and_whole_seconds():
    result = parse("30m")
    assert result.tzinfo is not None
    assert result.microsecond == 0


def test_timezone_actually_shifts_the_instant():
    """The same wall-clock string in two zones is two different instants."""
    taipei = parse_reminder_time("明天 9:00", now=NOW, tz=TZ)
    utc_now = NOW.astimezone(ZoneInfo("UTC"))
    utc = parse_reminder_time("明天 9:00", now=utc_now, tz=ZoneInfo("UTC"))
    assert taipei.timestamp() != utc.timestamp()
    assert (utc.timestamp() - taipei.timestamp()) == 8 * 3600
