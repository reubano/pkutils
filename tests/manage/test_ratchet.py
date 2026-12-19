"""Tests checking, lowering, and recording a pyproject.toml ceiling."""

from __future__ import annotations

from datetime import date

import click
import pytest
import tomllib
from hypothesis import example, given
from hypothesis import strategies as st

from manage._project import get_table
from manage._ratchet import Ratchet, build_lowered_text, ratchet_ceiling
from tests.strategies import LINE_BREAKS

_DECOY_TABLES = [
    '[project]\nname = "pkg"\nuncovered = 50',
    "[tool.pkutils]\nuncovered = 40\nuncovered-lowered = 2026-01-01",
    "[tool.other]  # uncovered = 1\nuncovered = 30",
]

_NEIGHBOR_LINES = st.sampled_from(["", "# a note", "other = 1", "uncovered-total = 9"])
_CEILING_LINES = st.lists(_NEIGHBOR_LINES, unique=True)
_CEILINGS = st.integers(1, 10**6)
_DAYS = st.dates()
_DECOY_ORDERS = st.permutations(_DECOY_TABLES)
_KEY_COMMENTS = st.sampled_from(["", "  # missed lines"])
_SLOT_ORDERS = st.sampled_from([("K",), ("K", "L"), ("L", "K")])

_LOOKALIKE = """\
[ tool . pkutils . coverage ]  # c
uncovered-total = 9
uncovered = {}
{}[tool.other]
uncovered = 9
"""

TABLE = "tool.pkutils.coverage"
_CEILING_HEADERS = st.sampled_from([f"[{TABLE}]", "[ tool . pkutils . coverage ]  # c"])
DAY = date(2026, 12, 18)

PYPROJECT = """\
[project]
name = "pkg"
uncovered = 50

# project settings
[tool.pkutils.coverage]
# the ceiling
uncovered   =  12   # missed lines and branches
uncovered-lowered = 2026-01-01

[tool.other]
uncovered = 40
"""

LOWERED = """\
[project]
name = "pkg"
uncovered = 50

# project settings
[tool.pkutils.coverage]
# the ceiling
uncovered   =  7   # missed lines and branches
uncovered-lowered = 2026-12-18

[tool.other]
uncovered = 40
"""

EMBEDDED_HEADER_TEXT = (
    "[tool.y]\ns = '''\n[tool.x]\nmissed = 9\n'''\n[tool.x]\nmissed = 9\n"
)


def test_lowers_only_the_table_lines() -> None:
    """Rewrites only the ceiling and date in place."""
    ratchet = ratchet_ceiling(PYPROJECT, "uncovered", 7, "misses", TABLE, today=DAY)
    message = "7 misses; lowered the ceiling from 12 on 2026-12-18."
    assert ratchet == Ratchet(exceeded=False, message=message, source=LOWERED)


def test_fails_a_higher_count() -> None:
    """Flags the count and keeps the text when the count exceeds the ceiling."""
    ratchet = ratchet_ceiling(PYPROJECT, "uncovered", 13, "misses", TABLE, today=DAY)
    message = "13 misses exceed the recorded ceiling of 12."
    assert ratchet == Ratchet(exceeded=True, message=message, source=None)


@pytest.mark.parametrize(
    "text",
    [
        "[tool.pkutils.coverage]\n",
        '[tool.pkutils.coverage]\nuncovered = "12"\n',
        "[tool.pkutils.coverage]\nuncovered = true\n",
    ],
)
def test_rejects_a_missing_or_non_integer_ceiling(text: str) -> None:
    """Raises instead of recording a ceiling that isn't there."""
    match = r"\[tool.pkutils.coverage\].uncovered in pyproject.toml must be an integer"
    with pytest.raises(click.ClickException, match=match):
        _ = ratchet_ceiling(text, "uncovered", 1, "misses", TABLE, today=DAY)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("tool.x.missed = 9\n", r"No \[tool.x\] header found to update"),
        ("[tool.x]\n[tool.y]\nmissed = 9\n", r"No missed line found in \[tool.x\]"),
        ("[tool.x]\nmissed = {a = 1}\n", r"No missed line found in \[tool.x\]"),
        (EMBEDDED_HEADER_TEXT, r"changed more than \[tool.x\].missed"),
    ],
)
def test_build_lowered_text_rejects_untouchable_text(text: str, message: str) -> None:
    """Raises when the ceiling isn't on its own line under the table's header."""
    with pytest.raises(click.ClickException, match=message):
        _ = build_lowered_text(text, "missed", 3, "tool.x", day=DAY)


@st.composite
def _ceiling_sources(draw: st.DrawFn) -> tuple[str, str, int, date]:
    """Selects a pyproject.toml with a ceiling, the lowered text, and why."""
    ceiling = draw(_CEILINGS)
    counts = st.integers(0, ceiling - 1)
    count, today = draw(counts), draw(_DAYS)
    decoys = draw(_DECOY_ORDERS)
    splits = st.integers(0, len(decoys))
    split = draw(splits)
    header = draw(_CEILING_HEADERS)
    gap = st.sampled_from(["", " ", "  "])
    key_line = f"uncovered{draw(gap)}={draw(gap)}{{}}"
    key_line += draw(_KEY_COMMENTS)
    templates = {"K": key_line, "L": "uncovered-lowered = {}"}

    # the key line with the day line after it, before it, or added after it
    slots = draw(_SLOT_ORDERS)
    old = {"K": ceiling, "L": draw(_DAYS)}
    new = {"K": count, "L": today}
    lines = draw(_CEILING_LINES)
    positions = st.integers(0, len(lines))
    at = draw(positions)
    head, tail = lines[:at], lines[at:]
    lowered_slots = ("K", "L") if slots == ("K",) else slots
    blocks = (
        [templates[slot].format(values[slot]) for slot in kept]
        for kept, values in [(slots, old), (lowered_slots, new)]
    )
    end = draw(LINE_BREAKS)
    before, after = decoys[:split], decoys[split:]
    texts = (
        "\n".join([*before, header, *head, *block, *tail, *after, ""]).replace(
            "\n", end
        )
        for block in blocks
    )
    source, lowered = texts
    return source, lowered, count, today


@given(_ceiling_sources())
@example(
    (
        f"[{TABLE}]\nuncovered = 9\n",
        f"[{TABLE}]\nuncovered = 7\nuncovered-lowered = {DAY}\n",
        7,
        DAY,
    )
)
@example(
    (
        _LOOKALIKE.format(9, "").replace("\n", "\r\n"),
        _LOOKALIKE.format(3, f"uncovered-lowered = {DAY}\n").replace("\n", "\r\n"),
        3,
        DAY,
    )
)
def test_ratchet_ceiling_reads_back_the_lowered_ceiling(
    case: tuple[str, str, int, date],
) -> None:
    """The lowered pyproject reads back the count and day."""
    source, lowered, count, today = case
    ratchet = ratchet_ceiling(source, "uncovered", count, "misses", TABLE, today=today)
    table = get_table(tomllib.loads(ratchet.source or ""), *TABLE.split("."))
    assert (table["uncovered"], table["uncovered-lowered"]) == (count, today)
    assert ratchet.source == lowered
