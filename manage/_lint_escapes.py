"""Keeps the casts kept past the ``typing.cast`` ban from growing."""

from functools import partial

import click
import msgspec

from ._files import read_path, write_files
from ._project import CheckResult, Project, decode, get_today
from ._ratchet import ratchet_ceiling
from ._run import capture_streams

_BAN = "TID251"

# ignore noqa comments since Ruff reports every kept cast however it's exempted
_RUFF_ARGS = (
    "--no-fix",
    "--no-fix-only",
    "--select",
    _BAN,
    "--ignore-noqa",
    "--exit-zero",
    "--output-format=json",
)

_PACKAGES = ("manage",)
_TABLE = "tool.pkutils.escapes"
_KEY = "casts"
_NOUN = "kept casts"


class _Diagnostic(msgspec.Struct):
    """
    The part of a Ruff JSON diagnostic the count reads.

    Attributes:
        code: The rule's code (``invalid-syntax`` for a file Ruff can't parse).
    """

    code: str | None = None


def _count_casts(output: str, errors: str = "") -> int:
    """
    Counts the casts in Ruff's output.

    Args:
        output: ``ruff check``'s JSON output.

    Keyword Args:
        errors: Its standard error, which holds the files and folders it couldn't read.

    Returns:
        The number of diagnostics for TID251 (the ``typing.cast`` ban's code).

    Raises:
        ClickException: When ``output`` isn't Ruff's JSON, Ruff couldn't parse a file,
            or ``errors`` isn't blank.

    Examples:
        >>> _count_casts('[{"code": "TID251"}, {"code": "TID251"}]')
        2
    """
    problem = f"ruff can't check every file, so it can't count {_NOUN}"

    if message := errors.strip():
        msg = f"{problem}:\n{message}"
        raise click.ClickException(msg)

    context = "ruff's output is malformed"
    diagnostics = decode(output.encode(), list[_Diagnostic], context=context)

    # Ruff skips casts in a file it can't parse, and reports the error instead
    if any(diagnostic.code != _BAN for diagnostic in diagnostics):
        msg = f"{problem} (run `manage lint` to see the errors)"
        raise click.ClickException(msg)

    return len(diagnostics)


def _find_casts(project: Project) -> tuple[str, str]:
    """Gets Ruff's output and errors for casts in the package and dev-task runner."""
    names = dict.fromkeys((project.package, *_PACKAGES))
    folders = [name for name in names if (project.root / name).is_dir()]
    ruff = partial(capture_streams, "ruff", "check", *_RUFF_ARGS, cwd=project.root)
    return ruff(*folders) if folders else ("[]", "")  # with no paths, check them all


def lint_escapes(project: Project) -> CheckResult:
    """
    Checks the kept casts in the package and dev-task runner against their ceiling.

    Lowers the ceiling in pyproject.toml when the count drops.

    Args:
        project: The project to check.

    Returns:
        The ratchet's report, and ``failed`` when the count exceeds the ceiling.

    Raises:
        ClickException: When Ruff couldn't read or parse every file, or printed any
            other warning. The ceiling stays as is.
    """
    casts = _count_casts(*_find_casts(project))
    source = read_path(project.pyproject, translate_newlines=False)
    ratchet = ratchet_ceiling(source, _KEY, casts, _NOUN, _TABLE, today=get_today())

    if ratchet.source is not None:
        write_files({project.pyproject: ratchet.source}, translate_newlines=False)

    return CheckResult((ratchet.message,), ratchet.exceeded)
