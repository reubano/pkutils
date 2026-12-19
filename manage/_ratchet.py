"""
Keeps a measured count from rising above a ceiling recorded in pyproject.toml.

Each ceiling is one integer key in a pyproject.toml table, with a ``<key>-lowered``
date beside it. A count above its ceiling fails. A count below it lowers the ceiling
and records the date. The count can only ever ratchet down.
"""

import re
import tomllib
from collections.abc import Mapping, Sequence
from datetime import date
from typing import NamedTuple

import click
import msgspec

from ._project import COMMENT, PYPROJECT_NAME, get_table


def _build_header(table: str) -> re.Pattern[str]:
    """Builds the pattern that matches ``table``'s header line."""
    dotted = r"[ \t]*\.[ \t]*".join(map(re.escape, table.split(".")))
    return re.compile(rf"(?m)^\[[ \t]*{dotted}[ \t]*\][ \t]*{COMMENT}\r?$")


def _build_value_line(key: str) -> re.Pattern[str]:
    """Builds the pattern that matches ``key``'s value line and retains comments."""
    prefix = rf"{re.escape(key)}[ \t]*=[ \t]*"
    return re.compile(rf"(?m)^([ \t]*{prefix})[^ \t#\r\n]+([ \t]*{COMMENT}\r?)$")


def _build_updated(
    document: Mapping[str, object],
    keys: Sequence[str],
    updates: Mapping[str, object],
) -> dict[str, object]:
    """Builds ``document`` with ``updates`` merged into the table at ``keys``."""
    if keys:
        updated = _build_updated(get_table(document, keys[0]), keys[1:], updates)
        _updates = {keys[0]: updated}
    else:
        _updates = updates

    return {**document, **_updates}


def build_lowered_text(
    source: str, key: str, count: int, table: str, *, day: date
) -> str:
    r"""
    Builds pyproject.toml with a lowered ceiling and the day it was lowered.

    Only changes ``table``'s ``key`` and ``<key>-lowered`` lines.

    Args:
        source: The contents of pyproject.toml.
        key: The ceiling's key in that table.
        count: The new ceiling.
        table: The dotted name of the table holding the ceiling, e.g.
            ``"tool.pkutils.coverage"``.

    Keyword Args:
        day: The day the ceiling was lowered.

    Returns:
        The updated contents.

    Raises:
        ClickException: When the table's header or ``key`` line isn't found, or the
            rewrite changes anything else (e.g., a header line inside a multiline
            string).

    Examples:
        >>> text = "[tool.x]\nmissed = 9  # ceiling\nmissed-lowered = 2026-01-01\n"
        >>> day = date(2026, 2, 3)
        >>> print(build_lowered_text(text, "missed", 7, "tool.x", day=day))
        [tool.x]
        missed = 7  # ceiling
        missed-lowered = 2026-02-03
        <BLANKLINE>
    """
    if (header := _build_header(table).search(source)) is None:
        msg = f"No [{table}] header found to update"
        raise click.ClickException(msg)

    start = header.end()
    following = re.compile(r"(?m)^[ \t]*\[").search(source, start)
    end = len(source) if following is None else following.start()
    _section = source[start:end]
    section, found = _build_value_line(key).subn(rf"\g<1>{count}\g<2>", _section, 1)

    if not found:
        msg = f"No {key} line found in [{table}] to update"
        raise click.ClickException(msg)

    lowered_key = f"{key}-lowered"
    value_line = _build_value_line(lowered_key)
    section, found = value_line.subn(rf"\g<1>{day}\g<2>", section, 1)

    if not found:
        # the key line's match keeps \r's, so only a CRLF file needs one added
        cr = "\r" if "\r\n" in source else ""
        line = _build_value_line(key)
        section = line.sub(rf"\g<0>\n{lowered_key} = {day}{cr}", section, 1)

    lowered = source[:start] + section + source[end:]
    updates = {key: count, lowered_key: day}
    expected = _build_updated(tomllib.loads(source), table.split("."), updates)

    if tomllib.loads(lowered) != expected:
        msg = (
            f"{PYPROJECT_NAME}: lowering the ceiling changed more than [{table}].{key}"
        )
        raise click.ClickException(msg)

    return lowered


class Ratchet(NamedTuple):
    """
    The outcome of checking a count against its ceiling.

    Attributes:
        exceeded: Whether the count exceeds the ceiling.
        message: The report to echo (to stderr when ``exceeded``).
        source: The pyproject.toml text with the lowered ceiling (``None`` when the
            ceiling stands).
    """

    exceeded: bool
    message: str
    source: str | None


def ratchet_ceiling(  # noqa: PLR0913
    source: str,
    key: str,
    count: int,
    noun: str,
    table: str,
    *,
    today: date,
) -> Ratchet:
    r"""
    Checks ``count`` against its recorded ceiling and lowers the ceiling on a gain.

    Args:
        source: The contents of pyproject.toml.
        key: The ceiling's key in that table.
        count: The measured count.
        noun: What ``count`` counts, for the report.

        table: The dotted name of the table holding the ceiling, e.g.
            ``"tool.pkutils.coverage"``.

    Keyword Args:
        today: The day of the measurement.

    Returns:
        Whether the count exceeds the ceiling, the report, and the new text when
        the ceiling is lowered.

    Raises:
        ClickException: When the ceiling isn't an integer.

    Examples:
        >>> text = "[tool.x]\nmissed = 9\n"
        >>> day = date(2026, 2, 3)
        >>> ratchet_ceiling(text, "missed", 9, "misses", "tool.x", today=day)
        Ratchet(exceeded=False, message='9 misses hold the ceiling of 9.', source=None)
    """
    value = get_table(tomllib.loads(source), *table.split(".")).get(key)

    try:
        ceiling = msgspec.convert(value, int)
    except msgspec.ValidationError as error:
        msg = f"[{table}].{key} in {PYPROJECT_NAME} must be an integer"
        raise click.ClickException(msg) from error

    if count > ceiling:
        message = f"{count} {noun} exceed the recorded ceiling of {ceiling}."
        ratchet = Ratchet(exceeded=True, message=message, source=None)
    elif count < ceiling:
        lowered = build_lowered_text(source, key, count, table, day=today)
        message = f"{count} {noun}; lowered the ceiling from {ceiling} on {today}."
        ratchet = Ratchet(exceeded=False, message=message, source=lowered)
    else:
        message = f"{count} {noun} hold the ceiling of {ceiling}."
        ratchet = Ratchet(exceeded=False, message=message, source=None)

    return ratchet
