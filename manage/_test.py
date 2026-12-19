"""Runs the test suite under pytest or tox, and optionally ratchets coverage."""

import os
import sys
import tempfile
import tomllib
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Annotated

import click
import msgspec

from ._files import read_bytes, read_path, write_files
from ._project import (
    PYPROJECT_NAME,
    decode,
    get_table,
    get_today,
    load_project,
    map_to,
)
from ._ratchet import ratchet_ceiling
from ._run import run, strip_venv

_COV_OPTIONS = ("--cov", "--cov-branch", "--cov-report=term-missing")
_RATCHET_TABLE = "tool.pkutils.coverage"
_RATCHET_KEY = "uncovered"
_RATCHET_NOUN = "uncovered lines and branches"
_SOURCE_TABLE = "tool.coverage.run"


def _gen_pytest_args(
    *paths: str,
    stop: bool = False,
    failed: bool = False,
    cov: bool = False,
    quiet: bool = False,
) -> Iterator[str]:
    """
    Builds the test command's pytest arguments.

    Args:
        paths: Paths to the test files or folders (default: pytest's testpaths).

    Keyword Args:
        stop: Whether to stop at the first failure.
        failed: Whether to rerun only the last failures.
        cov: Whether to measure line and branch coverage.
        quiet: Whether to suppress per-test output.

    Yields:
        Each argument that follows ``python -m pytest``.

    Examples:
        >>> list(_gen_pytest_args("tests", stop=True, quiet=True))
        ['tests', '-x', '-q']
        >>> list(_gen_pytest_args(cov=True))
        ['--cov', '--cov-branch', '--cov-report=term-missing']
    """
    yield from paths

    if stop:
        yield "-x"

    if failed:
        yield "--lf"

    if cov:
        yield from _COV_OPTIONS

    if quiet:
        yield "-q"


def _gen_tox_args(
    envs: Iterable[str] | None, *args: str, parallel: bool = False, quiet: bool = False
) -> Iterator[str]:
    """
    Builds the tox arguments that run the test envs.

    Args:
        envs: The envs to run (default: every env labelled ``test``).
        args: The arguments to pass on to each env's pytest.

    Keyword Args:
        parallel: Whether to run the envs in parallel.
        quiet: Whether to make tox quiet.

    Yields:
        Each argument that follows ``tox``.

    Examples:
        >>> list(_gen_tox_args(None, parallel=True))
        ['-m', 'test', '-p', 'auto']
        >>> list(_gen_tox_args(["py38", "py313"], "tests", "-x"))
        ['-e', 'py38,py313', '--', 'tests', '-x']
    """
    if quiet:
        yield "-q"

    if envs is not None and (selected := ",".join(envs)):
        yield from ("-e", selected)
    else:
        yield from ("-m", "test")

    if parallel:
        yield from ("-p", "auto")

    if args:
        yield from chain(["--"], args)


class _CoverageTotals(msgspec.Struct):
    """
    The part of a ``coverage json`` report's totals the ratchet reads.

    Attributes:
        missing_lines: The statements no test ran.
        missing_branches: The branches no test took.
    """

    missing_lines: int
    missing_branches: int


class _CoverageReport(msgspec.Struct):
    """
    The part of a ``coverage json`` report the ratchet reads.

    Attributes:
        totals: The whole run's totals.
        files: Measured files' details, keyed by path.
    """

    totals: _CoverageTotals
    files: dict[str, object]


class _CoverageRun(msgspec.Struct):
    """
    The part of ``[tool.coverage.run]`` the ratchet reads.

    Attributes:
        source: The folders coverage measures.
    """

    source: Annotated[list[str], msgspec.Meta(min_length=1)]


def _decode_report(source: bytes) -> _CoverageReport:
    """Decodes a ``coverage json`` report."""
    context = "The coverage report lacks missed line and branch totals, or its files"
    return decode(source, _CoverageReport, context=context)


def _get_uncovered(source: bytes) -> int:
    """
    Counts the missed lines and branches from a ``coverage json`` report.

    Args:
        source: The report's JSON.

    Returns:
        The missed line and branch count.

    Raises:
        ClickException: When the report lacks its files or a coverage total.

    Examples:
        >>> totals = b'{"missing_lines": 3, "missing_branches": 2}'
        >>> _get_uncovered(b'{"files": {}, "totals": %b}' % totals)
        5
    """
    totals = _decode_report(source).totals
    return totals.missing_lines + totals.missing_branches


def _get_measured_paths(source: bytes, root: Path) -> set[Path]:
    """Gets each ``coverage json`` report file's real path."""
    return {(root / path).resolve() for path in _decode_report(source).files}


def _get_source_names(source: str) -> list[str]:
    r"""
    Gets the folders that coverage is configured to measure.

    Args:
        source: pyproject.toml contents.

    Returns:
        The folders, as written.

    Raises:
        ClickException: When ``[tool.coverage.run].source`` isn't a list of at least
            one string.

    Examples:
        >>> _get_source_names('[tool.coverage.run]\nsource = ["pkg", "tools"]\n')
        ['pkg', 'tools']
    """
    table = get_table(tomllib.loads(source), *_SOURCE_TABLE.split("."))

    try:
        names = msgspec.convert(table, _CoverageRun).source
    except msgspec.ValidationError as error:
        msg = f"[{_SOURCE_TABLE}].source in {PYPROJECT_NAME} must list the folders "
        raise click.ClickException(msg + "to measure") from error

    return names


def _get_python_paths(root: Path, folder: str) -> set[Path]:
    """Gets ``folder``'s real Python filepaths."""
    return {path.resolve() for path in (root / folder).rglob("*.py") if path.is_file()}


def _get_unmeasured_paths(measured: Iterable[Path], *paths: Path) -> list[Path]:
    """
    Gets the source filepaths a coverage report leaves out.

    Args:
        measured: The report's filepaths.
        paths: The source filepaths.

    Returns:
        Sorted missing paths.

    Examples:
        >>> paths = [Path("pkg/a.py"), Path("pkg/b.py")]
        >>> [path.name for path in _get_unmeasured_paths([Path("pkg/a.py")], *paths)]
        ['b.py']
    """
    return sorted(set(paths).difference(measured))


def _check_source_paths(
    root: Path, sources: Mapping[str, Collection[Path]], measured: Iterable[Path]
) -> None:
    """
    Checks that a coverage report includes every source file path.

    Args:
        root: The folder that reported paths are relative to.
        sources: Each configured source folder mapped to its Python filepaths.
        measured: The report's filepaths.

    Raises:
        ClickException: When a source has no Python files, or the report lacks one.
    """
    if empty := ", ".join(name for name, paths in sources.items() if not paths):
        msg = (
            f"[{_SOURCE_TABLE}].source in {PYPROJECT_NAME} must list folders that hold "
            f"Python files, unlike: {empty}"
        )
        raise click.ClickException(msg)

    unmeasured = _get_unmeasured_paths(measured, *chain.from_iterable(sources.values()))

    if names := ", ".join(os.path.relpath(path, root) for path in unmeasured):
        msg = (
            f"The coverage report lacks these source files: {names}\n"
            "Add any missing __init__.py, or move files left out on purpose elsewhere."
        )
        raise click.ClickException(msg)


def _run_tox(*args: str) -> int:
    """Runs tox outside the active virtualenv so tox builds its own envs."""
    return run("tox", *args, env=strip_venv(os.environ))


def _run_ratchet(
    root: Path,
    pyproject: Path,
    *args: str,
    report: Callable[[str], None],
    report_error: Callable[[str], None],
) -> int:
    """
    Runs the full suite with a JSON coverage report, then ratchets its count.

    Args:
        root: The project root.
        pyproject: Path to pyproject.toml.
        args: The pytest arguments.

    Keyword Args:
        report: Shows the outcome when the ceiling is held or lowered.
        report_error: Shows the outcome when the count exceeds the ceiling.

    Returns:
        pytest's exit code when it fails, else whether the count exceeds the ceiling.

    Raises:
        ClickException: When the report or a setting is malformed, or the report lacks a
            source file (which would under-report the count).
    """
    with tempfile.TemporaryDirectory() as folder:
        cov_json = Path(folder) / "coverage.json"
        cov_opt = f"--cov-report=json:{cov_json}"
        code = run(sys.executable, "-m", "pytest", *args, cov_opt, cwd=root)

        # If pytest fails to write coverage.json, skip the ratchet and return pytest's
        # exit code
        coverage = None if code else read_bytes(cov_json)

    if coverage is None:
        result = code
    else:
        source = read_path(pyproject, translate_newlines=False)
        names = _get_source_names(source)
        sources = map_to(partial(_get_python_paths, root), names)
        _check_source_paths(root, sources, _get_measured_paths(coverage, root))
        ceiling = (_RATCHET_KEY, _get_uncovered(coverage), _RATCHET_NOUN)
        ratchet = ratchet_ceiling(source, *ceiling, _RATCHET_TABLE, today=get_today())

        if ratchet.source is not None:
            write_files({pyproject: ratchet.source}, translate_newlines=False)

        (report_error if ratchet.exceeded else report)(ratchet.message)
        result = int(ratchet.exceeded)

    return result


@click.command(name="test")
@click.argument("paths", nargs=-1)
@click.option("-x", "--stop", is_flag=True, help="Stop at the first failure.")
@click.option("-f", "--failed", is_flag=True, help="Rerun only the last failures.")
@click.option("-c", "--cov", is_flag=True, help="Report line and branch coverage.")
@click.option(
    "-R",
    "--ratchet",
    is_flag=True,
    help="Fail when uncovered lines and branches exceed their ceiling; lower it.",
)
@click.option("-t", "--tox", is_flag=True, help="Run every tox test env.")
@click.option(
    "-e",
    "--tox-env",
    "tox_envs",
    multiple=True,
    metavar="NAME",
    help="Run this tox env instead (repeatable; implies --tox).",
)
@click.option("-p", "--parallel", is_flag=True, help="Run the tox envs in parallel.")
@click.option("-q", "--quiet", is_flag=True, help="Suppress per-test output.")
@click.pass_context
# click passes each option as its own keyword argument
def _test_command(  # noqa: PLR0913
    ctx: click.Context,
    paths: tuple[str, ...],
    *,
    stop: bool,
    failed: bool,
    cov: bool,
    ratchet: bool,
    tox: bool,
    tox_envs: tuple[str, ...],
    parallel: bool,
    quiet: bool,
) -> None:
    """Runs the tests under pytest, or the tox test envs."""
    use_tox = tox or bool(tox_envs)

    if ratchet and (paths or failed or use_tox):
        msg = "--ratchet measures the whole suite under pytest; drop PATHS, "
        raise click.UsageError(msg + "--failed, --tox, and --tox-env")

    if use_tox and cov:
        # the tox test envs install only the test group, which lacks pytest-cov
        msg = "--cov runs under pytest only; drop --tox and --tox-env"
        raise click.UsageError(msg)

    if parallel and not use_tox:
        msg = "--parallel runs tox envs; add --tox or --tox-env"
        raise click.UsageError(msg)

    if use_tox:
        posargs = _gen_pytest_args(*paths, stop=stop, failed=failed)
        tox_args = _gen_tox_args(tox_envs, *posargs, parallel=parallel, quiet=quiet)
        code = _run_tox(*tox_args)
    else:
        project = load_project()
        options = {"stop": stop, "failed": failed, "quiet": quiet}
        args = _gen_pytest_args(*paths, cov=cov or ratchet, **options)

        if ratchet:
            root, pyproject = project.root, project.pyproject
            report_error = partial(click.echo, err=True)
            rargs = (root, pyproject)
            code = _run_ratchet(
                *rargs, *args, report=click.echo, report_error=report_error
            )
        else:
            # pytest falls back to its testpaths only when run from the project root
            cwd = None if paths else project.root
            code = run(sys.executable, "-m", "pytest", *args, cwd=cwd)

    ctx.exit(code)


TEST_COMMAND = _test_command
