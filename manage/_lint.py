"""Lints and formats the project with ruff, docutils, docstrfmt, yamlfmt and more."""

from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import partial
from itertools import chain
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from typing import NamedTuple, TypeAlias, cast

import click

from ._docstyle import PY_PATTERNS, lint_docstrings
from ._lint_bounds import lint_bounds
from ._lint_deps import lint_deps
from ._lint_rst import RST_PATTERNS, gen_lint_files, gen_rst_files, lint_rst
from ._project import CheckResult, Project, align, filter_names, load_project
from ._run import StrPath, capture, gen_staged, run

Check: TypeAlias = tuple[str, Callable[[], int | CheckResult]]

SELECTOR_MAP: dict[str, tuple[str, ...]] = {
    "ruff": ("ruff_lint_rules", "ruff_lint_layout"),
    "rst": ("rst_lint", "docstr_lint"),
    "yaml": ("yaml_lint",),
    "docstrings": ("docstyle",),
    "deps": ("deps",),
    "actions": ("action_lint", "zizmor"),
    "check_types": ("check_types",),
    "verify_types": ("verify_types",),
    "bounds": ("bounds",),
}

DEFAULT_SELECTOR_GRPS = frozenset({"ruff"})
OFFLINE_SELECTOR_GRPS = frozenset(SELECTOR_MAP) - {"bounds"}

DEF_SELECTORS = frozenset(
    chain.from_iterable(map(SELECTOR_MAP.__getitem__, DEFAULT_SELECTOR_GRPS))
)

YAML_PATTERNS = ("*.yml", "*.yaml")
EXPORT_ARGS = ("git", "checkout-index", "--all")

# The staged tree copy settings
DOCSTRFMT_ARGS = (
    "docstrfmt",
    "--pyproject-config",
    "pyproject.toml",
    "--ignore-cache",
)

WHERE_HELP = "A file or folder to check (repeatable; default: the project root)"

WHERE_OPTION = click.option(
    "-w",
    "--where",
    help=WHERE_HELP,
    multiple=True,
    type=click.Path(exists=True, resolve_path=True, path_type=Path),
)


class Output(NamedTuple):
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


def _to_result(outcome: int | CheckResult) -> CheckResult:
    """Turns a tool's outcome into a check result."""
    return CheckResult(failed=bool(outcome)) if isinstance(outcome, int) else outcome


def _run_checks(*checks: Check) -> Iterator[tuple[str, CheckResult, str | None]]:
    """Runs ``checks`` while counting one that raises a ``ClickException`` as failed."""
    for name, check in checks:
        error: str | None = None

        try:
            result = _to_result(check())
        except click.ClickException as exc:
            error, result = exc.format_message(), CheckResult(failed=True)
        except CalledProcessError as exc:
            # a helper tool the check runs failed (e.g., `git ls-files` outside a repo)
            output, error = cast("object", exc.stderr), str(exc)

            if isinstance(output, str) and (stderr := output.strip()):
                error += f" {stderr}"

            result = CheckResult(failed=True)

        yield (name, result, error)


def run_checks(*checks: Check) -> Iterator[tuple[Output | None, Output | None]]:
    """
    Runs checks and creates a one-line summary of each.

    A failed or bad check (e.g., one missing a tool) doesn't stop the rest.

    Args:
        checks: The checks to run.

    Yields:
        Each check's output lines as ``(line, None)``, then its summary as
        ``(None, summary)``. Use ``align`` to put the summaries after the output lines.

    Examples:
        >>> checks = (("good", lambda: 0), ("bad", lambda: CheckResult(("x",), True)))
        >>> for output in align(run_checks(*checks)):
        ...     print(output.text)
        x
        good: passed
        bad: failed
    """
    for name, result, error in _run_checks(*checks):
        for line in result.lines:
            yield Output(line), None

        if error is not None:
            yield Output(f"{name}: {error}", err=True), None

        status = "failed" if result.failed else "passed"
        yield None, Output(f"{name}: {status}", failed=result.failed)


def _gen_targets(where: Iterable[StrPath]) -> Iterator[Path]:
    """Gets a tool run's path arguments."""
    return map(Path, where or (".",))


def gen_yaml_files(*where: StrPath, root: Path | None = None) -> Iterator[Path]:
    """
    Searches ``where`` for the YAML files git sees (tracked or untracked).

    Args:
        where: The files or folders to search.

    Keyword Args:
        root: The folder to expand when ``where`` is empty (default: None).

    Yields:
        YAML file paths.

    Examples:
        >>> str(next(gen_yaml_files(Path("a.yml"), Path("b.py"))))
        'a.yml'
    """
    yield from gen_lint_files(YAML_PATTERNS, *where, root=root)


def _run_yamlfmt(root: Path, *where: StrPath, flag: str | None = None) -> int:
    """Runs yamlfmt, with ``flag`` if given, on the YAML files in ``where``."""
    flags = () if flag is None else (flag,)
    paths = tuple(gen_yaml_files(*where, root=root))
    return run("yamlfmt", *flags, *paths, cwd=root) if paths else 0


def _run_docstrfmt(root: Path, *where: StrPath, flag: str | None = None) -> int:
    """Runs docstrfmt, with ``flag`` if given, on the RST files in ``where``."""
    flags = () if flag is None else (flag,)
    paths = tuple(gen_rst_files(*where, root=root))
    return run(*DOCSTRFMT_ARGS, *flags, *paths, cwd=root) if paths else 0


def _from_issues(*issues: str) -> CheckResult:
    """Converts issues to a check result."""
    return CheckResult(issues, bool(issues))


def _lint_rst_where(project: Project, root: Path, *where: StrPath) -> CheckResult:
    """Checks the RST files in ``where`` (default: every one git sees)."""
    if not where:
        issues = lint_rst(project, root=root)
    elif paths := tuple(gen_rst_files(*where, root=root)):
        issues = lint_rst(project, *paths, root=root)
    else:
        issues = []

    return _from_issues(*issues)


def _lint_docstrings_in(project: Project, root: Path, *where: Path) -> CheckResult:
    """Checks the docstrings in ``where`` (default: the project's Python files)."""
    return _from_issues(*lint_docstrings(project, *where, root=root))


def gen_checks(
    project: Project,
    selectors: Iterable[str],
    *where: StrPath,
    root: Path | None = None,
) -> Iterator[Check]:
    """
    Generates checks for ``selectors``.

    Args:
        project: The project to check.
        selectors: The checks to run (default: DEF_SELECTORS).

        where: The files or folders to check (default: the project root). Applies to the
            ruff, RST, YAML, docstring, and basedpyright checks.

    Keyword Args:
        root: Folder the checks run in. What relative ``where`` entries and reported
            issues reference (default: the project root).

    Yields:
        Each selected check, in a fixed order.

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> checks = gen_checks(project, ["deps", "ruff_lint_rules"], "pkg")
        >>> [name for name, _ in checks]
        ['ruff check', 'deps']
    """
    frzn_selectors = frozenset(selectors) or DEF_SELECTORS
    root = project.root if root is None else root
    paths = list(_gen_targets(where))
    verify = ("--verifytypes", project.package, "--ignoreexternal")
    root_run = partial(run, cwd=root)
    ruff = partial(root_run, "ruff")
    zizmor = ("zizmor", "--persona", "pedantic", ".github")
    ruff_fmt: Check = ("ruff format", partial(ruff, "format", *paths))
    table: tuple[tuple[str, Check], ...] = (
        # formats before the fixes so they don't report long lines the formatter wraps
        # formats again since the fixes can leave code that needs reformatting
        ("ruff_fmt", ruff_fmt),
        ("ruff_lint_rules", ("ruff check", partial(ruff, "check", *paths))),
        ("ruff_fix", ("ruff check --fix", partial(ruff, "check", "--fix", *paths))),
        ("ruff_fmt", ruff_fmt),
        (
            "ruff_lint_layout",
            ("ruff format", partial(ruff, "format", "--check", *paths)),
        ),
        ("rst_lint", ("rst", partial(_lint_rst_where, project, root, *where))),
        ("docstr_fmt", ("docstrfmt", partial(_run_docstrfmt, root, *where))),
        (
            "docstr_lint",
            ("docstrfmt", partial(_run_docstrfmt, root, *where, flag="--check")),
        ),
        ("yaml_fmt", ("yamlfmt", partial(_run_yamlfmt, root, *where))),
        (
            "yaml_lint",
            ("yamlfmt", partial(_run_yamlfmt, root, *where, flag="-lint")),
        ),
        (
            "docstyle",
            ("docstrings", partial(_lint_docstrings_in, project, root, *paths)),
        ),
        ("deps", ("deps", partial(lint_deps, project))),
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


class Staged(NamedTuple):
    """
    The staged files each kind of check reads.

    Attributes:
        python: The staged Python files.
        rst: The staged RST files.
        yaml: The staged YAML files.
    """

    python: tuple[str, ...]
    rst: tuple[str, ...]
    yaml: tuple[str, ...]


def split_staged(*names: str) -> Staged:
    """
    Splits staged file names into Python, RST and YAML files.

    Args:
        names: The staged file names.

    Returns:
        The names of each kind.

    Examples:
        >>> split_staged("a.py", "README.rst", "ci.yml", "notes.txt")
        Staged(python=('a.py',), rst=('README.rst',), yaml=('ci.yml',))
    """
    return Staged(
        python=tuple(filter_names(names, *PY_PATTERNS)),
        rst=tuple(filter_names(names, *RST_PATTERNS)),
        yaml=tuple(filter_names(names, *YAML_PATTERNS)),
    )


def gen_staged_checks(
    tree: Path,
    python: Sequence[str],
    rst: Sequence[str],
    yaml: Sequence[str],
    *,
    project: Project,
) -> Iterator[Check]:
    """
    Generates staged content checks.

    Args:
        tree: Folder holding the staged content.
        python: The staged Python files, relative to tree.
        rst: The staged RST files, relative to tree.
        yaml: The staged YAML files, relative to tree.

    Keyword Args:
        project: The project whose staged content to check.

    Yields:
        - ruff and the docstring checks when Python files are staged
        - rst render and format checks when RST files are staged
        - yamlfmt checks when YAML files are staged

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> staged = (["a.py"], [], ["ci.yml"])
        >>> checks = gen_staged_checks(Path(), *staged, project=project)
        >>> [name for name, _ in checks]
        ['ruff check', 'docstrings', 'yamlfmt']
    """
    if python:
        selectors = ("ruff_lint_rules", "docstyle")
        yield from gen_checks(project, selectors, *python, root=tree)

    if rst:
        selectors = ("rst_lint", "docstr_lint")
        yield from gen_checks(project, selectors, *rst, root=tree)

    if yaml:
        yield from gen_checks(project, ["yaml_lint"], *yaml, root=tree)


def _echo_checks(*checks: Check) -> None:
    """Echoes each check's output as it runs."""
    failed = False

    for output in align(run_checks(*checks)):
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
    staged = split_staged(*gen_staged(root))

    if any(staged):
        with TemporaryDirectory() as temp:
            tree = Path(temp)

            # ruff needs the index to see the staged config and first-party modules
            _ = capture(*EXPORT_ARGS, f"--prefix={tree}/", cwd=root)
            _echo_checks(*gen_staged_checks(tree, *staged, project=project))
    else:
        click.echo("No staged Python, RST or YAML files to check")


@click.command(name="prettify")
@WHERE_OPTION
@click.option("-y", "--yaml", help="Format YAML files with yamlfmt", is_flag=True)
@click.option("--rst", help="Format RST files with docstrfmt", is_flag=True)
@click.option("--all", "all_", help="Format Python, YAML and RST files", is_flag=True)
def _prettify_command(
    *, where: Iterable[Path], yaml: bool, rst: bool, all_: bool
) -> None:
    """Formats the project (default: ruff format, check --fix, format on .py files)."""
    selectors: list[str] = []

    if all_ or not (yaml or rst):
        selectors += ["ruff_fmt", "ruff_fix"]

    if all_ or yaml:
        selectors.append("yaml_fmt")

    if all_ or rst:
        selectors.append("docstr_fmt")

    _echo_checks(*gen_checks(load_project(), selectors, *where))


@click.command(name="lint")
@WHERE_OPTION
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
@click.option("--deps", help="Check the lockfile, imports, and hook pins", is_flag=True)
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
    _selectors = chain(chosen, OFFLINE_SELECTOR_GRPS) if all_ else chosen
    selectors = chain.from_iterable(map(SELECTOR_MAP.__getitem__, _selectors))
    _echo_checks(*gen_checks(load_project(), selectors, *where))


CHECK_COMMAND = _check_command
PRETTIFY_COMMAND = _prettify_command
LINT_COMMAND = _lint_command
