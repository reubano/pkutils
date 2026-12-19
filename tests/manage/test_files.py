"""Tests reading and writing files the manage commands change."""

from __future__ import annotations

import os
import secrets
import shutil
import stat
from pathlib import Path
from typing import IO, TYPE_CHECKING

import click
import pytest

from manage._files import read_bytes, read_path, write_files
from tests import POSIX_ONLY

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

UMASK = 0o022
PRIVATE_MODE = 0o600  # (rw-------)
EXECUTABLE_MODE = 0o751  # (rwxr-x--x)

TEMP_ID = "0123456789abcdef"
LONG_NAME = f"{'v' * 237}.py"  # near the usual 255-byte limit

DEFAULT_MODE = 0o644


@pytest.mark.parametrize("read", [read_path, read_bytes], ids=["text", "bytes"])
def test_readers_report_a_missing_file(
    tmp_path: Path, read: Callable[[Path], str | bytes]
) -> None:
    """Names the missing file."""
    with pytest.raises(click.ClickException, match=r"nope\.rst not found"):
        _ = read(tmp_path / "nope.rst")


def test_read_path_names_a_file_that_is_not_utf8(tmp_path: Path) -> None:
    """Fails with the file's name instead of a decoding error."""
    _ = (path := tmp_path / "a.py").write_bytes(b"\xff\n")

    with pytest.raises(click.ClickException, match=r"a\.py isn't valid UTF-8"):
        _ = read_path(path)


def test_read_path_reads_a_missing_file_as_empty_when_asked(tmp_path: Path) -> None:
    """Gives empty text when ``missing_ok`` is set for a non-existing file."""
    assert read_path(tmp_path / "nope", missing_ok=True) == ""


def test_read_path_keeps_crlf_without_translating(tmp_path: Path) -> None:
    """Reads CRLF line endings as they are."""
    _ = (path := tmp_path / "a.toml").write_bytes(b"a = 1\r\nb = 2\r\n")
    assert read_path(path, translate_newlines=False) == "a = 1\r\nb = 2\r\n"


@pytest.mark.parametrize(
    ("translate", "newline"), [(True, None), (False, "")], ids=["translate", "as-is"]
)
def test_write_files_passes_the_newline_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    translate: bool,
    newline: str | None,
) -> None:
    """Writes with either the platform's line endings, or the text as is."""
    modes: list[str | None] = []
    fdopen = os.fdopen

    def record(
        fd: int, mode: str, *, encoding: str | None, newline: str | None
    ) -> IO[str] | IO[bytes]:
        modes.append(newline)
        return fdopen(fd, mode, encoding=encoding, newline=newline)

    monkeypatch.setattr(os, "fdopen", record)
    write_files({tmp_path / "a.toml": "a = 1\r\n"}, translate_newlines=translate)
    assert modes == [newline]


def test_write_files_keeps_the_file_when_a_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaves the old file, and no temporary file, when the swap fails."""
    _ = (path := tmp_path / "a.toml").write_text("a = 1\n")

    def fail(_self: Path, _target: Path) -> Path:
        raise PermissionError(path)

    monkeypatch.setattr(Path, "replace", fail)

    with pytest.raises(PermissionError):
        write_files({path: "a = 2\n"})

    assert [path.name for path in tmp_path.iterdir()] == ["a.toml"]
    assert path.read_text() == "a = 1\n"


def test_write_files_leaves_a_file_at_its_temporary_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails on a temporary name that's taken, and leaves both files alone."""
    _ = (path := tmp_path / "a.toml").write_text("a = 1\n")
    _ = (taken := tmp_path / f".{TEMP_ID}.tmp").write_text("theirs\n")

    def fixed_id(_nbytes: int | None = None) -> str:
        return TEMP_ID

    monkeypatch.setattr(secrets, "token_hex", fixed_id)

    with pytest.raises(FileExistsError):
        write_files({path: "a = 2\n"})

    assert (path.read_text(), taken.read_text()) == ("a = 1\n", "theirs\n")


@pytest.fixture
def umask_022() -> Iterator[None]:
    """Sets the common ``022`` umask for a test."""
    old = os.umask(UMASK)
    yield
    _ = os.umask(old)


@POSIX_ONLY
@pytest.mark.usefixtures("umask_022")
@pytest.mark.parametrize(
    "mode", [PRIVATE_MODE, EXECUTABLE_MODE], ids=["private", "executable"]
)
def test_write_files_never_widens_the_file_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    """Writes the new content under the old file's permissions, and keeps them."""
    _ = (path := tmp_path / "a.sh").write_text("echo 1\n")
    path.chmod(mode)
    copymode, written = shutil.copymode, list[int]()

    def record(source: Path, temp: Path) -> None:
        written.append(stat.S_IMODE(temp.stat().st_mode))
        copymode(source, temp)

    monkeypatch.setattr(shutil, "copymode", record)
    write_files({path: "echo 2\n"})
    assert (written, stat.S_IMODE(path.stat().st_mode)) == ([mode & ~UMASK], mode)


@POSIX_ONLY
@pytest.mark.usefixtures("umask_022")
def test_write_files_gives_a_new_file_the_default_mode(tmp_path: Path) -> None:
    """Creates a file with the umask's permissions, as ``open`` would."""
    write_files({(path := tmp_path / "a.toml"): "a = 1\n"})
    assert stat.S_IMODE(path.stat().st_mode) == DEFAULT_MODE


@POSIX_ONLY
def test_write_files_follows_a_symlink(tmp_path: Path) -> None:
    """Updates the file a relative symlink points to, and keeps the link."""
    (folder := tmp_path / "real").mkdir()
    _ = (target := folder / "a.toml").write_text("a = 1\n")
    target.chmod(PRIVATE_MODE)
    (link := tmp_path / "a.toml").symlink_to(Path("real", "a.toml"))
    write_files({link: "a = 2\n"})
    assert link.readlink() == Path("real", "a.toml")
    assert target.read_text() == "a = 2\n"
    assert stat.S_IMODE(target.stat().st_mode) == PRIVATE_MODE


@POSIX_ONLY
def test_write_files_takes_a_long_name(tmp_path: Path) -> None:
    """Writes a file whose name leaves no room for a longer temporary one."""
    write_files({(path := tmp_path / LONG_NAME): "a = 1\n"})
    assert path.read_text() == "a = 1\n"


def test_write_files_creates_missing_folders(tmp_path: Path) -> None:
    """Creates the parent folders of each file it writes."""
    first, second = tmp_path / "a.txt", tmp_path / ".cache" / "stamp"
    write_files({first: "one\n", second: "two\n"})
    assert (first.read_text(), second.read_text()) == ("one\n", "two\n")
