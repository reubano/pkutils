"""Tests the check and fix for blank lines around code blocks."""

from __future__ import annotations

import ast
from itertools import product
from typing import TYPE_CHECKING

import click
import pytest
from click.testing import CliRunner

from manage._lint_spacing import _find_gaps, _gen_gaps, fix_spacing, lint_spacing
from manage._project import load_project
from manage._run import capture
from manage.cli import manager
from tests import GIT, PROJECT_HEAD, PYPROJECT_FILE

if TYPE_CHECKING:
    from pathlib import Path

    from manage._project import Project

MODULE_FILE = "a.py"
SOURCE = "a = 1\nif a:\n    b = 2\nc = 3\n"
SPACED = "a = 1\n\nif a:\n    b = 2\n\nc = 3\n"
CRLF_SOURCE = SOURCE.replace("\n", "\r\n")
CRLF_SPACED = SPACED.replace("\n", "\r\n")
BOM_SOURCE = f"\ufeff{SOURCE}"
CR_SOURCE = SOURCE.replace("\n", "\r")
CR_SPACED = SPACED.replace("\n", "\r")
CR_IN_STRING = 's = """a\rb"""\n# why\nif s:\n    b = 2\nc = 3\n'
MIXED_ENDINGS = 'a = 1\rif a:\r    b = 2\ns = """hello\nworld\nfoo"""\n'
COMMENTED = "a = 1\n# why\nwith a:\n    b = 1\n"
SPACED_COMMENT = "a = 1\n# why\n\nwith a:\n    b = 1\n"
STRING = "a = '''\nif b:\nc\n'''\n"
BRANCHES = "if a:\n    b = 1\nelif c:\n    b = 2\nelse:\n    b = 3\n"
ELSE_BLOCK = "if a:\n    b = 1\nelse:\n    for c in a:\n        b = c\n"
TRY_BLOCKS = "try:\n    with a:\n        b = 1\nfinally:\n    with a:\n        b = 2\n"

NESTED = """\
def f():
    '''F.'''
    for a in b:
        c = a
        while c:
            c -= 1
    return c
"""

ASYNC_BLOCKS = """\
async def f():
    a = 1
    async with a:
        b = 1
    async for c in a:
        b = c
"""

ISSUE = "needs a blank line above (run `manage prettify`)"
PATHS = (MODULE_FILE, "tests/a.py")
ISSUES = tuple(f"{path}:{line}: {ISSUE}" for path, line in product(PATHS, (2, 4)))
FIXED = tuple(f"{path}: added 2 blank line(s)" for path in PATHS)
NO_GAPS: list[int] = []


@pytest.fixture
def project(tmp_path: Path) -> Project:
    """Creates a git project with an unspaced file in its root and tests."""
    _ = (tmp_path / PYPROJECT_FILE).write_text(PROJECT_HEAD)
    (tests := tmp_path / "tests").mkdir()
    _ = (tests / MODULE_FILE).write_text(SOURCE)
    _ = (tmp_path / MODULE_FILE).write_text(SOURCE)
    _ = capture(GIT, "init", "--quiet", cwd=tmp_path)
    return load_project(tmp_path)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (SOURCE, [2, 4]),
        (SPACED, NO_GAPS),
        (CRLF_SOURCE, [2, 4]),
        (BOM_SOURCE, [2, 4]),
        (NESTED, [5, 7]),
        (ASYNC_BLOCKS, [3, 5]),
        (BRANCHES, NO_GAPS),
        (ELSE_BLOCK, NO_GAPS),
        (TRY_BLOCKS, NO_GAPS),
        (COMMENTED, [2]),
        (SPACED_COMMENT, NO_GAPS),
        (STRING, NO_GAPS),
        (CR_SPACED, NO_GAPS),
        (CR_IN_STRING, [3, 6]),
    ],
    ids=[
        "both-sides",
        "spaced",
        "crlf",
        "byte-order-mark",
        "nested",
        "async",
        "branches",
        "else",
        "try",
        "comment",
        "spaced-comment",
        "string",
        "cr-spaced",
        "cr-in-string",
    ],
)
def test_find_gaps(source: str, expected: list[int]) -> None:
    """Finds unspaced blocks, but not at a body's start or end, or in a string."""
    assert _find_gaps(source, MODULE_FILE) == expected


@pytest.mark.parametrize(
    "source",
    [
        SOURCE,
        NESTED,
        ASYNC_BLOCKS,
        COMMENTED,
        CR_SOURCE,
        CR_IN_STRING,
        MIXED_ENDINGS,
    ],
    ids=[
        "both-sides",
        "nested",
        "async",
        "comment",
        "cr",
        "cr-in-string",
        "mixed-endings",
    ],
)
def test_gen_gaps_leaves_none_and_keeps_the_code(source: str) -> None:
    """Adds every blank line at once without changing the code."""
    fixed = "".join(_gen_gaps(source, *_find_gaps(source, MODULE_FILE)))
    assert _find_gaps(fixed, MODULE_FILE) == NO_GAPS
    assert ast.dump(ast.parse(fixed)) == ast.dump(ast.parse(source))


def test_gen_gaps_copies_the_line_ending_above() -> None:
    """Keeps a CRLF file's endings consistent."""
    assert "".join(_gen_gaps(CRLF_SOURCE, 2, 4)) == CRLF_SPACED


def test_find_gaps_names_a_file_that_does_not_parse() -> None:
    """Fails on a syntax error instead of passing the file."""
    with pytest.raises(click.ClickException, match=r"a\.py:1: doesn't parse"):
        _ = _find_gaps("a =\n", MODULE_FILE)


def test_lint_spacing_checks_every_python_file(project: Project) -> None:
    """Checks the files git sees, or only the ones ``where`` names."""
    assert lint_spacing(project) == lint_spacing(project, ".") == (ISSUES, True)
    assert lint_spacing(project, MODULE_FILE) == (ISSUES[:2], True)
    assert lint_spacing(project, PYPROJECT_FILE) == ((), False)


def test_fix_spacing_changes_only_unspaced_files(project: Project) -> None:
    """Reports each file it changes, and changes nothing the second time."""
    assert fix_spacing(project, "tests") == (FIXED[1:], False)
    assert (project.root / MODULE_FILE).read_text() == SOURCE
    assert fix_spacing(project) == (FIXED[:1], False)
    assert (project.root / MODULE_FILE).read_text() == SPACED
    assert fix_spacing(project) == lint_spacing(project) == ((), False)


def test_fix_spacing_keeps_a_byte_order_mark(project: Project) -> None:
    """Adds blank lines without dropping the file's first character."""
    path = project.root / MODULE_FILE
    _ = path.write_text(BOM_SOURCE, encoding="utf-8")
    assert fix_spacing(project, MODULE_FILE) == (FIXED[:1], False)
    assert path.read_text(encoding="utf-8") == f"\ufeff{SPACED}"


def test_lint_command_checks_spacing(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs the check with ``--spacing``."""
    monkeypatch.chdir(project.root)
    result = CliRunner().invoke(manager, ["lint", "--spacing"])
    assert result.exit_code == 1
    assert result.output.splitlines() == [*ISSUES, "spacing: failed"]
