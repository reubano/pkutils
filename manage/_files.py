"""Reads and writes files: besides ``clean``, the only place the manage commands do."""

import os
import secrets
import shutil
import stat
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import TypeAlias

import click

FileContents: TypeAlias = Mapping[Path, str]  # each filepath mapped to its source

_DEFAULT_MODE = 0o666  # a new file's mode (rw-rw-rw-), never wider than its target's
_ENCODING = "utf-8"


def read_path(
    path: Path, *, missing_ok: bool = False, translate_newlines: bool = True
) -> str:
    r"""
    Reads a file as UTF-8 text.

    Args:
        path: The filepath.

    Keyword Args:
        missing_ok: Read a missing file as empty instead of failing.
        translate_newlines: Translate line endings to ``\n``.

    Returns:
        The file's text.

    Raises:
        ClickException: When the file isn't valid UTF-8, or when it doesn't exist,
            unless ``missing_ok``.
    """
    newline = None if translate_newlines else ""

    try:
        with path.open(encoding=_ENCODING, newline=newline) as f:
            text = f.read()
    except FileNotFoundError as error:
        if not missing_ok:
            msg = f"{path} not found"
            raise click.ClickException(msg) from error

        text = ""
    except UnicodeDecodeError as error:
        msg = f"{path} isn't valid UTF-8"
        raise click.ClickException(msg) from error

    return text


def read_bytes(path: Path) -> bytes:
    """
    Reads a file as bytes.

    Args:
        path: The filepath.

    Returns:
        The file's bytes.

    Raises:
        ClickException: When the file doesn't exist.
    """
    try:
        content = path.read_bytes()
    except FileNotFoundError as error:
        msg = f"{path} not found"
        raise click.ClickException(msg) from error

    return content


def copy_path(path: Path, folder: Path) -> Path:
    """
    Copies a file into a folder, under the same name.

    Args:
        path: The filepath.
        folder: The folder to copy it into.

    Returns:
        The file copy's path.

    Raises:
        ClickException: When the file doesn't exist.
    """
    copy = folder / path.name
    _ = copy.write_bytes(read_bytes(path))
    return copy


def _write_file(path: Path, source: str, *, newline: str | None) -> None:
    """Writes a temporary file beside ``path``'s real file, then swaps it in."""
    target = path.resolve()  # follow symlinks

    # don't reference target's name since it may already be the max length
    temp = target.with_name(f".{secrets.token_hex(8)}.tmp")
    mode = _DEFAULT_MODE

    with suppress(FileNotFoundError):
        mode = stat.S_IMODE(target.stat().st_mode)

    # a name collision fails here, before the cleanup could remove a file not ours
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)

    try:
        with os.fdopen(fd, "w", encoding=_ENCODING, newline=newline) as f:
            _ = f.write(source)

        with suppress(FileNotFoundError):
            shutil.copymode(target, temp)  # set the temp file's mode to the target's

        _ = temp.replace(target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def write_files(sources: FileContents, *, translate_newlines: bool = True) -> None:
    r"""
    Writes each file's content as UTF-8 and creates missing parent folders.

    Writes all or nothing, follows symlinks, but splits hard-linked files.

    Args:
        sources: Each path mapped to its new source.

    Keyword Args:
        translate_newlines: Translate ``\n`` to the platform's line ending.
    """
    newline = None if translate_newlines else ""

    for path, source in sources.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_file(path, source, newline=newline)
