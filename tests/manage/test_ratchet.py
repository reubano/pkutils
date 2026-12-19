"""Tests checking, lowering, and recording a pyproject.toml ceiling."""

from __future__ import annotations

from typing import TYPE_CHECKING

import click
import pytest
import tomllib
from hypothesis import example, given
from hypothesis import strategies as st

from manage._project import get_table
from manage._ratchet import _build_lowered_text, _Ratchet, ratchet_ceiling
from tests import TODAY
from tests.strategies import DATES, LINE_BREAKS

if TYPE_CHECKING:
    from datetime import date

_DECOY_TABLES = [
    '[project]\nname = "pkg"\nuncovered = 50',
    "[tool.pkutils]\nuncovered = 40\nuncovered-lowered = 2026-01-01",
    "[tool.other]  # uncovered = 1\nuncovered = 30",
]

_NEIGHBOR_LINES = st.sampled_from(["", "# a note", "other = 1", "uncovered-total = 9"])
_CEILING_LINES = st.lists(_NEIGHBOR_LINES, unique=True)
_CEILINGS = st.integers(1, 10**6)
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

LOWERED_MESSAGE = "7 misses; lowered the ceiling from 12 on 2026-12-18."
EXCEEDED_MESSAGE = "13 misses exceed the recorded ceiling of 12."

EMBEDDED_HEADER_TEXT = (
    "[tool.y]\ns = '''\n[tool.x]\nmissed = 9\n'''\n[tool.x]\nmissed = 9\n"
)


@pytest.mark.parametrize(
    ("count", "exceeded", "message", "source"),
    [
        # rewrites only the ceiling and date in place
        (7, False, LOWERED_MESSAGE, LOWERED),
        # flags the count and keeps the text
        (13, True, EXCEEDED_MESSAGE, None),
    ],
)
def test_ratchet_ceiling_lowers_or_flags_the_ceiling(
    count: int, message: str, source: str | None, *, exceeded: bool
) -> None:
    """Lowers the ceiling to a lower count and flags a count above it."""
    ratchet = ratchet_ceiling(
        PYPROJECT, "uncovered", count, "misses", TABLE, today=TODAY
    )
    assert ratchet == _Ratchet(exceeded=exceeded, message=message, source=source)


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
        _ = ratchet_ceiling(text, "uncovered", 1, "misses", TABLE, today=TODAY)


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
        _ = _build_lowered_text(text, "missed", 3, "tool.x", today=TODAY)


@st.composite
def _ceiling_sources(draw: st.DrawFn) -> tuple[str, str, int, date]:
    """Selects a pyproject.toml with a ceiling, the lowered text, and why."""
    ceiling = draw(_CEILINGS)
    counts = st.integers(0, ceiling - 1)
    count, today = draw(counts), draw(DATES)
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
    old = {"K": ceiling, "L": draw(DATES)}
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
        f"[{TABLE}]\nuncovered = 7\nuncovered-lowered = {TODAY}\n",
        7,
        TODAY,
    )
)
@example(
    (
        _LOOKALIKE.format(9, "").replace("\n", "\r\n"),
        _LOOKALIKE.format(3, f"uncovered-lowered = {TODAY}\n").replace("\n", "\r\n"),
        3,
        TODAY,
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
