"""Starts the external tools the manage commands drive."""

import shutil
import subprocess
import typing
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from os import PathLike, fsdecode, fspath
from pathlib import Path
from typing import TypeAlias

import click

StrPath: TypeAlias = str | PathLike[str]

# NUL-terminated added, copied, modified, or renamed files in the index
_STAGED_ARGS = ("git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
_NUL_FLAG = "-z"
VENV_VAR = "VIRTUAL_ENV"


def _find_tool(name: str) -> str:
    """
    Finds the executable ``name`` on PATH.

    Args:
        name: The tool's name (or a path to it).

    Returns:
        The tool's full path.

    Raises:
        ClickException: When the tool isn't found.
    """
    if path := shutil.which(name):
        result = path
    else:
        msg = f"{name} not found"
        raise click.ClickException(msg)

    return result


def strip_venv(environ: Mapping[str, str]) -> dict[str, str]:
    """
    Copies an environment without its ``VIRTUAL_ENV``.

    uv then acts on the project's own environment rather than whichever one the caller
    activated. tox builds its own.

    Args:
        environ: The environment to copy (usually ``os.environ``).

    Returns:
        The copy.

    Examples:
        >>> strip_venv({"PATH": "/bin", "VIRTUAL_ENV": "/venvs/other"})
        {'PATH': '/bin'}
    """
    return {key: value for key, value in environ.items() if key != VENV_VAR}


def _get_command(*args: StrPath) -> list[str]:
    """Resolves the tool in ``args`` on PATH."""
    return [_find_tool(fspath(args[0])), *(fspath(arg) for arg in args[1:])]


def _run(
    *args: StrPath,
    env: Mapping[str, str] | None,
    cwd: Path | None,
    capture_output: bool,
) -> subprocess.CompletedProcess[str]:
    """Runs ``args`` with its tool resolved on PATH, without a shell."""
    return subprocess.run(  # noqa: S603
        _get_command(*args),
        env=env,
        cwd=cwd,
        check=capture_output,
        text=True,
        capture_output=capture_output,
    )


def run(
    *args: StrPath, env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> int:
    """
    Runs a tool and streams its output to the terminal.

    Args:
        args: The tool and its arguments. Put ``--`` before any filename that may start
            with ``-``, so that the tool doesn't read it as an option.

    Keyword Args:
        env: The tool's environment (default: this process').
        cwd: The folder to run in (default: the current directory).

    Returns:
        The tool's exit code.

    Raises:
        ClickException: When the tool isn't found.
    """
    return _run(*args, env=env, cwd=cwd, capture_output=False).returncode


def _capture_raw(
    decode: Callable[[bytes], str], *args: StrPath, cwd: Path | None
) -> str:
    """Calls a tool and decodes its output without translating ``args`` line breaks."""
    command = _get_command(*args)
    raw = subprocess.run(command, cwd=cwd, check=False, capture_output=True)  # noqa: S603
    output = decode(raw.stdout)

    if code := raw.returncode:
        errors = fsdecode(raw.stderr)
        raise subprocess.CalledProcessError(code, command, output, errors)

    return output


def capture_utf8(*args: StrPath, cwd: Path | None = None) -> str:
    """
    Runs a tool and gets its standard output as UTF-8.

    Replaces bytes that aren't valid UTF-8 with U+FFFD, and keeps line breaks as is.

    Args:
        args: The tool and its arguments. Put ``--`` before any filename that may start
            with ``-``, so that the tool doesn't read it as an option.

    Keyword Args:
        cwd: The folder to run in (default: the current directory).

    Returns:
        The tool's standard output.

    Raises:
        ClickException: When the tool isn't found.
        CalledProcessError: When the tool exits non-zero.
    """
    decode = partial(str, encoding="utf-8", errors="replace")
    return _capture_raw(decode, *args, cwd=cwd)


def capture(*args: StrPath, cwd: Path | None = None) -> str:
    r"""
    Runs a tool and gets its standard output.

    Converts line breaks to ``\n``, except in NUL-terminated (``-z``) output, whose
    paths can hold them.

    Args:
        args: The tool and its arguments. Put ``--`` before any filename that may start
            with ``-``, so that the tool doesn't read it as an option.

    Keyword Args:
        cwd: The folder to run in (default: the current directory).

    Returns:
        The tool's standard output.

    Raises:
        ClickException: When the tool isn't found.
        CalledProcessError: When the tool exits non-zero.
    """
    if _NUL_FLAG in args:
        output = _capture_raw(fsdecode, *args, cwd=cwd)
    else:
        output = _run(*args, env=None, cwd=cwd, capture_output=True).stdout

    return output


def capture_streams(*args: StrPath, cwd: Path | None = None) -> tuple[str, str]:
    """
    Runs a tool and gets its standard output and standard error.

    Args:
        args: The tool and its arguments. Put ``--`` before any filename that may start
            with ``-``, so that the tool doesn't read it as an option.

    Keyword Args:
        cwd: The folder to run in (default: the current directory).

    Returns:
        The tool's standard output and standard error.

    Raises:
        ClickException: When the tool isn't found.
        CalledProcessError: When the tool exits non-zero.
    """
    process = _run(*args, env=None, cwd=cwd, capture_output=True)
    return process.stdout, process.stderr


def get_output(error: subprocess.CalledProcessError, *, stderr: bool = False) -> str:
    """
    Gets a failed tool's output, or an empty string if it has none.

    Args:
        error: The tool's failure.

    Keyword Args:
        stderr: Get its standard error instead of its standard output.

    Returns:
        The output.

    Examples:
        >>> error = subprocess.CalledProcessError(1, "gh", stderr="not found")
        >>> get_output(error, stderr=True)
        'not found'
        >>> get_output(error)
        ''
    """
    output = typing.cast("object", error.stderr if stderr else error.stdout)  # noqa: TID251
    return output if isinstance(output, str) else ""


def _split_paths(output: str) -> Iterator[str]:
    """Splits NUL-terminated (``-z``) paths, which git never quotes."""
    return filter(None, output.split("\0"))


def _gen_listed(folder: Path) -> Iterator[str]:
    """Generates ``folder``'s unignored paths (tracked and untracked)."""
    args = ("git", "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    yield from dict.fromkeys(_split_paths(capture(*args, cwd=folder)))


def gen_git_paths(folder: Path) -> Iterator[str]:
    """
    Generates the unignored files git sees in ``folder`` (tracked and untracked).

    Skips tracked files deleted from the working tree, symlinks, and files behind one.

    Args:
        folder: The folder to scan.

    Yields:
        Filepaths relative to ``folder``.

    Raises:
        ClickException: On the first item, when git isn't found.
        CalledProcessError: On the first item, when git fails (e.g., outside a repo).
    """
    root = folder.resolve()

    for path in _gen_listed(folder):
        full = root / path

        if full.is_file() and full.resolve() == full:
            yield path


def gen_staged_paths(folder: Path) -> Iterator[str]:
    """
    Generates paths to the files added, copied, modified, or renamed in git's index.

    Args:
        folder: A folder in the repo.

    Returns:
        The filepaths, relative to the repo's root.

    Raises:
        ClickException: When git isn't found.
        CalledProcessError: When git fails (e.g., outside a repo).
    """
    return _split_paths(capture(*_STAGED_ARGS, cwd=folder))
