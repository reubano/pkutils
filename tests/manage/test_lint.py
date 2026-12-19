"""Tests the check, prettify, and lint commands."""

from __future__ import annotations

from itertools import chain
from os import fspath
from pathlib import Path
from subprocess import CalledProcessError
from typing import TYPE_CHECKING

import click
import pytest
from click.testing import CliRunner
from hypothesis import example, given

from manage._lint import Output, run_checks, split_staged
from manage._project import CheckResult, align
from manage._run import StrPath, capture
from manage.cli import manager
from tests.strategies import FILE_LISTS

if TYPE_CHECKING:
    from manage._project import Project

PYPROJECT = '[project]\nname = "my-pkg"\nversion = "1.0"\n'
STAGED = ("git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
EXPORT = ("git", "checkout-index", "--all")
LS_FILES = ("git", "ls-files", "-z", "--cached", "--others", "--exclude-standard")
RUFF_PAIR = [("ruff", "check", "."), ("ruff", "format", "--check", ".")]
HOOKS = ".pre-commit-config.yaml"
YAMLFMT_CALL = ("yamlfmt", "-lint", "{root}/" + HOOKS)
DOCSTRFMT = ("docstrfmt", "--pyproject-config", "pyproject.toml", "--ignore-cache")
DOCSTRFMT_CALL = (*DOCSTRFMT, "--check", "{root}/README.rst")

STANDARD = [
    *RUFF_PAIR,
    "rst",
    DOCSTRFMT_CALL,
    YAMLFMT_CALL,
    "docstrings",
    "deps",
    ("actionlint",),
    ("zizmor", "--persona", "pedantic", ".github"),
    ("basedpyright",),
    ("basedpyright", "--verifytypes", "my_pkg", "--ignoreexternal"),
]

GOOD_PY = '"""A module."""\n'
BAD_PY = 'def f(a=1):\n    """\n    F.\n\n    Args:\n        a: A.\n    """\n'
UNUSED_IMPORT_PY = '"""A module."""\n\nimport os\n'
GOOD_RST = "Title\n=====\n"
BAD_RST = ".. bogus::\n"

DOCSTRFMT_PYPROJECT = (
    f"{PYPROJECT}\n[tool.docstrfmt]\nline-length = 88\npreserve-adornments = true\n"
)

FORMATTED_RST = "Title\n=====\n\nPart\n----\n\nSome text.\n"
UNFORMATTED_RST = "Title\n=====\n\nPart\n----\n\n* Some text.\n"

PRETTIFY_RUFF = [
    ("ruff", "format", "."),
    ("ruff", "check", "--fix", "."),
    ("ruff", "format", "."),
]

PRETTIFY_YAML = ("yamlfmt", "{root}/" + HOOKS)
PRETTIFY_RST = (*DOCSTRFMT, "{root}/README.rst")
GIT_FAILED = "Command '['git', 'ls-files']' returned non-zero exit status 128."
NO_FINDINGS: list[str] = []

GIT_STDERR_ERROR = CalledProcessError(
    128, ["git", "ls-files"], stderr="fatal: no repo\n"
)

ACTIONS_CALLS = [("actionlint",), ("zizmor", "--persona", "pedantic", ".github")]
VERIFY_TYPES_CALLS = [("basedpyright", "--verifytypes", "my_pkg", "--ignoreexternal")]
STAGED_RUFF_FAILED = (NO_FINDINGS, ["ruff check: failed", "docstrings: passed"])

STAGED_DOCSTRINGS_FAILED = (
    ["a.py:1: f: documents a parameter"],
    ["ruff check: passed", "docstrings: failed"],
)

STAGED_RST_FAILED = (
    ['README.rst:1: Unknown directive type "bogus".'],
    ["rst: failed", "docstrfmt: passed"],
)

STAGED_DOCSTRFMT_FAILED = (NO_FINDINGS, ["rst: passed", "docstrfmt: failed"])

WHERE_CALLS = [
    ("ruff", "format", "{root}/pkg"),
    ("ruff", "check", "--fix", "{root}/pkg"),
    ("ruff", "format", "{root}/pkg"),
    (*DOCSTRFMT, "{root}/pkg/notes.rst"),
    ("yamlfmt", "{root}/pkg/hooks.yml"),
]

Call = tuple[str, ...] | str


class Recorder:
    """Records the tools ran and in-process checks called."""

    def __init__(self, root: Path, codes: dict[str, int] | None = None) -> None:
        self.root: Path = root
        self.codes: dict[str, int] = codes or {}
        self.calls: list[Call] = []
        self.cwds: list[Path | None] = []
        self.rst_paths: list[tuple[Path, ...]] = []
        self.docstring_paths: list[tuple[Path, ...]] = []
        self.tracked: dict[Path, list[str]] = {root: [HOOKS, "README.rst"]}
        self.tree: Path | None = None

    def run(self, *args: StrPath, cwd: Path | None = None) -> int:
        """Records a tool run and returns its exit code."""
        assert cwd in {self.root, self.tree}
        texts = tuple(fspath(arg) for arg in args)
        self.calls.append(texts)
        self.cwds.append(cwd)
        return self.codes.get(texts[0], 0)

    def ls_files(self, *args: str, cwd: Path | None = None) -> str:
        """Lists the files git sees in ``cwd``."""
        assert args == LS_FILES
        assert cwd is not None
        return "".join(f"{name}\0" for name in self.tracked.get(cwd, []))

    def lint_rst(self, project: Project, *where: Path, root: Path) -> list[str]:
        """Records an RST check and returns its issues."""
        assert project.root == root == self.root
        self.calls.append("rst")
        self.rst_paths.append(where)
        return ["rst issue"] * self.codes.get("rst", 0)

    def lint_docstrings(self, project: Project, *where: Path, root: Path) -> list[str]:
        """Records a docstring check and returns its issues."""
        assert project.root == root == self.root
        self.calls.append("docstrings")
        self.docstring_paths.append(where)
        return ["docstring issue"] * self.codes.get("docstrings", 0)

    def lint_deps(self, project: Project) -> CheckResult:
        """Records a dependency check and returns its result."""
        assert project.root == self.root
        self.calls.append("deps")
        return CheckResult(failed=bool(self.codes.get("deps", 0)))

    def lint_bounds(self, project: Project) -> CheckResult:
        """Records a bounds check and returns its result."""
        assert project.root == self.root
        self.calls.append("bounds")
        return CheckResult(failed=bool(self.codes.get("bounds", 0)))


@pytest.fixture
def project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Creates a project in a temp folder and runs from there."""
    _ = (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    monkeypatch.chdir(tmp_path)
    return tmp_path.resolve()


def _install(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    codes: dict[str, int] | None = None,
    *,
    fake_lints: bool = True,
) -> Recorder:
    """Records the tools run and fakes the RST and docstring checks."""
    recorder = Recorder(root, codes)
    monkeypatch.setattr("manage._lint.run", recorder.run)

    if fake_lints:
        monkeypatch.setattr("manage._lint.lint_rst", recorder.lint_rst)
        monkeypatch.setattr("manage._lint.lint_docstrings", recorder.lint_docstrings)

    monkeypatch.setattr("manage._lint.lint_deps", recorder.lint_deps)
    monkeypatch.setattr("manage._lint.lint_bounds", recorder.lint_bounds)
    monkeypatch.setattr("manage._run.capture", recorder.ls_files)

    # the lister skips files missing from the working tree
    for name in recorder.tracked[root]:
        if not (path := root / name).exists():
            _ = path.write_text("x")

    return recorder


def _resolve(calls: list[Call], root: Path) -> list[Call]:
    """Fills the project root into the expected calls."""
    return [
        call if isinstance(call, str) else tuple(a.format(root=root) for a in call)
        for call in calls
    ]


def _stage(
    monkeypatch: pytest.MonkeyPatch,
    recorder: Recorder,
    staged: dict[str, str],
) -> None:
    """Fakes git: ``staged`` maps each staged file to its staged content."""

    def fake_capture(*args: str, cwd: Path | None = None) -> str:
        assert cwd == recorder.root

        if args == STAGED:
            return "".join(f"{name}\0" for name in staged)

        prefix = args[-1].removeprefix("--prefix=")
        assert args == (*EXPORT, f"--prefix={prefix}")
        assert prefix.endswith("/")
        recorder.tree = Path(prefix[:-1])

        for name, text in staged.items():
            path = recorder.tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(text)

        return ""

    monkeypatch.setattr("manage._lint.capture", fake_capture)
    monkeypatch.setattr("manage._run.capture", fake_capture)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (click.ClickException("x not found"), "x not found"),
        (GIT_STDERR_ERROR, f"{GIT_FAILED} fatal: no repo"),
        (CalledProcessError(128, ["git", "ls-files"]), GIT_FAILED),
    ],
    ids=["aborted", "stderr", "no-stderr"],
)
def test_run_checks_survives_a_failed_check(error: Exception, message: str) -> None:
    """Continues run after marking a failed/raised check (or helper tool)."""

    def broken() -> int:
        raise error

    assert list(run_checks(("x", broken), ("ruff", lambda: 0))) == [
        (Output(f"x: {message}", err=True), None),
        (None, Output("x: failed", failed=True)),
        (None, Output("ruff: passed")),
    ]


def test_run_checks_runs_each_check_after_the_lines_before() -> None:
    """Runs a check after taking the earlier check's lines."""
    ran: list[str] = []

    def check(name: str) -> CheckResult:
        ran.append(name)
        return CheckResult((f"{name} issue",), failed=True)

    outputs = align(run_checks(("a", lambda: check("a")), ("b", lambda: check("b"))))
    assert next(outputs) == Output("a issue")
    assert ran == ["a"]
    assert [output.text for output in outputs] == ["b issue", "a: failed", "b: failed"]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], RUFF_PAIR),
        (["--rst"], ["rst", DOCSTRFMT_CALL]),
        (["-y"], [YAMLFMT_CALL]),
        (["-D"], ["docstrings"]),
        (["--deps"], ["deps"]),
        (["--bounds"], ["bounds"]),
        (["--actions"], ACTIONS_CALLS),
        (["--check-types"], [("basedpyright",)]),
        (["--verify-types"], VERIFY_TYPES_CALLS),
        (["--rst", "--deps"], ["rst", DOCSTRFMT_CALL, "deps"]),
        (["--all"], STANDARD),
        (["--all", "--bounds"], [*STANDARD, "bounds"]),
    ],
    ids=[
        "default",
        "rst",
        "yaml",
        "docstrings",
        "deps",
        "bounds",
        "actions",
        "check-types",
        "verify-types",
        "two-selectors",
        "all",
        "all-and-bounds",
    ],
)
def test_lint_selects_checks(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    expected: list[Call],
) -> None:
    """Runs only the selected checks, in a fixed order, from the project root."""
    recorder = _install(monkeypatch, project_root)
    result = CliRunner().invoke(manager, ["lint", *args])
    assert result.exit_code == 0, result.output
    assert recorder.calls == _resolve(expected, project_root)
    assert result.output.endswith("passed\n")


def test_lint_runs_every_check_after_a_failure(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs the rest after failures, summarizes each, and exits 1."""
    recorder = _install(monkeypatch, project_root, {"rst": 2, "actionlint": 1})
    result = CliRunner().invoke(manager, ["lint", "--rst", "--actions", "--deps"])
    assert result.exit_code == 1
    assert recorder.calls == _resolve(
        ["rst", DOCSTRFMT_CALL, "deps", *STANDARD[7:9]], project_root
    )
    assert result.output.splitlines() == [
        "rst issue",
        "rst issue",
        "rst: failed",
        "docstrfmt: passed",
        "deps: passed",
        "actionlint: failed",
        "zizmor: passed",
    ]


def test_lint_echoes_a_bad_check_to_stderr(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Echoes a check's error to stderr and its summary to stdout."""
    _ = _install(monkeypatch, project_root)

    def broken(_project: Project) -> CheckResult:
        msg = "uv not found"
        raise click.ClickException(msg)

    monkeypatch.setattr("manage._lint.lint_deps", broken)
    result = CliRunner().invoke(manager, ["lint", "--deps"])
    assert result.exit_code == 1
    assert (result.stdout, result.stderr) == ("deps: failed\n", "deps: uv not found\n")


def test_lint_scopes_ruff_basedpyright_rst_and_yaml_to_where(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scopes ruff, basedpyright, docstrings, and the RST/YAML checks to -w."""
    docs, pkg = project_root / "docs", project_root / "pkg"
    (docs / "api").mkdir(parents=True)
    pkg.mkdir()
    readme, hooks = project_root / "README.rst", project_root / HOOKS
    recorder = _install(monkeypatch, project_root)
    recorder.tracked[docs] = ["api/a.rst", "b.rst", "conf.py", "api/c.yml", "d.yaml"]

    for name in recorder.tracked[docs]:
        _ = (docs / name).write_text("x")

    where = ["-w", "docs", "-w", "README.rst", "-w", "pkg", "-w", HOOKS]
    args = ["lint", *where, "--check-types", "--rst"]
    result = CliRunner().invoke(manager, [*args, "--all"])
    assert result.exit_code == 0, result.output
    targets = (str(docs), str(readme), str(pkg), str(hooks))
    yaml = (docs / "api" / "c.yml", docs / "d.yaml", hooks)
    rst = (docs / "api" / "a.rst", docs / "b.rst", readme)
    assert recorder.calls[:6] == [
        ("ruff", "check", *targets),
        ("ruff", "format", "--check", *targets),
        "rst",
        (*DOCSTRFMT, "--check", *map(str, rst)),
        ("yamlfmt", "-lint", *map(str, yaml)),
        "docstrings",
    ]
    assert ("basedpyright", *targets) in recorder.calls
    assert recorder.rst_paths == [rst]
    assert recorder.docstring_paths == [(docs, readme, pkg, hooks)]


def test_lint_skips_rst_and_yaml_when_where_has_none(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checks no RST or YAML file (rather than all of them) when -w names none."""
    _ = (project_root / "x.py").write_text("x")
    recorder = _install(monkeypatch, project_root)
    result = CliRunner().invoke(manager, ["lint", "-w", "x.py", "--rst", "--yaml"])
    assert result.exit_code == 0, result.output
    assert recorder.calls == []
    assert result.output == "rst: passed\ndocstrfmt: passed\nyamlfmt: passed\n"


@pytest.mark.usefixtures("project_root")
def test_lint_rejects_a_missing_where_path() -> None:
    """Before running anything, fails on a -w path that doesn't exist."""
    result = CliRunner().invoke(manager, ["lint", "-w", "nope.py"])
    assert result.exit_code == click.UsageError.exit_code
    assert "nope.py" in result.output


def test_check_lints_staged_files(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs ruff/docstrings on .py, docutils/docstrfmt on .rst, and yamlfmt on .yml."""
    recorder = _install(monkeypatch, project_root, fake_lints=False)
    staged = {
        "a.py": GOOD_PY,
        "README.rst": GOOD_RST,
        "notes.txt": "",
        "pkg/b.py": "",
        HOOKS: "",
        ".github/ci.yml": "",
    }
    _stage(monkeypatch, recorder, staged)
    result = CliRunner().invoke(manager, ["check"])
    assert result.exit_code == 0, result.output
    assert recorder.calls == [
        ("ruff", "check", "a.py", "pkg/b.py"),
        (*DOCSTRFMT, "--check", "README.rst"),
        ("yamlfmt", "-lint", HOOKS, ".github/ci.yml"),
    ]
    assert recorder.tree is not None
    assert recorder.cwds == [recorder.tree] * 3
    assert not recorder.tree.exists()
    assert result.output.splitlines() == [
        "ruff check: passed",
        "docstrings: passed",
        "rst: passed",
        "docstrfmt: passed",
        "yamlfmt: passed",
    ]


@pytest.mark.parametrize(
    ("staged", "codes", "expected"),
    [
        ({"a.py": GOOD_PY}, {"ruff": 1}, STAGED_RUFF_FAILED),
        ({"a.py": BAD_PY}, {}, STAGED_DOCSTRINGS_FAILED),
        ({"README.rst": BAD_RST}, {}, STAGED_RST_FAILED),
        ({"README.rst": GOOD_RST}, {"docstrfmt": 1}, STAGED_DOCSTRFMT_FAILED),
        ({HOOKS: ""}, {"yamlfmt": 1}, (NO_FINDINGS, ["yamlfmt: failed"])),
    ],
    ids=["ruff", "docstrings", "rst", "docstrfmt", "yaml"],
)
def test_check_fails_on_a_finding(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    staged: dict[str, str],
    codes: dict[str, int],
    expected: tuple[list[str], list[str]],
) -> None:
    """Runs only the checks with staged files and exits ``1`` when one fails."""
    recorder = _install(monkeypatch, project_root, codes, fake_lints=False)
    _stage(monkeypatch, recorder, staged)
    result = CliRunner().invoke(manager, ["check"])
    assert result.exit_code == 1
    findings, statuses = expected
    lines = result.output.splitlines()
    found, reported = lines[: len(findings)], lines[len(findings) :]
    assert len(found) == len(findings)
    assert all(map(str.startswith, found, findings))
    assert reported == statuses


@pytest.mark.parametrize("staged", [{}, {"notes.txt": ""}], ids=["nothing", "no-match"])
def test_check_passes_with_nothing_to_check(
    project_root: Path, monkeypatch: pytest.MonkeyPatch, staged: dict[str, str]
) -> None:
    """Succeeds when no Python, RST, or YAML file is staged."""
    recorder = _install(monkeypatch, project_root)
    _stage(monkeypatch, recorder, staged)
    result = CliRunner().invoke(manager, ["check"])
    assert result.exit_code == 0, result.output
    assert recorder.calls == []
    assert recorder.tree is None
    assert result.output == "No staged Python, RST or YAML files to check\n"


@pytest.mark.parametrize(
    ("staged", "working", "check", "code"),
    [
        (GOOD_PY, BAD_PY, "docstrings", 0),
        (BAD_PY, GOOD_PY, "docstrings", 1),
        (GOOD_PY, UNUSED_IMPORT_PY, "ruff check", 0),
        (UNUSED_IMPORT_PY, GOOD_PY, "ruff check", 1),
    ],
    ids=["docstrings-good", "docstrings-bad", "ruff-good", "ruff-bad"],
)
def test_check_judges_the_staged_content(
    project_root: Path, staged: str, working: str, check: str, code: int
) -> None:
    """Lints what git will commit, not the working copy edited after staging."""
    module = project_root / "a.py"
    _ = module.write_text(staged)
    _ = capture("git", "init", "--quiet", cwd=project_root)
    _ = capture("git", "add", "a.py", "pyproject.toml", cwd=project_root)
    _ = module.write_text(working)
    result = CliRunner().invoke(manager, ["check"])
    assert result.exit_code == code, result.output
    assert f"{check}: {'failed' if code else 'passed'}" in result.output.splitlines()


def test_lint_rst_skips_deleted_and_checks_untracked_files(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checks an untracked RST file and skips a tracked one deleted from the tree."""
    _ = (project_root / "gone.rst").write_text(GOOD_RST)
    _ = capture("git", "init", "--quiet", cwd=project_root)
    _ = capture("git", "add", "gone.rst", cwd=project_root)

    # moves the tracked file out of the working tree
    _ = (project_root / "gone.rst").rename(project_root / "gone.txt")
    _ = (project_root / "new.rst").write_text(BAD_RST)
    calls: list[tuple[str, ...]] = []

    def fake_run(*args: StrPath, cwd: Path | None = None) -> int:
        assert cwd == project_root
        calls.append(tuple(fspath(arg) for arg in args))
        return 0

    monkeypatch.setattr("manage._lint.run", fake_run)
    result = CliRunner().invoke(manager, ["lint", "--rst"])
    assert result.exit_code == 1, result.output
    assert result.output.splitlines() == [
        'new.rst:1: Unknown directive type "bogus".',
        "rst: failed",
        "docstrfmt: passed",
    ]
    assert calls == [(*DOCSTRFMT, "--check", str(project_root / "new.rst"))]


@pytest.mark.parametrize(
    ("staged", "working", "code"),
    [(FORMATTED_RST, UNFORMATTED_RST, 0), (UNFORMATTED_RST, FORMATTED_RST, 1)],
    ids=["good", "bad"],
)
def test_check_formats_staged_rst_with_the_staged_config(
    project_root: Path, staged: str, working: str, code: int
) -> None:
    """Runs docstrfmt (outside any repo) on the staged RST with the staged settings."""
    _ = (project_root / "pyproject.toml").write_text(DOCSTRFMT_PYPROJECT)
    doc = project_root / "doc.rst"
    _ = doc.write_text(staged)
    _ = capture("git", "init", "--quiet", cwd=project_root)
    _ = capture("git", "add", "doc.rst", "pyproject.toml", cwd=project_root)
    _ = doc.write_text(working)
    result = CliRunner().invoke(manager, ["check"])
    assert result.exit_code == code, result.output
    summary = f"docstrfmt: {'failed' if code else 'passed'}"
    assert result.output.splitlines()[-2:] == ["rst: passed", summary]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], PRETTIFY_RUFF),
        (["-y"], [PRETTIFY_YAML]),
        (["--rst"], [PRETTIFY_RST]),
        (["-y", "--rst"], [PRETTIFY_RST, PRETTIFY_YAML]),
        (["--all"], [*PRETTIFY_RUFF, PRETTIFY_RST, PRETTIFY_YAML]),
        (["-w", "pkg", "--all"], WHERE_CALLS),
        (["-w", "pyproject.toml", "--rst"], []),
    ],
    ids=["default", "yaml", "rst", "yaml-and-rst", "all", "where", "no-rst"],
)
def test_prettify_selects_formatters(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    expected: list[Call],
) -> None:
    """Runs ruff format, check --fix, and format again by default; others on request."""
    (project_root / "pkg").mkdir()
    recorder = _install(monkeypatch, project_root)
    recorder.tracked[project_root / "pkg"] = ["hooks.yml", "a.py", "notes.rst"]

    for name in recorder.tracked[project_root / "pkg"]:
        _ = (project_root / "pkg" / name).write_text("x")
    result = CliRunner().invoke(manager, ["prettify", *args])
    assert result.exit_code == 0, result.output
    assert recorder.calls == _resolve(expected, project_root)


def test_prettify_fails_when_a_fix_remains(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exits 1 when ruff can't fix everything."""
    recorder = _install(monkeypatch, project_root, {"ruff": 1})
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 1
    assert recorder.calls == PRETTIFY_RUFF
    assert result.output.splitlines() == [
        "ruff format: failed",
        "ruff check --fix: failed",
        "ruff format: failed",
    ]


@given(FILE_LISTS, FILE_LISTS)
@example(["a.py", "README.rst"], ["ci.yml", "x.yaml", "notes.txt", "a.py"])
def test_split_staged_splits_each_part(first: list[str], second: list[str]) -> None:
    """Buckets each name at most once."""
    staged = split_staged(*first, *second)
    parts = zip(split_staged(*first), split_staged(*second), strict=True)
    assert all(sum(name in bucket for bucket in staged) <= 1 for name in first + second)
    assert set(chain.from_iterable(staged)) <= {*first, *second}
    assert list(staged) == [a + b for a, b in parts]
