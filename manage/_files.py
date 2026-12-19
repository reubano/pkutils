"""Reads and writes files: besides ``clean``, the only place the manage commands do."""

from collections.abc import Mapping
from pathlib import Path
from typing import Literal, TypeAlias, overload

import click

# each file mapped to its source
FileContents: TypeAlias = Mapping[Path, str]


@overload
def read_path(
    path: Path,
    *,
    binary: Literal[False] = False,
    missing_ok: bool = False,
    translate_newlines: bool = True,
) -> str: ...
@overload
def read_path(
    path: Path, *, binary: Literal[True], missing_ok: bool = False
) -> bytes: ...
def read_path(
    path: Path,
    *,
    binary: bool = False,
    missing_ok: bool = False,
    translate_newlines: bool = True,
) -> str | bytes:
    r"""
    Reads a file as UTF-8 text, or as bytes.

    Args:
        path: The file.

    Keyword Args:
        binary: Read the file's bytes instead of its text.
        missing_ok: Read a missing file as empty instead of failing.
        translate_newlines: Translate line endings to ``\n``.

    Returns:
        The file's content.

    Raises:
        ClickException: When the file doesn't exist, unless ``missing_ok``.
    """
    try:
        if binary:
            content = path.read_bytes()
        else:
            newline = None if translate_newlines else ""

            with path.open(encoding="utf-8", newline=newline) as f:
                content = f.read()
    except FileNotFoundError as error:
        if not missing_ok:
            msg = f"{path} not found"
            raise click.ClickException(msg) from error

        content = b"" if binary else ""

    return content


def write_files(sources: FileContents, *, translate_newlines: bool = True) -> None:
    r"""
    Writes each file's content as UTF-8 and creates missing parent folders.

    Args:
        sources: Each file mapped to its new source.

    Keyword Args:
        translate_newlines: Translate ``\n`` to the platform's line ending.
    """
    newline = None if translate_newlines else ""

    for path, source in sources.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(source, encoding="utf-8", newline=newline)
