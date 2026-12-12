"""/draw: option splitting, limits, and the draw itself."""

from collections import Counter

import pytest

from draw import MAX_OPTIONS, DrawError, draw_winners, parse_draw_options


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("A,B,C", ["A", "B", "C"]),
        ("A, B , C", ["A", "B", "C"]),
        ("甲，乙，丙", ["甲", "乙", "丙"]),
        ("甲、乙、丙", ["甲", "乙", "丙"]),
        ("A;B;C", ["A", "B", "C"]),
        ("A；B；C", ["A", "B", "C"]),
        ("A\nB\nC", ["A", "B", "C"]),
        ("A,,B,", ["A", "B"]),
        # No explicit separator anywhere -> fall back to whitespace.
        ("A B C", ["A", "B", "C"]),
        ("甲 乙 丙", ["甲", "乙", "丙"]),
        ("A　B", ["A", "B"]),
        # ...but once a comma appears, spaces stay inside the option.
        ("Alice Wang, Bob Lee", ["Alice Wang", "Bob Lee"]),
        # Duplicates are kept: listing a name twice is an extra ticket.
        ("A,A,B", ["A", "A", "B"]),
    ],
)
def test_parse_splits_options(raw, expected):
    assert parse_draw_options(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "OnlyOne",  # almost always a separator the user expected us to know
        ",".join(str(i) for i in range(MAX_OPTIONS + 1)),
        "x" * 101 + ",B",  # single option too long
    ],
)
def test_parse_rejects(raw):
    with pytest.raises(DrawError):
        parse_draw_options(raw)


def test_parse_accepts_exactly_max_options():
    options = parse_draw_options(",".join(str(i) for i in range(MAX_OPTIONS)))
    assert len(options) == MAX_OPTIONS


def test_draw_returns_requested_count_without_repeats():
    pool = ["A", "B", "C", "D", "E"]
    winners = draw_winners(pool, 3)
    assert len(winners) == 3
    assert len(set(winners)) == 3
    assert set(winners) <= set(pool)


def test_draw_all_options_is_a_permutation():
    pool = ["A", "B", "C"]
    assert sorted(draw_winners(pool, 3)) == pool


@pytest.mark.parametrize("count", [0, -1, 6])
def test_draw_rejects_bad_counts(count):
    with pytest.raises(DrawError):
        draw_winners(["A", "B", "C", "D", "E"], count)


def test_draw_can_pick_a_duplicated_entry_twice():
    # "A" holds two tickets, so drawing 2 of 2 must yield both of them.
    assert sorted(draw_winners(["A", "A"], 2)) == ["A", "A"]


def test_draw_is_roughly_uniform():
    """A biased RNG or an off-by-one in sampling would skew this badly."""
    draws = 30000
    counts = Counter(draw_winners(["A", "B", "C"], 1)[0] for _ in range(draws))
    assert set(counts) == {"A", "B", "C"}
    expected = draws / 3
    # ±5% of the expected share; ~12 sigma, so this will not flake.
    assert all(abs(n - expected) < expected * 0.05 for n in counts.values()), counts
