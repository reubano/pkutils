"""Tests reading and writing files the manage commands change."""

from __future__ import annotations

from pathlib import Path

import click
import pytest

from manage._files import read_path, write_files


@pytest.mark.parametrize("binary", [False, True], ids=["text", "bytes"])
def test_read_path_reports_a_missing_file(tmp_path: Path, *, binary: bool) -> None:
    """Names the missing file."""
    with pytest.raises(click.ClickException, match=r"nope\.rst not found"):
        _ = read_path(tmp_path / "nope.rst", binary=binary)


@pytest.mark.parametrize(
    ("binary", "empty"), [(False, ""), (True, b"")], ids=["text", "bytes"]
)
def test_read_path_reads_a_missing_file_as_empty_when_asked(
    tmp_path: Path, *, binary: bool, empty: str | bytes
) -> None:
    """Gives empty content with ``missing_ok`` for a non-existing file."""
    assert read_path(tmp_path / "nope", binary=binary, missing_ok=True) == empty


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
    write_text = Path.write_text

    def record(
        self: Path,
        data: str,
        *,
        encoding: str | None = None,
        newline: str | None = None,
    ) -> int:
        modes.append(newline)
        return write_text(self, data, encoding=encoding, newline=newline)

    monkeypatch.setattr(Path, "write_text", record)
    write_files({tmp_path / "a.toml": "a = 1\r\n"}, translate_newlines=translate)
    assert modes == [newline]


def test_write_files_creates_missing_folders(tmp_path: Path) -> None:
    """Creates the parent folders of each file it writes."""
    first, second = tmp_path / "a.txt", tmp_path / ".cache" / "stamp"
    write_files({first: "one\n", second: "two\n"})
    assert (first.read_text(), second.read_text()) == ("one\n", "two\n")
