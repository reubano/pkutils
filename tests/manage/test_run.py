"""Tests starting external tools."""

from __future__ import annotations

import subprocess
import sys
from typing import TYPE_CHECKING

import click
import pytest

from manage._run import capture, find_tool, gen_staged, list_files, run

if TYPE_CHECKING:
    from pathlib import Path

# one file in the folder plus the 2 passed through the environment
EXPECTED_CODE = 3


def test_find_tool_reports_a_missing_tool() -> None:
    """Names the tool it couldn't find."""
    with pytest.raises(click.ClickException, match="no-such-tool-here not found"):
        _ = find_tool("no-such-tool-here")


def test_run_returns_the_exit_code(tmp_path: Path) -> None:
    """Runs in ``cwd`` with ``env`` and returns the exit code."""
    code = "import os, sys; sys.exit(len(os.listdir()) + int(os.environ['EXTRA']))"
    (tmp_path / "file").touch()
    env = {"EXTRA": "2"}
    assert run(sys.executable, "-c", code, env=env, cwd=tmp_path) == EXPECTED_CODE


def test_capture_returns_stdout(tmp_path: Path) -> None:
    """Gets the tool's standard output."""
    code = "import os; print(os.getcwd())"
    output = capture(sys.executable, "-c", code, cwd=tmp_path)
    assert output.strip() == str(tmp_path.resolve())


def test_capture_raises_on_failure() -> None:
    """Raises when the tool exits non-zero."""
    with pytest.raises(subprocess.CalledProcessError):
        _ = capture(sys.executable, "-c", "raise SystemExit(1)")


def test_list_files_lists_what_git_sees(tmp_path: Path) -> None:
    """Lists tracked and untracked files, except ignored or deleted ones."""
    (tmp_path / "sub").mkdir()

    for name in ("tracked.txt", "gone.txt", "sub/new.txt", "ignored.txt", "café.py"):
        _ = (tmp_path / name).write_text("x")

    _ = (tmp_path / ".gitignore").write_text("ignored.txt\n")
    _ = capture("git", "init", "--quiet", cwd=tmp_path)
    _ = capture("git", "add", "tracked.txt", "gone.txt", cwd=tmp_path)

    # moves the tracked file out of the working tree
    _ = (tmp_path / "gone.txt").rename(tmp_path / "moved.dat")
    names = sorted(list_files(tmp_path))
    assert names == [".gitignore", "café.py", "moved.dat", "sub/new.txt", "tracked.txt"]


def test_list_staged_lists_the_index_changes(tmp_path: Path) -> None:
    """Lists staged files by their real names."""
    for name in ("café.py", "staged.txt", "unstaged.txt"):
        _ = (tmp_path / name).write_text("x")

    _ = capture("git", "init", "--quiet", cwd=tmp_path)
    _ = capture("git", "add", "café.py", "staged.txt", cwd=tmp_path)
    assert sorted(gen_staged(tmp_path)) == ["café.py", "staged.txt"]
