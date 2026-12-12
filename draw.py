"""Random draw helper for ``/draw``.

Pure logic, no Discord types, so it can be unit-tested on its own.

Options are typed as one free-form string. Any of ``,``, ``，``, ``、``, ``;``,
``；`` or a newline separates them; when the string contains none of those, we
fall back to splitting on whitespace so ``A B C`` still works. That split order
matters: using a comma keeps multi-word entries ("Alice Wang") in one piece,
which whitespace splitting alone would tear apart.
"""

import random
import re

# Explicit separators, tried before the whitespace fallback.
_SEPARATOR_RE = re.compile(r"[,，、;；\n\r\t]+")

# Guard rails: enough for a big giveaway, small enough to stay inside one embed.
MAX_OPTIONS = 100
MAX_OPTION_LENGTH = 100

# Draws use the OS CSPRNG rather than the default Mersenne Twister: a draw is
# often for something people care about, and SystemRandom can't be predicted
# from previously observed results.
_rng = random.SystemRandom()


class DrawError(ValueError):
    """Bad draw input. The message is user-facing (Traditional Chinese)."""


def parse_draw_options(raw: str) -> list[str]:
    """Split ``raw`` into the candidate pool.

    Duplicates are kept on purpose: listing a name twice is a simple way to
    give it two tickets.
    """
    text = (raw or "").strip()
    if not text:
        raise DrawError("請提供候選項目，例如 `A,B,C`。")

    if _SEPARATOR_RE.search(text):
        parts = _SEPARATOR_RE.split(text)
    else:
        parts = re.split(r"\s+", text)

    options = [part.strip() for part in parts]
    options = [part for part in options if part]

    if len(options) < 2:
        raise DrawError(
            "至少需要 2 個候選項目。請用 `,`、`、` 或換行分隔，例如 `A,B,C`。"
        )
    if len(options) > MAX_OPTIONS:
        raise DrawError(f"候選項目太多了（{len(options)} 個），最多 {MAX_OPTIONS} 個。")

    too_long = [opt for opt in options if len(opt) > MAX_OPTION_LENGTH]
    if too_long:
        raise DrawError(
            f"單一選項不能超過 {MAX_OPTION_LENGTH} 個字（例如「{too_long[0][:20]}...」）。"
        )
    return options


def draw_winners(options: list[str], count: int) -> list[str]:
    """Draw ``count`` entries without replacement."""
    if count < 1:
        raise DrawError("抽出數量至少要 1。")
    if count > len(options):
        raise DrawError(
            f"抽出數量（{count}）比候選項目數（{len(options)}）還多，無法抽出。"
        )
    return _rng.sample(options, count)
