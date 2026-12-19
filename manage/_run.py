"""Starts the external tools the manage commands drive."""

import shutil
import subprocess
from collections.abc import Iterator, Mapping
from os import PathLike, fspath
from pathlib import Path
from typing import TypeAlias

import click

StrPath: TypeAlias = str | PathLike[str]

# NUL-terminated added, copied, modified, or renamed files in the index
STAGED_ARGS = ("git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")


def find_tool(name: str) -> str:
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
    return {key: value for key, value in environ.items() if key != "VIRTUAL_ENV"}


def _run(
    *args: StrPath,
    env: Mapping[str, str] | None,
    cwd: Path | None,
    capture_output: bool,
) -> subprocess.CompletedProcess[str]:
    """Runs ``args`` with its tool resolved on PATH, without a shell."""
    tool, *rest = [fspath(arg) for arg in args]

    return subprocess.run(  # noqa: S603
        [find_tool(tool), *rest],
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
        args: The tool and its arguments.

    Keyword Args:
        env: The tool's environment (default: this process').
        cwd: The folder to run in (default: the current directory).

    Returns:
        The tool's exit code.

    Raises:
        ClickException: When the tool isn't found.
    """
    return _run(*args, env=env, cwd=cwd, capture_output=False).returncode


def capture(*args: StrPath, cwd: Path | None = None) -> str:
    """
    Runs a tool and gets its standard output.

    Args:
        args: The tool and its arguments.

    Keyword Args:
        cwd: The folder to run in (default: the current directory).

    Returns:
        The tool's standard output.

    Raises:
        ClickException: When the tool isn't found.
        CalledProcessError: When the tool exits non-zero.
    """
    return _run(*args, env=None, cwd=cwd, capture_output=True).stdout


def _split_names(output: str) -> Iterator[str]:
    """Splits NUL-terminated (``-z``) file names, which git never quotes."""
    return filter(None, output.split("\0"))


def list_files(folder: Path) -> list[str]:
    """
    Lists the files git sees in ``folder``: tracked ones and untracked, unignored ones.

    Skips tracked files deleted from the working tree.

    Args:
        folder: The folder to list.

    Returns:
        The file paths, relative to ``folder``.

    Raises:
        ClickException: When git isn't found.
        CalledProcessError: When git fails (e.g., outside a repo).
    """
    args = ("git", "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    listed = dict.fromkeys(_split_names(capture(*args, cwd=folder)))
    return [name for name in listed if (folder / name).is_file()]


def gen_staged(folder: Path) -> Iterator[str]:
    """
    Generates git index files added, copied, modified, or renamed.

    Args:
        folder: A folder in the repo.

    Returns:
        The file paths, relative to the repo's root.

    Raises:
        ClickException: When git isn't found.
        CalledProcessError: When git fails (e.g., outside a repo).
    """
    return _split_names(capture(*STAGED_ARGS, cwd=folder))
