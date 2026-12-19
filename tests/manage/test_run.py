"""Tests starting external tools."""

from __future__ import annotations

import subprocess
import sys
import typing
from typing import TYPE_CHECKING

import click
import pytest

from manage._run import (
    _find_tool,
    capture,
    capture_streams,
    capture_utf8,
    gen_git_paths,
    gen_staged_paths,
    get_output,
    run,
)
from tests import GIT, POSIX_ONLY

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

# one file in the folder plus the 2 passed through the environment
EXPECTED_CODE = 3


def test_find_tool_reports_a_missing_tool() -> None:
    """Names the tool it couldn't find."""
    with pytest.raises(click.ClickException, match="no-such-tool-here not found"):
        _ = _find_tool("no-such-tool-here")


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


def test_capture_streams_returns_stdout_and_stderr(tmp_path: Path) -> None:
    """Gets the tool's standard output and standard error."""
    code = "import os, sys; print(os.getcwd()); print('careful', file=sys.stderr)"
    output, errors = capture_streams(sys.executable, "-c", code, cwd=tmp_path)
    assert (output.strip(), errors.strip()) == (str(tmp_path.resolve()), "careful")


def test_capture_utf8_decodes_stdout() -> None:
    """Keeps line breaks, and replaces bytes that aren't UTF-8."""
    code = "import sys; sys.stdout.buffer.write(b'\\xc3\\xa9\\r\\n\\xff')"
    assert capture_utf8(sys.executable, "-c", code) == "é\r\n\ufffd"


def test_capture_utf8_raises_with_the_decoded_output() -> None:
    """Raises with a failed tool's decoded output and error."""
    code = "import sys; sys.stdout.buffer.write(b'\\xc3\\xa9'); "
    code += "sys.stderr.write('careful'); sys.exit(1)"

    with pytest.raises(subprocess.CalledProcessError) as info:
        _ = capture_utf8(sys.executable, "-c", code)

    error = info.value
    assert (get_output(error), get_output(error, stderr=True)) == ("é", "careful")


@pytest.mark.parametrize("start", [capture, capture_streams])
def test_capture_raises_on_failure(start: Callable[..., object]) -> None:
    """Raises when the tool exits non-zero."""
    with pytest.raises(subprocess.CalledProcessError):
        _ = start(sys.executable, "-c", "raise SystemExit(1)")


def test_capture_raises_with_text_for_path_listings(tmp_path: Path) -> None:
    """Raises with a failed listing's error as text."""
    with pytest.raises(subprocess.CalledProcessError) as info:
        _ = capture(GIT, "no-such-command", "-z", cwd=tmp_path)

    stderr = typing.cast("object", info.value.stderr)
    assert isinstance(stderr, str)
    assert "no-such-command" in stderr


def test_gen_git_paths_lists_what_git_sees(tmp_path: Path) -> None:
    """Lists tracked and untracked files, except ignored or deleted ones."""
    (tmp_path / "sub").mkdir()

    for path in ("tracked.txt", "gone.txt", "sub/new.txt", "ignored.txt", "café.py"):
        _ = (tmp_path / path).write_text("x")

    _ = (tmp_path / ".gitignore").write_text("ignored.txt\n")
    _ = capture(GIT, "init", "--quiet", cwd=tmp_path)
    _ = capture(GIT, "add", "tracked.txt", "gone.txt", cwd=tmp_path)

    # moves the tracked file out of the working tree
    _ = (tmp_path / "gone.txt").rename(tmp_path / "moved.dat")
    paths = sorted(gen_git_paths(tmp_path))
    assert paths == [".gitignore", "café.py", "moved.dat", "sub/new.txt", "tracked.txt"]


@POSIX_ONLY
def test_gen_git_paths_skips_symlinks(tmp_path: Path) -> None:
    """Skips links, even dangling or looped ones, and the files behind them."""
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    (repo / "sub").mkdir(parents=True)

    for path in ("real.txt", "sub/tracked.txt"):
        _ = (repo / path).write_text("x")

    _ = capture(GIT, "init", "--quiet", cwd=repo)
    _ = capture(GIT, "add", ".", cwd=repo)
    _ = (repo / "sub").rename(outside)
    (repo / "sub").symlink_to(outside)
    (repo / "inner.txt").symlink_to("real.txt")
    (repo / "outer.txt").symlink_to(outside / "tracked.txt")
    (repo / "dangling.txt").symlink_to("missing.txt")
    (repo / "loop.txt").symlink_to("loop.txt")
    _ = capture(GIT, "add", "inner.txt", cwd=repo)
    assert list(gen_git_paths(repo)) == ["real.txt"]


def test_gen_staged_paths_lists_the_index_changes(tmp_path: Path) -> None:
    """Lists staged files by their real names."""
    for name in ("café.py", "staged.txt", "unstaged.txt"):
        _ = (tmp_path / name).write_text("x")

    _ = capture(GIT, "init", "--quiet", cwd=tmp_path)
    _ = capture(GIT, "add", "café.py", "staged.txt", cwd=tmp_path)
    assert sorted(gen_staged_paths(tmp_path)) == ["café.py", "staged.txt"]


@POSIX_ONLY
@pytest.mark.parametrize("lister", [gen_git_paths, gen_staged_paths])
def test_git_listers_keep_line_breaks_in_names(
    tmp_path: Path, lister: Callable[[Path], Iterator[str]]
) -> None:
    """Lists files with a line break in their name by its real name."""
    names = ["a\nb.py", "a\r\nb.py", "a\rb.py"]

    for name in names:
        _ = (tmp_path / name).write_text("x")

    _ = capture(GIT, "init", "--quiet", cwd=tmp_path)
    _ = capture(GIT, "add", ".", cwd=tmp_path)
    assert sorted(lister(tmp_path)) == names
