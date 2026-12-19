"""Runs the test suite under pytest or tox, and optionally ratchets coverage."""

import os
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from functools import partial
from itertools import chain
from pathlib import Path

import click
import msgspec

from ._files import read_path, write_files
from ._project import get_today, load_project
from ._ratchet import ratchet_ceiling
from ._run import run, strip_venv

COV_OPTIONS = ("--cov", "--cov-branch", "--cov-report=term-missing")
RATCHET_TABLE = "tool.pkutils.coverage"
RATCHET_KEY = "uncovered"
RATCHET_NOUN = "uncovered lines and branches"


def gen_pytest_args(
    *paths: str,
    stop: bool = False,
    failed: bool = False,
    cov: bool = False,
    quiet: bool = False,
) -> Iterator[str]:
    """
    Builds the test command's pytest arguments.

    Args:
        paths: The test paths (default: pytest's configured testpaths).

    Keyword Args:
        stop: Whether to stop at the first failure.
        failed: Whether to rerun only the last failures.
        cov: Whether to measure line and branch coverage.
        quiet: Whether to suppress per-test output.

    Yields:
        Each argument that follows ``python -m pytest``.

    Examples:
        >>> list(gen_pytest_args("tests", stop=True, quiet=True))
        ['tests', '-x', '-q']
        >>> list(gen_pytest_args(cov=True))
        ['--cov', '--cov-branch', '--cov-report=term-missing']
    """
    yield from paths

    if stop:
        yield "-x"

    if failed:
        yield "--lf"

    if cov:
        yield from COV_OPTIONS

    if quiet:
        yield "-q"


def gen_tox_args(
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
        >>> list(gen_tox_args(None, parallel=True))
        ['-m', 'test', '-p', 'auto']
        >>> list(gen_tox_args(["py38", "py313"], "tests", "-x"))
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


class CoverageTotals(msgspec.Struct):
    """
    The part of a ``coverage json`` report's totals the ratchet reads.

    Attributes:
        missing_lines: The statements no test ran.
        missing_branches: The branches no test took.
    """

    missing_lines: int
    missing_branches: int


class CoverageReport(msgspec.Struct):
    """
    The part of a ``coverage json`` report the ratchet reads.

    Attributes:
        totals: The whole run's totals.
    """

    totals: CoverageTotals


def get_uncovered(source: bytes) -> int:
    """
    Counts the missed lines and branches from a ``coverage json`` report.

    Args:
        source: The report's JSON.

    Returns:
        The missed line and branch count.

    Raises:
        ClickException: When the report lacks either integer total.

    Examples:
        >>> get_uncovered(b'{"totals": {"missing_lines": 3, "missing_branches": 2}}')
        5
    """
    try:
        totals = msgspec.json.decode(source, type=CoverageReport).totals
    except msgspec.DecodeError as error:
        msg = f"The coverage report lacks missed line and branch totals: {error}"
        raise click.ClickException(msg) from error

    return totals.missing_lines + totals.missing_branches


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
    """Runs the full suite with a JSON coverage report, then ratchets its count."""
    with tempfile.TemporaryDirectory() as folder:
        cov_json = Path(folder) / "coverage.json"
        cov_opt = f"--cov-report=json:{cov_json}"
        code = run(sys.executable, "-m", "pytest", *args, cov_opt, cwd=root)

        # If pytest fails to write coverage.json, skip the ratchet and return pytest's
        # exit code
        uncovered = None if code else get_uncovered(read_path(cov_json, binary=True))

    if uncovered is None:
        result = code
    else:
        ceiling = (RATCHET_KEY, uncovered, RATCHET_NOUN)
        source = read_path(pyproject, translate_newlines=False)
        ratchet = ratchet_ceiling(source, *ceiling, RATCHET_TABLE, today=get_today())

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
        raise click.UsageError(msg + "--failed, --tox and --tox-env")

    if use_tox and cov:
        # the tox test envs install only the test group, which lacks pytest-cov
        msg = "--cov runs under pytest only; drop --tox and --tox-env"
        raise click.UsageError(msg)

    if parallel and not use_tox:
        msg = "--parallel runs tox envs; add --tox or --tox-env"
        raise click.UsageError(msg)

    if use_tox:
        posargs = gen_pytest_args(*paths, stop=stop, failed=failed)
        tox_args = gen_tox_args(tox_envs, *posargs, parallel=parallel, quiet=quiet)
        code = _run_tox(*tox_args)
    else:
        project = load_project()
        options = {"stop": stop, "failed": failed, "quiet": quiet}
        args = gen_pytest_args(*paths, cov=cov or ratchet, **options)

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
