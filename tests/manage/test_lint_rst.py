"""Tests RST linting."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from manage._lint_rst import lint_rst
from manage._project import gen_lint_paths

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from manage._project import Project

GOOD = "Title\n=====\n\nSome text.\n"
BAD = "Title\n=====\n\nSee missing_.\n\n*unclosed |nope|\n"
BAD_ISSUES = 3
CIRCULAR_ISSUES = 3


def test_lint_rst_names_each_issue(
    tmp_path: Path, make_project: Callable[..., Project]
) -> None:
    """Gets each issue with its root-relative file and line."""
    good, bad = tmp_path / "good.rst", tmp_path / "bad.rst"
    _ = good.write_text(GOOD)
    _ = bad.write_text(BAD)
    assert lint_rst(make_project(tmp_path), good, bad) == [
        "bad.rst:6: Inline emphasis start-string without end-string.",
        'bad.rst:6: Undefined substitution referenced: "nope".',
        'bad.rst:4: Unknown target name: "missing".',
    ]


def test_lint_rst_defaults_to_the_tracked_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_project: Callable[..., Project],
) -> None:
    """Checks the files git tracks while ignoring info-level messages."""
    (tmp_path / "docs").mkdir()
    _ = (tmp_path / "docs" / "bad.rst").write_text(BAD)

    # a too-short underline on short text is only an info message
    _ = (tmp_path / "README.rst").write_text("Short\n===\n")
    calls: list[tuple[tuple[str, ...], Path | None]] = []

    def fake_capture(*args: str, cwd: Path | None = None) -> str:
        calls.append((args, cwd))
        return "README.rst\0docs/bad.rst\0"

    monkeypatch.setattr("manage._run.capture", fake_capture)
    assert len(lint_rst(make_project(tmp_path))) == BAD_ISSUES
    ls_files = ("git", "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    assert calls == [(ls_files, tmp_path)]


def test_lint_rst_reports_each_message_once(
    tmp_path: Path, make_project: Callable[..., Project]
) -> None:
    """Counts a transform message placed in the tree only once."""
    circular = tmp_path / "circular.rst"
    _ = circular.write_text(".. |a| replace:: |b|\n.. |b| replace:: |a|\n\n|a|\n")
    assert len(lint_rst(make_project(tmp_path), circular)) == CIRCULAR_ISSUES


def test_gen_lint_paths_needs_root_or_where() -> None:
    """Raises rather than guesses what to expand when given nothing."""
    with pytest.raises(ValueError, match="root or where"):
        _ = list(gen_lint_paths(("*.rst",)))
