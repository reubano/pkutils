"""Tests for the kept-cast ceiling."""

from __future__ import annotations

from typing import TYPE_CHECKING

import click
import pytest

from manage import _lint_escapes
from manage._lint_escapes import lint_escapes
from manage._project import Project
from tests import DIST_NAME, PACKAGE, PYPROJECT_FILE, TODAY, VERSION

if TYPE_CHECKING:
    from pathlib import Path

IMPORT = "import typing\n"
CAST = 'x = typing.cast("int", y)'
KEPT = f"{CAST}  # noqa: TID251\n"
BAN = '[tool.ruff.lint.flake8-tidy-imports.banned-api]\n"typing.cast".msg = "no"\n'
PYPROJECT = f"{BAN}[tool.pkutils.escapes]\ncasts = {{}}\ncasts-lowered = 2026-01-01\n"
FIX_ONLY = "[tool.ruff]\nfix-only = true\n"
LOWERED = f"casts = 2\ncasts-lowered = {TODAY}\n"


# the ceiling, then whether the check fails and the ceiling it leaves
@pytest.mark.parametrize(
    "case",
    [
        (3, False, LOWERED),
        (2, False, "casts = 2\ncasts-lowered = 2026-01-01\n"),
        (1, True, "casts = 1\ncasts-lowered = 2026-01-01\n"),
    ],
)
def test_lint_escapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: tuple[int, bool, str]
) -> None:
    """Counts the package's kept casts, skips a missing runner, and ratchets."""
    ceiling, failed, expected = case
    monkeypatch.setattr(_lint_escapes, "get_today", lambda: TODAY)
    package = tmp_path / PACKAGE
    package.mkdir()
    _ = (package / "__init__.py").write_text(IMPORT + KEPT * 2)
    pyproject = tmp_path / PYPROJECT_FILE
    _ = pyproject.write_text(PYPROJECT.format(ceiling))
    project = Project(tmp_path, pyproject, DIST_NAME, PACKAGE, VERSION)
    assert lint_escapes(project).failed is failed
    assert pyproject.read_text().endswith(expected)


@pytest.mark.parametrize(
    ("source", "failed"),
    [
        (f"{CAST}  # NOQA: TID251\n", True),
        (f"{CAST}  # type narrowing  # noqa: TID251\n", True),
        (f"# ruff: noqa: TID251\n{CAST}\n", True),
        ('x = "typing.cast(y)  # noqa: TID251"\n', False),
    ],
    ids=["uppercase", "after-a-comment", "file-level", "string"],
)
def test_lint_escapes_counts_each_exemption(
    tmp_path: Path, source: str, *, failed: bool
) -> None:
    """Counts a cast however its line is exempted, but not one in a string."""
    (package := tmp_path / PACKAGE).mkdir()
    _ = (package / "__init__.py").write_text(IMPORT + source)
    _ = (pyproject := tmp_path / PYPROJECT_FILE).write_text(PYPROJECT.format(0))
    project = Project(tmp_path, pyproject, DIST_NAME, PACKAGE, VERSION)
    assert lint_escapes(project).failed is failed


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (b"bad =\n", "can't check every file.*manage lint"),
        (b"# \xff\n", "(?s)can't check every file.*broken.py.*valid UTF-8"),
    ],
    ids=["syntax-error", "invalid-utf8"],
)
def test_lint_escapes_keeps_the_ceiling_after_a_skipped_file(
    tmp_path: Path, line: bytes, message: str
) -> None:
    """Fails instead of ratcheting on a count that misses a skipped file's casts."""
    (package := tmp_path / PACKAGE).mkdir()
    _ = (package / "__init__.py").write_text(IMPORT + KEPT)
    _ = (package / "broken.py").write_bytes(f"{IMPORT}{KEPT}".encode() + line)
    _ = (pyproject := tmp_path / PYPROJECT_FILE).write_text(PYPROJECT.format(2))
    project = Project(tmp_path, pyproject, DIST_NAME, PACKAGE, VERSION)

    with pytest.raises(click.ClickException, match=message):
        _ = lint_escapes(project)

    assert pyproject.read_text() == PYPROJECT.format(2)


def test_lint_escapes_counts_despite_a_fix_only_setting(tmp_path: Path) -> None:
    """Counts a cast when the project's settings hide Ruff's findings."""
    (package := tmp_path / PACKAGE).mkdir()
    _ = (package / "__init__.py").write_text(IMPORT + KEPT)
    pyproject = tmp_path / PYPROJECT_FILE
    _ = pyproject.write_text(PYPROJECT.format(0) + FIX_ONLY)
    project = Project(tmp_path, pyproject, DIST_NAME, PACKAGE, VERSION)
    assert lint_escapes(project).failed


def test_lint_escapes_counts_nothing_without_folders(tmp_path: Path) -> None:
    """Never falls back to the whole project when both folders are missing."""
    _ = (tmp_path / "setup.py").write_text(IMPORT + KEPT)
    _ = (pyproject := tmp_path / PYPROJECT_FILE).write_text(PYPROJECT.format(0))
    project = Project(tmp_path, pyproject, DIST_NAME, PACKAGE, VERSION)
    assert not lint_escapes(project).failed
