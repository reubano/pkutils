"""Lints and formats the project with ruff, docutils, docstrfmt, yamlfmt, and more."""

import json
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import partial
from itertools import chain, islice, starmap, zip_longest
from os import fsdecode, fsencode, fspath
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from traceback import format_exc
from typing import NamedTuple, TypeAlias, TypeVar

import click
import msgspec

from ._docstyle import PY_PATTERNS, lint_docstrings
from ._lint_bounds import lint_bounds
from ._lint_deps import lint_deps
from ._lint_escapes import lint_escapes
from ._lint_names import lint_names
from ._lint_rst import RST_PATTERNS, gen_rst_paths, lint_rst
from ._lint_spacing import fix_spacing, lint_spacing
from ._project import (
    CheckResult,
    Project,
    decode,
    filter_paths,
    gen_lint_paths,
    load_project,
)
from ._run import (
    StrPath,
    capture,
    capture_utf8,
    gen_staged_paths,
    get_output,
    run,
)

_T = TypeVar("_T")
_Check: TypeAlias = tuple[str, Callable[[], int | CheckResult]]

_SELECTOR_MAP: dict[str, tuple[str, ...]] = {
    "ruff": ("ruff_lint_rules", "ruff_lint_layout"),
    "rst": ("rst_lint", "docstr_lint"),
    "yaml": ("yaml_lint",),
    "docstrings": ("docstyle",),
    "spacing": ("spacing",),
    "names": ("names",),
    "deps": ("deps",),
    "escapes": ("escapes",),
    "actions": ("action_lint", "zizmor"),
    "check_types": ("check_types",),
    "verify_types": ("verify_types",),
    "bounds": ("bounds",),
}

_DEFAULT_SELECTOR_GRPS = frozenset({"ruff"})
_OFFLINE_SELECTOR_GRPS = frozenset(_SELECTOR_MAP) - {"bounds"}

_DEF_SELECTORS = frozenset(
    chain.from_iterable(map(_SELECTOR_MAP.__getitem__, _DEFAULT_SELECTOR_GRPS))
)

_YAML_PATTERNS = ("*.yml", "*.yaml")
_GLOB_CHARS = re.compile(r"[*?\[{}\\]")
_INLINE_ONLY_CHARS = re.compile(r"[\n\r\udc80-\udcff]")
_MAX_BATCH_PATHS = 100
_DELETE_CHAR = "\x7f"
_TOML_DELETE_CHAR = r"\u007f"
_END_OF_OPTIONS = "--"
_REPORT_ARGS = ("--output-format", "json")
_EMPTY_REPORT = "[]"
_UNDECODABLE_CHAR = "\N{REPLACEMENT CHARACTER}"
_CHECK_ONLY_ARGS = ("check", "--no-fix", "--no-fix-only")
_CHECK_FIX_ARGS = ("check", "--fix")
_FORMAT_CHECK_ARGS = ("format", "--check")
_FORMAT_FIX_ARGS = ("format",)
_CHECK_REPORT_ARGS = (*_CHECK_ONLY_ARGS, *_REPORT_ARGS)
_FORMAT_REPORT_ARGS = (*_FORMAT_CHECK_ARGS, *_REPORT_ARGS)
_EXPORT_ARGS = ("git", "checkout-index", "--all")

# The staged tree copy settings
_DOCSTRFMT_ARGS = (
    "docstrfmt",
    "--pyproject-config",
    "pyproject.toml",
    "--ignore-cache",
)

_WHERE_HELP = "A file or folder to check (repeatable; default: the project root)"

_WHERE_OPTION = click.option(
    "-w",
    "--where",
    help=_WHERE_HELP,
    multiple=True,
    type=click.Path(exists=True, resolve_path=True, path_type=Path),
)


class _Output(NamedTuple):
    """
    A line for the check commands to show.

    Attributes:
        text: The line.
        err: Whether it goes to stderr.
        failed: Whether it's a failed check's summary.
    """

    text: str
    err: bool = False
    failed: bool = False


class _Finding(msgspec.Struct):
    """
    A ruff JSON report's finding.

    Attributes:
        filename: The full path to the finding's file, if any.
    """

    filename: str | None


def _to_result(outcome: int | CheckResult) -> CheckResult:
    """Turns a tool's outcome into a check result."""
    return CheckResult(failed=bool(outcome)) if isinstance(outcome, int) else outcome


def _gen_results(*checks: _Check) -> Iterator[tuple[str, CheckResult, str | None]]:
    """
    Runs ``checks`` and counts one that raises an ``Exception`` as failed.

    ``KeyboardInterrupt`` and ``SystemExit`` still stop the run.
    """
    for name, check in checks:
        message: str | None = None

        try:
            result = _to_result(check())
        except click.ClickException as error:
            message, result = error.format_message(), CheckResult(failed=True)
        except CalledProcessError as error:
            # a helper tool the check runs failed (e.g., `git ls-files` outside a repo)
            message = str(error)

            if stderr := get_output(error, stderr=True).strip():
                message += f" {stderr}"

            result = CheckResult(failed=True)
        except OSError as error:
            message, result = str(error), CheckResult(failed=True)
        except Exception:  # noqa: BLE001
            message, result = format_exc().rstrip(), CheckResult(failed=True)

        yield (name, result, message)


def _run_checks(*checks: _Check) -> Iterator[_Output]:
    """
    Runs checks and creates a one-line summary of each.

    A check that fails or raises an ``Exception`` doesn't stop the rest. Outputs full
    traceback for unexpected exceptions.

    Args:
        checks: The checks to run.

    Yields:
        Each check's output lines as it runs, then every check's summary.

    Examples:
        >>> checks = (("good", lambda: 0), ("bad", lambda: CheckResult(("x",), True)))
        >>> for output in _run_checks(*checks):
        ...     print(output.text)
        x
        good: passed
        bad: failed
    """
    summaries: list[_Output] = []

    for name, result, message in _gen_results(*checks):
        yield from map(_Output, result.lines)

        if message is not None:
            yield _Output(f"{name}: {message}", err=True)

        status = "failed" if result.failed else "passed"
        summaries.append(_Output(f"{name}: {status}", failed=result.failed))

    yield from summaries


def _gen_targets(*where: StrPath) -> Iterator[Path]:
    """Gets a tool run's path arguments."""
    return map(Path, where or (".",))


def _escape_glob(path: Path, *, children_only: bool = False) -> str:
    """
    Escapes ``path`` into a quoted TOML glob that matches only that path.

    Args:
        path: The path to escape.

    Keyword Args:
        children_only: Match everything inside ``path`` instead of ``path`` itself.

    Returns:
        The glob pattern.

    Raises:
        ClickException: When ``path`` isn't valid UTF-8, since no glob matches only it.

    Examples:
        >>> _escape_glob(Path("docs/a[1].py"))
        '"docs/a[[]1].py"'
        >>> _escape_glob(Path("docs/a[1].py"), children_only=True)
        '"docs/a[[]1].py/*"'
    """
    try:
        # Python may use another encoding, but ruff uses UTF-8
        text = fsencode(path.as_posix()).decode()
    except UnicodeDecodeError as error:
        msg = f"can't run ruff on {fspath(path)!a} because its path isn't valid UTF-8"
        raise click.ClickException(msg) from error

    pattern = _GLOB_CHARS.sub(r"[\g<0>]", text) + ("/*" if children_only else "")
    quoted = json.dumps(pattern, ensure_ascii=False)
    return fsdecode(quoted.replace(_DELETE_CHAR, _TOML_DELETE_CHAR).encode())


def _get_ruff_report(root: Path, *paths: Path, use_formatter: bool = False) -> str:
    """
    Gets a read-only ruff run's JSON report.

    Args:
        root: Folder to perform the dry run in.
        paths: Paths to the files or folders to check.

    Keyword Args:
        use_formatter: Run ``ruff format`` instead of ``ruff check``.

    Returns:
        The report.

    Raises:
        ClickException: When ruff isn't found.
        CalledProcessError: When ruff fails without a report.
    """
    args = _FORMAT_REPORT_ARGS if use_formatter else _CHECK_REPORT_ARGS

    try:
        report = capture_utf8("ruff", *args, _END_OF_OPTIONS, *paths, cwd=root)
    except CalledProcessError as error:
        # findings and syntax errors also exit nonzero, but come with a report
        if not (report := get_output(error)):
            raise

    return report or _EMPTY_REPORT


def _gen_ruff_reported_paths(root: Path, report: str) -> Iterator[Path]:
    """Locates files in a ruff JSON ``report`` and raises for one it can't identify."""
    context = "ruff's dry run gave an unreadable report"
    findings = decode(report, list[_Finding], context=context)
    paths = (finding.filename for finding in findings)

    for reported in dict.fromkeys(filter(None, paths)):
        if _UNDECODABLE_CHAR in reported:
            msg = "can't identify {0!a} from ruff's report because it contains U+FFFD"
            raise click.ClickException(msg.format(reported))

        # ruff uses UTF-8, but Python may use another encoding
        path = root / fsdecode(reported.encode())

        if not (path.is_symlink() or path.is_file()):
            msg = f"ruff reported a path that doesn't exist: {reported!a}"
            raise click.ClickException(msg)

        yield path


def _gen_ruff_excludes(*paths: Path, children_only: bool = False) -> Iterator[str]:
    """Generates the ruff arguments that exclude ``paths`` or only their children."""
    # set through --config, since the --extend-exclude flag splits paths on commas
    for path in paths:
        glob = _escape_glob(path, children_only=children_only)
        yield from ("--config", f"extend-exclude = [{glob}]")


def _run_ruff_with_file(
    root: Path,
    args: Iterable[str],
    *paths: Path,
    flags: Iterable[str],
    listed: Iterable[Path],
) -> int:
    """
    Runs ruff and writes ``flags`` and ``listed`` to a file for ruff to read.

    The file can hold more arguments than the command line allows. ruff reads one per
    line as UTF-8. Lines can't contain line breaks or undecodable bytes.

    Args:
        root: Folder to run in.
        args: The subcommand (``"check"`` or ``"format"``) and its flags.
        paths: Paths to the files or folders to pass on the command line.

    Keyword Args:
        flags: Flags to write to the file.
        listed: Paths to write to the file.

    Returns:
        ruff's exit code.
    """
    lines = chain(flags, [_END_OF_OPTIONS], map(fspath, listed))

    with TemporaryDirectory() as temp:
        arguments = Path(temp, "arguments")
        _ = arguments.write_bytes(fsencode("\n".join(lines)))
        return run("ruff", *args, f"@{arguments}", *paths, cwd=root)


def _gen_batches(paths: Iterable[_T]) -> Iterator[tuple[_T, ...]]:
    """Splits ``paths`` into groups that each fit on a command line."""
    remaining = iter(paths)

    # switch to itertools.batched once Python 3.12 is the floor
    while batch := tuple(islice(remaining, _MAX_BATCH_PATHS)):
        yield batch


def _run_ruff_on_paths(
    root: Path,
    paths: Iterable[Path],
    *args: str,
    excludes: Iterable[str] | None = None,
) -> int:
    """
    Runs ruff on ``paths``.

    Passes paths with line breaks or undecodable bytes through the command line, at most
    ``_MAX_BATCH_PATHS`` per run. Passes the rest through a file, all in the first run.
    Starts every run, even after one fails.

    Args:
        root: Folder to run in.
        paths: Paths to the files or folders to run on.
        args: The subcommand (``"check"`` or ``"format"``) and its flags.

    Keyword Args:
        excludes: The exclusion arguments to pass to every run. ``None`` means each
            path is a file, and skips any that a folder has replaced.

    Returns:
        The highest exit code, or a negative one if a signal ended a run and no other
        run failed.

    Raises:
        ClickException: Before the first run, when ``excludes`` is ``None`` and a path
            isn't valid UTF-8.
    """
    shared = None if excludes is None else tuple(excludes)
    inline: list[Path] = []
    listed: list[Path] = []
    runs: list[tuple[tuple[Path, ...], tuple[str, ...], Iterable[Path]]] = []
    run_ruff = partial(_run_ruff_with_file, root, args)

    for path in paths:
        # ruff uses UTF-8, but Python may use another encoding
        text = fsencode(path).decode(errors="surrogateescape")
        is_inline = _INLINE_ONLY_CHARS.search(text)
        (inline if is_inline else listed).append(path)

    rests = [listed] if listed else []

    for batch, rest in zip_longest(_gen_batches(inline), rests, fillvalue=()):
        excluded = _gen_ruff_excludes(*batch, *rest, children_only=True)
        flags = tuple(excluded) if shared is None else shared
        runs.append((batch, flags, rest))

    codes = [run_ruff(*batch, flags=flags, listed=rest) for batch, flags, rest in runs]
    return max(codes, default=0) or min(codes, default=0)


def _run_ruff(
    root: Path, *paths: Path, fix: bool = False, use_formatter: bool = False
) -> int:
    """
    Runs ruff on ``paths`` without writing through symlinks in their folders.

    By default, reports findings and changes no file, regardless of the project's ruff
    settings. With ``fix``, a dry run reports the files that need attention, and then
    ruff gets those files, never a folder. When there are none, prints ruff's totals on
    ``paths`` instead.

    Always uses a file in ``paths`` as is, even when it's a symlink. Also follows a
    reported file that a symlink replaces before ruff opens it. Skips one that a folder
    replaces.

    When many paths contain line breaks or undecodable bytes, ruff may run several times
    and print totals each time.

    Args:
        root: Folder to run in.
        paths: Paths to the files or folders to run on.

    Keyword Args:
        fix: Change the files instead of only reporting what's wrong with them.
        use_formatter: Run ``ruff format`` instead of ``ruff check``.

    Returns:
        ruff's highest exit code, or a negative one if a signal ended a run and no other
        run failed.

    Raises:
        ClickException: When ruff isn't found, or its dry run's report is unreadable
            or names a file that can't be identified. With ``fix``, also when the path
            to a file isn't valid UTF-8.

        CalledProcessError: When the dry run fails without a report.
    """
    files = [path for path in paths if not (root / path).is_dir()]
    report = _EMPTY_REPORT

    if len(files) < len(paths):
        report = _get_ruff_report(root, *paths, use_formatter=use_formatter)

    reported = frozenset(_gen_ruff_reported_paths(root, report))
    links = frozenset(filter(Path.is_symlink, reported))
    vetted = sorted(reported - links)
    named = {root / path: path for path in chain(files, vetted)}

    if use_formatter:
        read_only_args, fix_args = _FORMAT_CHECK_ARGS, _FORMAT_FIX_ARGS
    else:
        read_only_args, fix_args = _CHECK_ONLY_ARGS, _CHECK_FIX_ARGS

    if fix and named:
        code = _run_ruff_on_paths(root, named.values(), *fix_args)
    else:
        excludes = _gen_ruff_excludes(*links)
        code = _run_ruff_on_paths(root, paths, *read_only_args, excludes=excludes)

    return code


def _run_formatter(
    tool: Sequence[str],
    patterns: Iterable[str],
    root: Path,
    *where: StrPath,
    flag: str | None = None,
) -> int:
    """
    Runs ``tool``, with ``flag`` if given, on the ``patterns`` files in ``where``.

    Runs once per batch of ``_MAX_BATCH_PATHS``, even after a batch fails. Combines exit
    codes the way ``_run_ruff_on_paths`` does.
    """
    flags = () if flag is None else (flag,)
    paths = gen_lint_paths(patterns, *where, root=root)
    run_tool = partial(run, *tool, *flags, _END_OF_OPTIONS, cwd=root)

    # yamlfmt matches exclusions against names as given, so give root-relative names
    names = (p.relative_to(root) if p.is_relative_to(root) else p for p in paths)
    codes = list(starmap(run_tool, _gen_batches(name.as_posix() for name in names)))
    return max(codes, default=0) or min(codes, default=0)


def _from_issues(*issues: str) -> CheckResult:
    """Converts issues to a check result."""
    return CheckResult(issues, bool(issues))


def _lint_rst_where(project: Project, root: Path, *where: StrPath) -> CheckResult:
    """Checks the RST files in ``where`` (default: every one git sees)."""
    if not where:
        issues = lint_rst(project, root=root)
    elif paths := tuple(gen_rst_paths(*where, root=root)):
        issues = lint_rst(project, *paths, root=root)
    else:
        issues = []

    return _from_issues(*issues)


def _lint_docstrings_in(project: Project, root: Path, *where: Path) -> CheckResult:
    """Checks the docstrings in ``where`` (default: the project's Python files)."""
    return _from_issues(*lint_docstrings(project, *where, root=root))


def _lint_names_in(project: Project) -> CheckResult:
    """Checks ``project``'s public and exception names."""
    return _from_issues(*lint_names(project))


def _gen_checks(
    project: Project,
    selectors: Iterable[str],
    *where: StrPath,
    root: Path | None = None,
) -> Iterator[_Check]:
    """
    Generates checks for ``selectors``.

    Args:
        project: The project to check.
        selectors: The checks to run (default: _DEF_SELECTORS).

        where: Paths to the files or folders to check (default: the project root).
            Applies to the ruff, RST, YAML, docstring, spacing, and basedpyright checks.

    Keyword Args:
        root: Folder the checks run in. What relative ``where`` entries and reported
            issues reference (default: the project root).

    Yields:
        Each selected check, in a fixed order.

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> checks = _gen_checks(project, ["deps", "ruff_lint_rules"], "pkg")
        >>> [name for name, _ in checks]
        ['ruff check', 'deps']
    """
    frzn_selectors = frozenset(selectors) or _DEF_SELECTORS
    root = project.root if root is None else root
    paths = list(_gen_targets(*where))
    verify = ("--verifytypes", project.package, "--ignoreexternal")
    root_run = partial(run, cwd=root)
    ruff = partial(_run_ruff, root, *paths)
    zizmor = ("zizmor", "--persona", "pedantic", ".github")
    ruff_fmt: _Check = ("ruff format", partial(ruff, fix=True, use_formatter=True))
    docstrfmt = partial(_run_formatter, _DOCSTRFMT_ARGS, RST_PATTERNS, root, *where)
    yamlfmt = partial(_run_formatter, ("yamlfmt",), _YAML_PATTERNS, root, *where)
    table: tuple[tuple[str, _Check], ...] = (
        # formats before the fixes so they don't report long lines the formatter wraps
        # formats again since the fixes can leave code that needs reformatting
        ("ruff_fmt", ruff_fmt),
        ("ruff_lint_rules", ("ruff check", ruff)),
        ("ruff_fix", ("ruff check --fix", partial(ruff, fix=True))),
        ("spacing_fix", ("spacing", partial(fix_spacing, project, *paths))),
        ("ruff_fmt", ruff_fmt),
        ("ruff_lint_layout", ("ruff format", partial(ruff, use_formatter=True))),
        ("rst_lint", ("rst", partial(_lint_rst_where, project, root, *where))),
        ("docstr_fmt", ("docstrfmt", docstrfmt)),
        ("docstr_lint", ("docstrfmt", partial(docstrfmt, flag="--check"))),
        ("yaml_fmt", ("yamlfmt", yamlfmt)),
        ("yaml_lint", ("yamlfmt", partial(yamlfmt, flag="-lint"))),
        (
            "docstyle",
            ("docstrings", partial(_lint_docstrings_in, project, root, *paths)),
        ),
        ("spacing", ("spacing", partial(lint_spacing, project, *paths))),
        ("names", ("names", partial(_lint_names_in, project))),
        ("deps", ("deps", partial(lint_deps, project))),
        ("escapes", ("escapes", partial(lint_escapes, project))),
        ("action_lint", ("actionlint", partial(root_run, "actionlint"))),
        ("zizmor", ("zizmor", partial(root_run, *zizmor))),
        (
            "check_types",
            ("basedpyright", partial(root_run, "basedpyright", *where)),
        ),
        ("verify_types", ("verifytypes", partial(root_run, "basedpyright", *verify))),
        ("bounds", ("bounds", partial(lint_bounds, project))),
    )

    for selector, check in table:
        if selector in frzn_selectors:
            yield check


class _Staged(NamedTuple):
    """
    Paths to the staged files each kind of check reads.

    Attributes:
        python: The staged Python paths.
        rst: The staged RST paths.
        yaml: The staged YAML paths.
    """

    python: tuple[str, ...]
    rst: tuple[str, ...]
    yaml: tuple[str, ...]


def _split_staged(*paths: str) -> _Staged:
    """
    Splits staged paths into Python, RST, and YAML paths.

    Args:
        paths: The staged filepaths.

    Returns:
        The paths of each kind.

    Examples:
        >>> _split_staged("a.py", "README.rst", "ci.yml", "notes.txt")
        _Staged(python=('a.py',), rst=('README.rst',), yaml=('ci.yml',))
    """
    return _Staged(
        python=tuple(filter_paths(PY_PATTERNS, *paths)),
        rst=tuple(filter_paths(RST_PATTERNS, *paths)),
        yaml=tuple(filter_paths(_YAML_PATTERNS, *paths)),
    )


def _gen_staged_checks(
    tree: Path,
    python: Sequence[str],
    rst: Sequence[str],
    yaml: Sequence[str],
    *,
    project: Project,
) -> Iterator[_Check]:
    """
    Generates staged content checks.

    Args:
        tree: Folder holding the staged content.
        python: The staged Python paths, relative to tree.
        rst: The staged RST paths, relative to tree.
        yaml: The staged YAML paths, relative to tree.

    Keyword Args:
        project: The project whose staged content to check.

    Yields:
        - ruff and the docstring checks when Python files are staged
        - rst render and format checks when RST files are staged
        - yamlfmt checks when YAML files are staged

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> staged = (["a.py"], [], ["ci.yml"])
        >>> checks = _gen_staged_checks(Path(), *staged, project=project)
        >>> [name for name, _ in checks]
        ['ruff check', 'docstrings', 'yamlfmt']
    """
    if python:
        selectors = ("ruff_lint_rules", "docstyle")
        yield from _gen_checks(project, selectors, *python, root=tree)

    if rst:
        selectors = ("rst_lint", "docstr_lint")
        yield from _gen_checks(project, selectors, *rst, root=tree)

    if yaml:
        yield from _gen_checks(project, ["yaml_lint"], *yaml, root=tree)


def _echo_checks(*checks: _Check) -> None:
    """Echoes each check's output as it runs."""
    failed = False

    for output in _run_checks(*checks):
        click.echo(output.text, err=output.err)
        failed = failed or output.failed

    if failed:
        raise click.exceptions.Exit(1)


@click.command(name="check")
def _check_command() -> None:
    """
    Checks staged Python, RST, and YAML content.

    Python gets ruff and docstrings checks, RST gets docutils and docstrfmt checks, and
    YAML gets a yamlfmt check.
    """
    project = load_project()
    root = project.root
    staged = _split_staged(*gen_staged_paths(root))

    if any(staged):
        with TemporaryDirectory() as temp:
            tree = Path(temp)

            # ruff needs the index to see the staged config and first-party modules
            _ = capture(*_EXPORT_ARGS, f"--prefix={tree}/", cwd=root)
            _echo_checks(*_gen_staged_checks(tree, *staged, project=project))
    else:
        click.echo("No staged Python, RST, or YAML files to check")


@click.command(name="prettify")
@_WHERE_OPTION
@click.option("-y", "--yaml", help="Format YAML files with yamlfmt", is_flag=True)
@click.option("--rst", help="Format RST files with docstrfmt", is_flag=True)
@click.option("--all", "all_", help="Format Python, YAML, and RST files", is_flag=True)
def _prettify_command(
    *, where: Iterable[Path], yaml: bool, rst: bool, all_: bool
) -> None:
    """Formats the project (default: ruff and the block spacing fix on .py files)."""
    selectors: list[str] = []

    if all_ or not (yaml or rst):
        selectors += ["ruff_fmt", "ruff_fix", "spacing_fix"]

    if all_ or yaml:
        selectors.append("yaml_fmt")

    if all_ or rst:
        selectors.append("docstr_fmt")

    _echo_checks(*_gen_checks(load_project(), selectors, *where))


@click.command(name="lint")
@_WHERE_OPTION
@click.option(
    "--rst",
    help="Check that the RST docs render cleanly and are formatted",
    is_flag=True,
)
@click.option("-y", "--yaml", help="Check the YAML formatting (yamlfmt)", is_flag=True)
@click.option(
    "-D",
    "--docstrings",
    help="Check docstring summaries and parameter sections",
    is_flag=True,
)
@click.option(
    "--spacing",
    help="Check for blank lines around with, while, for, and if blocks",
    is_flag=True,
)
@click.option(
    "--names",
    help="Check exception names, and that other modules use the public names",
    is_flag=True,
)
@click.option("--deps", help="Check the lockfile, imports, and hook pins", is_flag=True)
@click.option(
    "--escapes",
    help="Check the kept casts against their ceiling, and lower it",
    is_flag=True,
)
@click.option(
    "--actions", help="Check the GitHub workflows (actionlint and zizmor)", is_flag=True
)
@click.option("--check-types", help="Check types with basedpyright", is_flag=True)
@click.option(
    "--verify-types", help="Verify the package's type completeness", is_flag=True
)
@click.option(
    "--bounds",
    help="Check dependency bounds against PyPI (network based and not in --all)",
    is_flag=True,
)
@click.option("--all", "all_", help="Run every check but --bounds", is_flag=True)
def _lint_command(*, where: Iterable[Path], all_: bool, **flags: bool) -> None:
    """
    Lints the project (default: ruff check and ruff format --check).

    Runs every selected check, even after one fails. The command fails when any did.
    """
    chosen = (name for name, is_on in flags.items() if is_on)
    _selectors = chain(chosen, _OFFLINE_SELECTOR_GRPS) if all_ else chosen
    selectors = chain.from_iterable(map(_SELECTOR_MAP.__getitem__, _selectors))
    _echo_checks(*_gen_checks(load_project(), selectors, *where))


CHECK_COMMAND = _check_command
PRETTIFY_COMMAND = _prettify_command
LINT_COMMAND = _lint_command
