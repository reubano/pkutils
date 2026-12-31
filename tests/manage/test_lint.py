"""Tests the check, prettify, and lint commands."""

from __future__ import annotations

import os
import sys
from functools import partial
from itertools import chain
from os import environ, fsdecode, fspath
from pathlib import Path, PureWindowsPath
from subprocess import CalledProcessError
from typing import TYPE_CHECKING

import click
import msgspec
import pytest
from click.testing import CliRunner
from hypothesis import example, given

import manage
from manage._lint import (
    _Output,
    _run_checks,
    _run_formatter,
    _run_ruff,
    _split_staged,
)
from manage._project import CheckResult
from manage._run import StrPath, capture, run
from manage.cli import manager
from tests import (
    GIT,
    GIT_FATAL,
    PACKAGE,
    POSIX_ONLY,
    PROJECT_HEAD,
    PYPROJECT_FILE,
    README_FILE,
    RUFF,
)
from tests.strategies import FILE_LISTS

if TYPE_CHECKING:
    from manage._project import Project

LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="non-UTF-8 names")
RST = "rst"
MODULE_FILE = "a.py"
PKG_FOLDER = "pkg"

STAGED = (GIT, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
EXPORT = (GIT, "checkout-index", "--all")
LS_FILES = (GIT, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
RUFF_CHECK_ONLY = (RUFF, "check", "--no-fix", "--no-fix-only")
RUFF_FORMAT_CHECK = (RUFF, "format", "--check")
RUFF_PAIR = [(*RUFF_CHECK_ONLY, "--", "."), (*RUFF_FORMAT_CHECK, "--", ".")]
HOOKS = ".pre-commit-config.yaml"
YAMLFMT_CALL = ("yamlfmt", "-lint", "--", HOOKS)
DOCSTRFMT = ("docstrfmt", "--pyproject-config", PYPROJECT_FILE, "--ignore-cache")
DOCSTRFMT_CALL = (*DOCSTRFMT, "--check", "--", README_FILE)

STANDARD = [
    *RUFF_PAIR,
    RST,
    DOCSTRFMT_CALL,
    YAMLFMT_CALL,
    "docstrings",
    "deps",
    "escapes",
    ("actionlint",),
    ("zizmor", "--persona", "pedantic", ".github"),
    ("basedpyright",),
    ("basedpyright", "--verifytypes", PACKAGE, "--ignoreexternal"),
]

GOOD_PY = '"""A module."""\n'
BAD_PY = 'def f(a=1):\n    """\n    F.\n\n    Args:\n        a: A.\n    """\n'
UNUSED_IMPORT_PY = '"""A module."""\n\nimport os\n'
UNSPACED_PY = "a = 1\nif a:\n    b = 2\n"
UNFORMATTED_PY = "a=1\n"
UNFIXED_PY = "import os\n\na=1\n"
FORMATTED_PY = "a = 1\n"
UNFORMATTED_MD = "Title\n\n```python\na=1\n```\n"
LINK_FILE = "link.py"
OWN_FILE = "own.py"
LONG_NAME = "x" * 200
LINE_BREAK_FOLDER = "line\nbreak"
LINE_BREAK_FILE = "a\n.py"
LINE_BREAK_FILES = (LINE_BREAK_FILE, "b\n.py", "c\n.py")
REPLACEMENT_CHAR_FILE = "a\N{REPLACEMENT CHARACTER}.py"
REPLACEMENT_CHAR_LOOKALIKE = "abc.py"
UNDECODABLE_FILE = "bad\udcff.py"
UNDECODABLE_LINE_BREAK_FILE = "bad\udcff\n.py"
DASH_FOLDER = "-pkg"
DASH_FILES = ("-file.py", "-line\nbreak.py", f"{DASH_FOLDER}/{OWN_FILE}")
INLINE_ONLY = (LINE_BREAK_FOLDER, LINE_BREAK_FILE, UNDECODABLE_FILE)
INLINE_ONLY_RUNS = [(INLINE_ONLY[:2], ()), (INLINE_ONLY[2:], ())]
LISTED_ONLY = (".", OWN_FILE, REPLACEMENT_CHAR_FILE)
LISTED_ONLY_RUNS = [((), LISTED_ONLY)]
MIXED_RUNS = [(INLINE_ONLY[:2], LISTED_ONLY), (INLINE_ONLY[2:], ())]
SIGKILLED = -9
ABSENT = "absent"
LINK = "link"
REGULAR = "regular"
NON_UTF8_LINK = {b"bad\xff.py": LINK}
NON_UTF8_FILE = {b"bad\xff.py": REGULAR}
LINK_AND_LOOKALIKE = {
    **NON_UTF8_LINK,
    "bad\N{REPLACEMENT CHARACTER}.py".encode(): REGULAR,
}
PASSED = (0, "")
NOT_UTF8 = (1, "because it contains U+FFFD")
ASCII_LOCALE = {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
UNKNOWN_RUFF_SETTING = f"{PROJECT_HEAD}\n[tool.ruff]\nbogus = 1\n"
RUFF_READS_RETURN_SUFFIX = '[tool.ruff]\nextend-include = ["*.py\\r"]\n'
ZERO_CASTS = f"{PROJECT_HEAD}\n[tool.pkutils.escapes]\ncasts = 0\n"
RUFF_EXCLUDES_NAMED = f"{PROJECT_HEAD}\n[tool.ruff]\nforce-exclude = true\n"
RUFF_FIX_SETTINGS = ("fix = true", "fix-only = true")
RUFF_READS_IGNORED = "[tool.ruff]\nrespect-gitignore = false\n"
FORMATTED_YAML = "a: 1\n"
UNFORMATTED_YAML = "a:    1\n"
GENERATED_FOLDER = "generated/"
GENERATED_YAML = f"{GENERATED_FOLDER}foo.yaml"
GOOD_RST = "Title\n=====\n"
BAD_RST = ".. bogus::\n"

DOCSTRFMT_PYPROJECT = (
    f"{PROJECT_HEAD}\n[tool.docstrfmt]\nline-length = 88\npreserve-adornments = true\n"
)

FORMATTED_RST = "Title\n=====\n\nPart\n----\n\nSome text.\n"
UNFORMATTED_RST = "Title\n=====\n\nPart\n----\n\n* Some text.\n"

NAMED_MODULE = (
    "--config",
    'extend-exclude = ["{root}/pkg/a.py/*"]',
    "--",
    "{root}/pkg/a.py",
)

PRETTIFY_RUFF = [
    (RUFF, "format", *NAMED_MODULE),
    (RUFF, "check", "--fix", *NAMED_MODULE),
    (RUFF, "format", *NAMED_MODULE),
]

PRETTIFY_YAML = ("yamlfmt", "--", HOOKS)
PRETTIFY_RST = (*DOCSTRFMT, "--", README_FILE)
GIT_FAILED = "Command '['git', 'ls-files']' returned non-zero exit status 128."
NO_FINDINGS: list[str] = []

GIT_STDERR_ERROR = CalledProcessError(
    GIT_FATAL, [GIT, "ls-files"], stderr="fatal: no repo\n"
)

ACTIONS_CALLS = [("actionlint",), ("zizmor", "--persona", "pedantic", ".github")]
VERIFY_TYPES_CALLS = [("basedpyright", "--verifytypes", PACKAGE, "--ignoreexternal")]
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
    *PRETTIFY_RUFF,
    (*DOCSTRFMT, "--", "pkg/notes.rst"),
    ("yamlfmt", "--", "pkg/hooks.yml"),
]

Call = tuple[str, ...] | str


def _expand_arg(arg: StrPath) -> list[str]:
    """Reads a ruff arguments file arguments."""
    text = fspath(arg)
    is_file = text.startswith("@")
    return Path(text[1:]).read_text().splitlines() if is_file else [text]


class Recorder:
    """Records the tools ran and in-process checks called."""

    def __init__(self, root: Path, codes: dict[str, int] | None = None) -> None:
        self.root: Path = root
        self.codes: dict[str, int] = codes or {}
        self.calls: list[Call] = []
        self.cwds: list[Path | None] = []
        self.rst_paths: list[tuple[Path, ...]] = []
        self.docstring_paths: list[tuple[Path, ...]] = []
        self.tracked: dict[Path, list[str]] = {root: [HOOKS, README_FILE]}
        self.tree: Path | None = None

    def run(self, *args: StrPath, cwd: Path | None = None) -> int:
        """Records a tool run and returns its exit code."""
        assert cwd in {self.root, self.tree}
        texts = tuple(chain.from_iterable(map(_expand_arg, args)))
        self.calls.append(texts)
        self.cwds.append(cwd)
        return self.codes.get(texts[0], 0)

    def ls_files(self, *args: str, cwd: Path | None = None) -> str:
        """Lists the files git sees in ``cwd``."""
        assert args == LS_FILES
        assert cwd is not None
        return "".join(f"{name}\0" for name in self.tracked.get(cwd, []))

    def lint_rst(self, project: Project, *paths: Path, root: Path) -> list[str]:
        """Records an RST check and returns its issues."""
        assert project.root == root == self.root
        self.calls.append(RST)
        self.rst_paths.append(paths)
        return ["rst issue"] * self.codes.get(RST, 0)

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

    def lint_escapes(self, project: Project) -> CheckResult:
        """Records a kept-cast check and returns its result."""
        assert project.root == self.root
        self.calls.append("escapes")
        return CheckResult(failed=bool(self.codes.get("escapes", 0)))

    def lint_bounds(self, project: Project) -> CheckResult:
        """Records a bounds check and returns its result."""
        assert project.root == self.root
        self.calls.append("bounds")
        return CheckResult(failed=bool(self.codes.get("bounds", 0)))


@pytest.fixture
def project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Creates a project in a temp folder and runs from there."""
    _ = (tmp_path / PYPROJECT_FILE).write_text(PROJECT_HEAD)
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
    monkeypatch.setattr("manage._lint.lint_escapes", recorder.lint_escapes)
    monkeypatch.setattr("manage._lint.lint_bounds", recorder.lint_bounds)
    monkeypatch.setattr("manage._run.capture", recorder.ls_files)

    # the lister skips files missing from the working tree
    for tracked in recorder.tracked[root]:
        if not (path := root / tracked).exists():
            _ = path.write_text("x")

    return recorder


def _resolve(root: Path, *calls: Call) -> list[Call]:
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
            output = "".join(f"{name}\0" for name in staged)
        else:
            prefix = args[-1].removeprefix("--prefix=")
            assert args == (*EXPORT, f"--prefix={prefix}")
            assert prefix.endswith("/")
            recorder.tree = Path(prefix[:-1])
            output = ""

            for name, text in staged.items():
                path = recorder.tree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                _ = path.write_text(text)

        return output

    monkeypatch.setattr("manage._lint.capture", fake_capture)
    monkeypatch.setattr("manage._run.capture", fake_capture)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (click.ClickException("x not found"), "x not found"),
        (GIT_STDERR_ERROR, f"{GIT_FAILED} fatal: no repo"),
        (CalledProcessError(GIT_FATAL, [GIT, "ls-files"]), GIT_FAILED),
        (OSError(7, "Argument list too long"), "[Errno 7] Argument list too long"),
    ],
    ids=["aborted", "stderr", "no-stderr", "os-error"],
)
def test_run_checks_survives_a_failed_check(error: Exception, message: str) -> None:
    """Continues run after marking a failed/raised check (or helper tool)."""

    def broken() -> int:
        raise error

    assert list(_run_checks(("x", broken), (RUFF, lambda: 0))) == [
        _Output(f"x: {message}", err=True),
        _Output("x: failed", failed=True),
        _Output("ruff: passed"),
    ]


def test_run_checks_shows_an_unexpected_errors_traceback() -> None:
    """Shows where a check failed and then runs the next one."""

    def buggy() -> int:
        msg = "boom"
        raise RuntimeError(msg)

    message, *summaries = _run_checks(("x", buggy), (RUFF, lambda: 0))
    assert message.err
    assert message.text.startswith("x: Traceback (most recent call last):\n")
    assert "in buggy\n" in message.text
    assert message.text.endswith("\nRuntimeError: boom")
    assert summaries == [_Output("x: failed", failed=True), _Output("ruff: passed")]


def test_run_checks_runs_each_check_after_the_lines_before() -> None:
    """Runs a check after taking the earlier check's lines."""
    ran: list[str] = []

    def check(name: str) -> CheckResult:
        ran.append(name)
        return CheckResult((f"{name} issue",), failed=True)

    outputs = _run_checks(("a", lambda: check("a")), ("b", lambda: check("b")))
    assert next(outputs) == _Output("a issue")
    assert ran == ["a"]
    assert [output.text for output in outputs] == ["b issue", "a: failed", "b: failed"]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], RUFF_PAIR),
        (["--rst"], [RST, DOCSTRFMT_CALL]),
        (["-y"], [YAMLFMT_CALL]),
        (["-D"], ["docstrings"]),
        (["--deps"], ["deps"]),
        (["--escapes"], ["escapes"]),
        (["--bounds"], ["bounds"]),
        (["--actions"], ACTIONS_CALLS),
        (["--check-types"], [("basedpyright",)]),
        (["--verify-types"], VERIFY_TYPES_CALLS),
        (["--rst", "--deps"], [RST, DOCSTRFMT_CALL, "deps"]),
        (["--all"], STANDARD),
        (["--all", "--bounds"], [*STANDARD, "bounds"]),
    ],
    ids=[
        "default",
        "rst",
        "yaml",
        "docstrings",
        "deps",
        "escapes",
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
    assert recorder.calls == _resolve(project_root, *expected)
    assert result.output.endswith("passed\n")


def test_lint_runs_every_check_after_a_failure(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs the rest after failures, summarizes each, and exits 1."""
    recorder = _install(monkeypatch, project_root, {RST: 2, "actionlint": 1})
    result = CliRunner().invoke(manager, ["lint", "--rst", "--actions", "--deps"])
    assert result.exit_code == 1
    assert recorder.calls == _resolve(
        project_root, RST, DOCSTRFMT_CALL, "deps", *ACTIONS_CALLS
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
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scopes ruff, basedpyright, docstrings, and the RST/YAML checks to -w."""
    docs, pkg = project_root / "docs", project_root / PKG_FOLDER
    (docs / "api").mkdir(parents=True)
    pkg.mkdir()
    readme, hooks = project_root / README_FILE, project_root / HOOKS
    outside = tmp_path_factory.mktemp("outside").resolve() / "e.yml"
    _ = outside.write_text("x")
    recorder = _install(monkeypatch, project_root)
    recorder.tracked[docs] = ["api/a.rst", "b.rst", "conf.py", "api/c.yml", "d.yaml"]

    for path in recorder.tracked[docs]:
        _ = (docs / path).write_text("x")

    where = ["-w", "docs", "-w", README_FILE, "-w", PKG_FOLDER, "-w", HOOKS]
    args = ["lint", *where, "-w", str(outside), "--check-types", "--rst"]
    result = CliRunner().invoke(manager, [*args, "--all"])
    assert result.exit_code == 0, result.output
    targets = tuple(map(str, (docs, readme, pkg, hooks, outside)))
    yaml = ("docs/api/c.yml", "docs/d.yaml", HOOKS, str(outside))
    rst = (docs / "api" / "a.rst", docs / "b.rst", readme)
    assert recorder.calls[:6] == [
        (*RUFF_CHECK_ONLY, "--", *targets),
        (*RUFF_FORMAT_CHECK, "--", *targets),
        RST,
        (*DOCSTRFMT, "--check", "--", "docs/api/a.rst", "docs/b.rst", README_FILE),
        ("yamlfmt", "-lint", "--", *yaml),
        "docstrings",
    ]
    assert ("basedpyright", *targets) in recorder.calls
    assert recorder.rst_paths == [rst]
    assert recorder.docstring_paths == [(docs, readme, pkg, hooks, outside)]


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
        MODULE_FILE: GOOD_PY,
        README_FILE: GOOD_RST,
        "notes.txt": "",
        "pkg/b.py": "",
        HOOKS: "",
        ".github/ci.yml": "",
    }
    _stage(monkeypatch, recorder, staged)
    result = CliRunner().invoke(manager, ["check"])
    assert result.exit_code == 0, result.output
    assert recorder.calls == [
        (*RUFF_CHECK_ONLY, "--", MODULE_FILE, "pkg/b.py"),
        (*DOCSTRFMT, "--check", "--", README_FILE),
        ("yamlfmt", "-lint", "--", HOOKS, ".github/ci.yml"),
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
        ({MODULE_FILE: GOOD_PY}, {RUFF: 1}, STAGED_RUFF_FAILED),
        ({MODULE_FILE: BAD_PY}, {}, STAGED_DOCSTRINGS_FAILED),
        ({README_FILE: BAD_RST}, {}, STAGED_RST_FAILED),
        ({README_FILE: GOOD_RST}, {"docstrfmt": 1}, STAGED_DOCSTRFMT_FAILED),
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
    assert result.output == "No staged Python, RST, or YAML files to check\n"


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
    module = project_root / MODULE_FILE
    _ = module.write_text(staged)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    _ = capture(GIT, "add", MODULE_FILE, PYPROJECT_FILE, cwd=project_root)
    _ = module.write_text(working)
    result = CliRunner().invoke(manager, ["check"])
    assert result.exit_code == code, result.output
    assert f"{check}: {'failed' if code else 'passed'}" in result.output.splitlines()


def test_lint_rst_skips_deleted_and_checks_untracked_files(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checks an untracked RST file and skips a tracked one deleted from the tree."""
    _ = (project_root / "gone.rst").write_text(GOOD_RST)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    _ = capture(GIT, "add", "gone.rst", cwd=project_root)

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
    assert calls == [(*DOCSTRFMT, "--check", "--", "new.rst")]


@pytest.mark.parametrize(
    ("staged", "working", "code"),
    [(FORMATTED_RST, UNFORMATTED_RST, 0), (UNFORMATTED_RST, FORMATTED_RST, 1)],
    ids=["good", "bad"],
)
def test_check_formats_staged_rst_with_the_staged_config(
    project_root: Path, staged: str, working: str, code: int
) -> None:
    """Runs docstrfmt (outside any repo) on the staged RST with the staged settings."""
    _ = (project_root / PYPROJECT_FILE).write_text(DOCSTRFMT_PYPROJECT)
    doc = project_root / "doc.rst"
    _ = doc.write_text(staged)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    _ = capture(GIT, "add", "doc.rst", PYPROJECT_FILE, cwd=project_root)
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
        (["-w", PKG_FOLDER, "--all"], WHERE_CALLS),
        (["-w", PYPROJECT_FILE, "--rst"], []),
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
    (project_root / PKG_FOLDER).mkdir()
    recorder = _install(monkeypatch, project_root)
    recorder.tracked[project_root / PKG_FOLDER] = [
        "hooks.yml",
        MODULE_FILE,
        "notes.rst",
    ]

    for path in recorder.tracked[project_root / PKG_FOLDER]:
        _ = (project_root / PKG_FOLDER / path).write_text(UNFIXED_PY)

    result = CliRunner().invoke(manager, ["prettify", *args])
    assert result.exit_code == 0, result.output
    assert recorder.calls == _resolve(project_root, *expected)


def test_prettify_fails_when_a_fix_remains(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exits 1 when ruff can't fix everything."""
    (project_root / PKG_FOLDER).mkdir()
    _ = (project_root / PKG_FOLDER / MODULE_FILE).write_text(UNFIXED_PY)
    recorder = _install(monkeypatch, project_root, {RUFF: 1})
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 1
    assert recorder.calls == _resolve(project_root, *PRETTIFY_RUFF)
    assert result.output.splitlines() == [
        "ruff format: failed",
        "ruff check --fix: failed",
        "spacing: passed",
        "ruff format: failed",
    ]


@pytest.mark.parametrize(
    ("setting", "args", "name"),
    [
        ('extend-include = ["*.txt"]', [], "d.txt"),
        ('extend-exclude = ["_docs"]', ["-w", "_docs/b.py"], "_docs/b.py"),
    ],
    ids=["extend-include", "excluded-where"],
)
def test_lint_lets_ruff_choose_its_files(
    project_root: Path,
    capfd: pytest.CaptureFixture[str],
    setting: str,
    args: list[str],
    name: str,
) -> None:
    """Reports the files that ruff's own settings add, and an excluded one -w names."""
    pyproject = f"{PROJECT_HEAD}\n[tool.ruff]\n{setting}\n"
    _ = (project_root / PYPROJECT_FILE).write_text(pyproject)
    path = project_root / name
    path.parent.mkdir(exist_ok=True)
    _ = path.write_text(UNUSED_IMPORT_PY)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    result = CliRunner().invoke(manager, ["lint", *args])
    assert result.exit_code == 1
    assert result.output.splitlines()[0] == "ruff check: failed"
    assert path.name in capfd.readouterr().out


@POSIX_ONLY
@pytest.mark.parametrize(
    ("args", "name", "source"),
    [
        ([], MODULE_FILE, UNSPACED_PY),
        ([], MODULE_FILE, UNFORMATTED_PY),
        ([], MODULE_FILE, UNUSED_IMPORT_PY),
        (["--all"], MODULE_FILE, UNSPACED_PY),
        (["--all"], MODULE_FILE, UNFORMATTED_PY),
        (["--all"], MODULE_FILE, UNUSED_IMPORT_PY),
        (["--all"], "a.yml", UNFORMATTED_YAML),
        (["--all"], README_FILE, UNFORMATTED_RST),
        ([], "a.md", UNFORMATTED_MD),
        ([], "*.py", UNFORMATTED_PY),
        ([], "?wn.py", UNFORMATTED_PY),
        ([], "l[x].py", UNFORMATTED_PY),
        ([], "l{x}.py", UNFORMATTED_PY),
        ([], "l\\x.py", UNFORMATTED_PY),
        ([], "o,n.py", UNFORMATTED_PY),
        ([], "o\rn.py", UNFORMATTED_PY),
        ([], 'o"n.py', UNFORMATTED_PY),
        ([], "o\x7fn.py", UNFORMATTED_PY),
    ],
    ids=[
        "spacing",
        "ruff-format",
        "ruff-fix",
        "all-spacing",
        "all-ruff-format",
        "all-ruff-fix",
        "all-yamlfmt",
        "all-docstrfmt",
        "markdown",
        "star",
        "question-mark",
        "brackets",
        "braces",
        "backslash",
        "comma",
        "carriage-return",
        "quote",
        "delete",
    ],
)
def test_prettify_leaves_links_outside_target_alone(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    args: list[str],
    name: str,
    source: str,
) -> None:
    """Formats the project's own files, except ones behind a symlink."""
    outside = tmp_path_factory.mktemp("outside") / name
    _ = outside.write_text(source)
    (project_root / name).symlink_to(outside)
    module = project_root / OWN_FILE
    _ = module.write_text(UNFORMATTED_PY)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    _ = capture(GIT, "add", ".", cwd=project_root)
    result = CliRunner().invoke(manager, ["prettify", *args])
    assert result.exit_code == 0, result.output
    assert outside.read_text() == source
    assert module.read_text() == FORMATTED_PY


@POSIX_ONLY
@pytest.mark.parametrize(
    ("repo", "ignored", "settings"),
    [("nested", "", ""), (".", f"{LINK_FILE}\n", RUFF_READS_IGNORED)],
    ids=["nested-repo", "ignored"],
)
def test_prettify_leaves_links_git_omits_alone(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    repo: str,
    ignored: str,
    settings: str,
) -> None:
    """Skips the links that ruff sees but the project's repo doesn't list."""
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(UNFORMATTED_PY)
    _ = (project_root / PYPROJECT_FILE).write_text(f"{PROJECT_HEAD}\n{settings}")
    _ = (project_root / ".gitignore").write_text(ignored)
    folder = project_root / repo
    folder.mkdir(exist_ok=True)

    for path in {project_root, folder}:
        _ = capture(GIT, "init", "--quiet", cwd=path)

    (folder / LINK_FILE).symlink_to(outside)
    module = folder / OWN_FILE
    _ = module.write_text(UNFORMATTED_PY)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 0, result.output
    assert outside.read_text() == UNFORMATTED_PY
    assert module.read_text() == FORMATTED_PY


@POSIX_ONLY
@pytest.mark.parametrize(
    "target",
    ["{outside}", "missing.py", LINK_FILE],
    ids=["folder", "dangling", "looped"],
)
def test_prettify_skips_links_without_a_file(
    project_root: Path, tmp_path_factory: pytest.TempPathFactory, target: str
) -> None:
    """Formats the project's own file next to a link that ruff can't read."""
    folder = tmp_path_factory.mktemp("outside")
    outside = folder / MODULE_FILE
    _ = outside.write_text(UNFORMATTED_PY)
    (project_root / LINK_FILE).symlink_to(target.format(outside=folder))
    module = project_root / OWN_FILE
    _ = module.write_text(UNFORMATTED_PY)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 0, result.output
    assert outside.read_text() == UNFORMATTED_PY
    assert module.read_text() == FORMATTED_PY


@POSIX_ONLY
@pytest.mark.parametrize(
    ("before", "after"),
    [(ABSENT, LINK), (REGULAR, LINK), (LINK, REGULAR)],
    ids=["added", "file-to-link", "link-to-file"],
)
def test_prettify_sees_links_swapped_between_runs(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    after: str,
) -> None:
    """Skips or formats a path by its state when each ruff run starts."""
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(UNFORMATTED_PY)
    path, replacement = project_root / LINK_FILE, project_root / "replacement"
    commands: list[StrPath] = []

    for place, kind in ((path, before), (replacement, after)):
        if kind == LINK:
            place.symlink_to(outside)
        elif kind == REGULAR:
            _ = place.write_text(UNFORMATTED_PY)

    def run_and_swap(*args: StrPath, cwd: Path | None = None) -> int:
        code = run(*args, cwd=cwd)

        if not commands:
            _ = replacement.replace(path)

        commands.append(args[1])
        return code

    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    monkeypatch.setattr("manage._lint.run", run_and_swap)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 0, result.output
    assert commands == ["format", "check", "format"]
    assert outside.read_text() == UNFORMATTED_PY
    assert path.is_symlink() == (after == LINK)
    assert path.read_text() == (UNFORMATTED_PY if after == LINK else FORMATTED_PY)


@POSIX_ONLY
@pytest.mark.parametrize("step", ["format", "check"])
@pytest.mark.parametrize(
    ("where", "name"),
    [
        (".", OWN_FILE),
        ("{name}", OWN_FILE),
        ("../root/{name}", OWN_FILE),
        ("{root}/{name}", OWN_FILE),
        ("{name}", "l[x].py"),
        (".", LINE_BREAK_FILE),
        ("{name}", LINE_BREAK_FILE),
    ],
    ids=[
        "reported",
        "relative",
        "parent",
        "absolute",
        "brackets",
        "reported-line-break",
        "relative-line-break",
    ],
)
def test_ruff_skips_a_file_swapped_for_a_folder(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    where: str,
    name: str,
) -> None:
    """Keeps the contents of a folder that replaces a file just before ruff starts."""
    outside, folder = project_root / MODULE_FILE, project_root / "folder"
    root = project_root / "root"
    path = root / name

    for parent in (folder, root):
        parent.mkdir()

    for source in (path, outside, folder / OWN_FILE):
        _ = source.write_text(UNFIXED_PY)

    (folder / LINK_FILE).symlink_to(outside)

    def swap_and_run(*args: StrPath, cwd: Path | None = None) -> int:
        _ = path.rename(project_root / "backup.py")
        _ = folder.rename(path)
        return run(*args, cwd=cwd)

    monkeypatch.setattr("manage._lint.run", swap_and_run)
    target = Path(where.format(root=root, name=name))
    is_format = step == "format"
    assert _run_ruff(root, target, fix=True, use_formatter=is_format) == 0
    assert (path / OWN_FILE).read_text() == UNFIXED_PY
    assert outside.read_text() == UNFIXED_PY


@POSIX_ONLY
@pytest.mark.parametrize("use_formatter", [True, False], ids=["format", "check"])
@pytest.mark.parametrize(
    ("name", "undecodable"),
    [
        (OWN_FILE, UNDECODABLE_FILE),
        (LINE_BREAK_FILE, UNDECODABLE_LINE_BREAK_FILE),
    ],
    ids=["same-batch", "later-batch"],
)
def test_ruff_refuses_a_non_utf8_name_before_changing_a_file(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    undecodable: str,
    *,
    use_formatter: bool,
) -> None:
    """Changes no file when any path it's given isn't valid UTF-8."""
    monkeypatch.setattr("manage._lint._MAX_BATCH_PATHS", 1)
    module = project_root / name
    _ = module.write_text(UNFIXED_PY)
    paths = map(Path, (name, undecodable))

    with pytest.raises(click.ClickException, match=r"bad\\udcff.*isn't valid UTF-8"):
        _ = _run_ruff(project_root, *paths, fix=True, use_formatter=use_formatter)

    assert module.read_text() == UNFIXED_PY


@POSIX_ONLY
@pytest.mark.parametrize(
    ("codes", "expected"),
    [([2, 1], 2), ([SIGKILLED, 0], SIGKILLED)],
    ids=["early-failure", "killed"],
)
def test_ruff_runs_every_batch_and_keeps_a_failure(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    codes: list[int],
    expected: int,
) -> None:
    """Runs every batch, guards each file it names, and keeps a failed run's code."""
    monkeypatch.setattr("manage._lint._MAX_BATCH_PATHS", 2)
    files = [OWN_FILE, *LINE_BREAK_FILES]
    calls: list[list[str]] = []

    for name in files:
        _ = (project_root / name).write_text(UNFORMATTED_PY)

    def run_and_record(*args: StrPath, cwd: Path | None = None) -> int:
        calls.append(list(chain.from_iterable(map(_expand_arg, args))))
        assert run(*args, cwd=cwd) == 0
        return codes[len(calls) - 1]

    monkeypatch.setattr("manage._lint.run", run_and_record)
    paths = map(Path, files)
    code = _run_ruff(project_root, *paths, fix=True, use_formatter=True)
    assert code == expected
    assert len(calls) == len(codes)

    named = [[arg for arg in call if arg in files] for call in calls]
    assert sorted(chain.from_iterable(named)) == sorted(files)
    assert [call.count("--config") for call in calls] == list(map(len, named))
    assert {(project_root / name).read_text() for name in files} == {FORMATTED_PY}


@POSIX_ONLY
@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (INLINE_ONLY, INLINE_ONLY_RUNS),
        (LISTED_ONLY, LISTED_ONLY_RUNS),
        ((*LISTED_ONLY, *INLINE_ONLY), MIXED_RUNS),
        ((), []),
    ],
    ids=["inline", "listed", "mixed", "empty"],
)
def test_ruff_batches_only_the_names_its_file_cannot_hold(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    paths: tuple[str, ...],
    expected: list[tuple[tuple[str, ...], tuple[str, ...]]],
) -> None:
    """Gives every read-only run a path and link exclusions."""
    monkeypatch.setattr("manage._lint._MAX_BATCH_PATHS", 2)
    (project_root / LINE_BREAK_FOLDER).mkdir()
    link = project_root / LINK_FILE
    link.symlink_to(MODULE_FILE)
    report = msgspec.json.encode([{"filename": fspath(link)}]).decode()
    excludes = ("--config", f'extend-exclude = ["{link}"]')
    command = [[arg] for arg in RUFF_FORMAT_CHECK]
    calls: list[list[list[str]]] = []

    def fake_report(*_args: Path, use_formatter: bool) -> str:
        assert use_formatter
        return report

    def fake_run(*args: StrPath, cwd: Path | None = None) -> int:
        assert cwd == project_root
        calls.append(list(map(_expand_arg, args)))
        return 0

    monkeypatch.setattr("manage._lint._get_ruff_report", fake_report)
    monkeypatch.setattr("manage._lint.run", fake_run)
    assert _run_ruff(project_root, *map(Path, paths), use_formatter=True) == 0
    assert calls == [
        [*command, [*excludes, "--", *listed], *([name] for name in inline)]
        for inline, listed in expected
    ]


def test_formatter_uses_forward_slashes_for_windows_paths(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass names that match yamlfmt exclusions even on Windows."""
    path = PureWindowsPath("generated/a.yaml")

    def fake_paths(*_args: object, **_kwargs: object) -> list[PureWindowsPath]:
        return [path]

    monkeypatch.setattr("manage._lint.gen_lint_paths", fake_paths)

    def fake_run(*args: StrPath, cwd: Path | None = None) -> int:
        assert cwd == project_root
        assert args[-1] == "generated/a.yaml"
        return 0

    monkeypatch.setattr("manage._lint.run", fake_run)
    assert _run_formatter(("yamlfmt",), ["*.yaml"], project_root) == 0


@pytest.mark.parametrize(
    ("codes", "expected"),
    [([2, 1], 2), ([0, 1], 1), ([SIGKILLED, 0], SIGKILLED)],
    ids=["early-failure", "late-failure", "killed"],
)
def test_run_formatter_runs_every_batch_and_keeps_a_failure(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    codes: list[int],
    expected: int,
) -> None:
    """Splits the files between runs, and keeps a failed run's code."""
    monkeypatch.setattr("manage._lint._MAX_BATCH_PATHS", 2)
    names = ("a.yml", "b.yml", "c.yml")
    calls: list[Call] = []

    for name in names:
        _ = (project_root / name).write_text(UNFORMATTED_YAML)

    def fake_run(*args: StrPath, cwd: Path | None = None) -> int:
        assert cwd == project_root
        calls.append(tuple(fspath(arg) for arg in args))
        return codes[len(calls) - 1]

    monkeypatch.setattr("manage._lint.run", fake_run)
    tool = ("yamlfmt",)
    code = _run_formatter(tool, ["*.yml"], project_root, *names, flag="-lint")
    assert code == expected
    command = (*tool, "-lint", "--")
    assert calls == [(*command, *names[:2]), (*command, *names[2:])]


@pytest.mark.parametrize(
    ("args", "excluded", "code"),
    [
        (["check"], GENERATED_FOLDER, 0),
        (["check"], GENERATED_YAML, 0),
        (["check"], "other/", 1),
        (["lint", "-y"], GENERATED_FOLDER, 0),
        (["lint", "-y"], GENERATED_YAML, 0),
        (["lint", "-y"], "other/", 1),
        (["lint", "-y", "-w", GENERATED_FOLDER], GENERATED_FOLDER, 0),
        (["prettify", "-y"], GENERATED_FOLDER, 0),
        (["prettify", "-y"], GENERATED_YAML, 0),
        (["prettify", "-y", "-w", GENERATED_FOLDER], GENERATED_FOLDER, 0),
    ],
    ids=[
        "check-folder",
        "check-file",
        "check-unrelated",
        "lint-folder",
        "lint-file",
        "lint-unrelated",
        "lint-where",
        "prettify-folder",
        "prettify-file",
        "prettify-where",
    ],
)
def test_yamlfmt_skips_only_excluded_files(
    project_root: Path, args: list[str], excluded: str, code: int
) -> None:
    """Follows yamlfmt's own exclusions, and never changes an excluded file."""
    _ = (project_root / ".yamlfmt").write_text(f"exclude:\n  - {excluded}\n")
    path = project_root / GENERATED_YAML
    path.parent.mkdir()
    _ = path.write_text(UNFORMATTED_YAML)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    _ = capture(GIT, "add", "--all", cwd=project_root)
    result = CliRunner().invoke(manager, args)
    assert result.exit_code == code, result.output
    assert path.read_text() == UNFORMATTED_YAML


@pytest.mark.parametrize(
    ("name", "tool", "clean", "unclean"),
    [
        ("-file.yaml", "yamlfmt", FORMATTED_YAML, UNFORMATTED_YAML),
        ("-file.rst", "docstrfmt", FORMATTED_RST, UNFORMATTED_RST),
        ("-file.py", "ruff check", GOOD_PY, UNUSED_IMPORT_PY),
    ],
    ids=["yaml", "rst", "python"],
)
def test_check_reads_a_leading_dash_name(
    project_root: Path, name: str, tool: str, clean: str, unclean: str
) -> None:
    """Checks a staged file whose name looks like an option."""
    _ = (project_root / PYPROJECT_FILE).write_text(DOCSTRFMT_PYPROJECT)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)

    for source, code, status in ((clean, 0, "passed"), (unclean, 1, "failed")):
        _ = (project_root / name).write_text(source)
        _ = capture(GIT, "add", "--all", cwd=project_root)
        result = CliRunner().invoke(manager, ["check"])
        assert result.exit_code == code, result.output
        assert f"{tool}: {status}" in result.output.splitlines()


@POSIX_ONLY
def test_ruff_fixes_leading_dash_names(
    project_root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Formats files and a folder that look like options, but not a link's target."""
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    folder = project_root / DASH_FOLDER
    folder.mkdir()
    (folder / LINK_FILE).symlink_to(outside)
    files = [project_root / name for name in DASH_FILES]

    for path in (outside, *files):
        _ = path.write_text(UNFORMATTED_PY)

    format_paths = partial(
        _run_ruff,
        project_root,
        *map(Path, (*DASH_FILES[:2], DASH_FOLDER)),
        use_formatter=True,
    )
    assert format_paths() == 1
    assert format_paths(fix=True) == 0
    assert {path.read_text() for path in files} == {FORMATTED_PY}
    assert outside.read_text() == UNFORMATTED_PY
    assert format_paths() == 0


@POSIX_ONLY
@pytest.mark.parametrize(
    ("command", "top", "kind"),
    [
        ("prettify", LONG_NAME, LINK),
        ("lint", LONG_NAME, LINK),
        ("prettify", LONG_NAME, REGULAR),
        ("prettify", LINE_BREAK_FOLDER, REGULAR),
        ("check", LONG_NAME, LINK),
    ],
    ids=["visited", "ignored", "regular-files", "line-break", "staged"],
)
def test_ruff_runs_with_more_files_than_arguments_fit(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    command: str,
    top: str,
    kind: str,
) -> None:
    """Handles links and files whose paths don't fit on a command line."""
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(UNFORMATTED_PY)
    ignored = f"{top}/\n" if command == "lint" else ""
    _ = (project_root / ".gitignore").write_text(ignored)
    folder = project_root / top / LONG_NAME / LONG_NAME
    folder.mkdir(parents=True)
    path_size = len(fspath(folder.relative_to(project_root)))

    for number in range(os.sysconf("SC_ARG_MAX") // path_size + 1):
        path = folder / f"{number}.py"

        if kind == LINK:
            path.symlink_to(outside)
        else:
            _ = path.write_text(UNFORMATTED_PY)

    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    _ = capture(GIT, "add", "--all", cwd=project_root)
    result = CliRunner().invoke(manager, [command])
    assert result.exit_code == 0, result.output
    assert outside.read_text() == UNFORMATTED_PY
    sources = {path.read_text() for path in folder.iterdir()}
    assert sources == {UNFORMATTED_PY if kind == LINK else FORMATTED_PY}


@POSIX_ONLY
@pytest.mark.parametrize(
    ("step", "edited"),
    [("format", UNFORMATTED_PY), ("check", UNUSED_IMPORT_PY)],
    ids=["format", "check"],
)
def test_prettify_keeps_an_outside_edit_between_runs(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    edited: str,
) -> None:
    """Leaves a link's clean target alone when it's edited after the dry run."""
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(FORMATTED_PY)
    (project_root / LINK_FILE).symlink_to(outside)
    module = project_root / OWN_FILE
    _ = module.write_text(UNFIXED_PY)

    def edit_and_run(*args: StrPath, cwd: Path | None = None) -> int:
        if args[1] == step:
            _ = outside.write_text(edited)

        return run(*args, cwd=cwd)

    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    monkeypatch.setattr("manage._lint.run", edit_and_run)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 0, result.output
    assert outside.read_text() == edited
    assert (project_root / LINK_FILE).readlink() == outside
    assert module.read_text() == FORMATTED_PY


@POSIX_ONLY
@pytest.mark.parametrize("setting", RUFF_FIX_SETTINGS)
def test_lint_keeps_an_outside_edit_despite_fix_settings(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
) -> None:
    """Applies no fix to a clean project whose link target changes mid-run."""
    pyproject = f"{PROJECT_HEAD}\n[tool.ruff]\n{setting}\n"
    _ = (project_root / PYPROJECT_FILE).write_text(pyproject)
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(FORMATTED_PY)
    (project_root / LINK_FILE).symlink_to(outside)

    def edit_and_run(*args: StrPath, cwd: Path | None = None) -> int:
        if args[1] == "check":
            _ = outside.write_text(UNUSED_IMPORT_PY)

        return run(*args, cwd=cwd)

    monkeypatch.setattr("manage._lint.run", edit_and_run)
    _ = CliRunner().invoke(manager, ["lint"])
    assert outside.read_text() == UNUSED_IMPORT_PY


def test_prettify_shows_totals_for_a_clean_project(
    project_root: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """Shows ruff's totals when there is nothing to fix."""
    _ = (project_root / MODULE_FILE).write_text(FORMATTED_PY)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 0, result.output
    formatted = "1 file already formatted"
    totals = [formatted, "All checks passed!", formatted]
    assert capfd.readouterr().out.splitlines() == totals


@POSIX_ONLY
@pytest.mark.parametrize(
    ("name", "settings"),
    [(f"own\n{LINK_FILE}", ""), (f"{LINK_FILE}\r", RUFF_READS_RETURN_SUFFIX)],
    ids=["newline", "trailing-return"],
)
def test_prettify_formats_a_name_with_a_line_break(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    name: str,
    settings: str,
) -> None:
    """Formats the file rather than the link that part of its name matches."""
    _ = (project_root / PYPROJECT_FILE).write_text(f"{PROJECT_HEAD}\n{settings}")
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(UNFORMATTED_PY)
    (project_root / LINK_FILE).symlink_to(outside)
    modules = (project_root / name, project_root / OWN_FILE)

    for module in modules:
        _ = module.write_text(UNFORMATTED_PY)

    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 0, result.output
    assert outside.read_text() == UNFORMATTED_PY
    assert {module.read_text() for module in modules} == {FORMATTED_PY}


@POSIX_ONLY
def test_prettify_follows_only_the_link_where_names(
    project_root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Formats a named link's target and a named folder's files, but not its links."""
    outside = tmp_path_factory.mktemp("outside")
    named, unnamed = outside / "named.py", outside / "unnamed.py"
    (folder := project_root / PKG_FOLDER).mkdir()
    module = folder / OWN_FILE

    for path in (named, unnamed, module):
        _ = path.write_text(UNFORMATTED_PY)

    (project_root / LINK_FILE).symlink_to(named)
    (folder / LINK_FILE).symlink_to(unnamed)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    args = ["prettify", "-w", PKG_FOLDER, "-w", LINK_FILE]
    result = CliRunner().invoke(manager, args)
    assert result.exit_code == 0, result.output
    assert unnamed.read_text() == UNFORMATTED_PY
    assert {named.read_text(), module.read_text()} == {FORMATTED_PY}


@LINUX_ONLY
@pytest.mark.parametrize(
    ("kinds", "ignored", "outcome"),
    [
        (NON_UTF8_LINK, "*.py\n", PASSED),
        (NON_UTF8_LINK, "", NOT_UTF8),
        (NON_UTF8_FILE, "", NOT_UTF8),
        (LINK_AND_LOOKALIKE, "", NOT_UTF8),
    ],
    ids=["ignored", "link", "regular-file", "look-alike"],
)
def test_prettify_fails_only_on_a_non_utf8_name_ruff_visits(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    kinds: dict[bytes, str],
    ignored: str,
    outcome: tuple[int, str],
) -> None:
    """Leaves the outside file alone when ruff can't report a file's real name."""
    code, message = outcome
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(UNFORMATTED_PY)
    _ = (project_root / ".gitignore").write_text(ignored)

    for name, kind in kinds.items():
        path = project_root / fsdecode(name)

        if kind == LINK:
            path.symlink_to(outside)
        else:
            _ = path.write_text(UNFORMATTED_PY)

    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == code, result.output
    assert message in result.stderr
    assert outside.read_text() == UNFORMATTED_PY


@POSIX_ONLY
def test_prettify_reads_utf8_names_under_an_ascii_locale(
    project_root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Formats files but not links when their names aren't ASCII."""
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(UNFORMATTED_PY)
    (project_root / "café.py").symlink_to(outside)
    module = project_root / "naïve.py"
    _ = module.write_text(UNFORMATTED_PY)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    package_root = fspath(Path(manage.__file__).parents[1])
    env = {**environ, **ASCII_LOCALE, "PYTHONPATH": package_root}
    args = (sys.executable, "-m", "manage", "prettify")
    assert run(*args, env=env, cwd=project_root) == 0
    assert outside.read_text() == UNFORMATTED_PY
    assert module.read_text() == FORMATTED_PY


@POSIX_ONLY
@pytest.mark.parametrize("setting", RUFF_FIX_SETTINGS)
def test_lint_dry_run_ignores_fix_settings(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
) -> None:
    """Fails on a finding without applying the fixes that ruff's settings turn on."""
    pyproject = f"{PROJECT_HEAD}\n[tool.ruff]\n{setting}\n"
    _ = (project_root / PYPROJECT_FILE).write_text(pyproject)
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(UNUSED_IMPORT_PY)
    (project_root / LINK_FILE).symlink_to(outside)
    module = project_root / OWN_FILE
    _ = module.write_text(UNUSED_IMPORT_PY)
    sources: list[str] = []

    def read_and_run(*args: StrPath, cwd: Path | None = None) -> int:
        sources.append(module.read_text())
        return run(*args, cwd=cwd)

    monkeypatch.setattr("manage._lint.run", read_and_run)
    result = CliRunner().invoke(manager, ["lint"])
    assert result.exit_code == 1, result.output
    assert sources[0] == UNUSED_IMPORT_PY
    assert module.read_text() == UNUSED_IMPORT_PY
    assert outside.read_text() == UNUSED_IMPORT_PY


@POSIX_ONLY
@pytest.mark.parametrize("kind", [REGULAR, LINK])
@pytest.mark.parametrize("setting", RUFF_FIX_SETTINGS)
def test_check_ignores_fix_settings(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    setting: str,
    kind: str,
) -> None:
    """Reports a staged finding without changing the file a staged link points to."""
    pyproject = f"{PROJECT_HEAD}\n[tool.ruff]\n{setting}\n"
    _ = (project_root / PYPROJECT_FILE).write_text(pyproject)
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(UNUSED_IMPORT_PY)
    module = project_root / MODULE_FILE

    if kind == LINK:
        module.symlink_to(outside)
    else:
        _ = module.write_text(UNUSED_IMPORT_PY)

    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    _ = capture(GIT, "add", MODULE_FILE, PYPROJECT_FILE, cwd=project_root)
    result = CliRunner().invoke(manager, ["check"])
    assert outside.read_text() == UNUSED_IMPORT_PY
    assert result.exit_code == 1, result.output
    assert "ruff check: failed" in result.output


def test_prettify_excludes_no_lookalike_of_a_replacement_char(
    project_root: Path,
) -> None:
    """Fixes a named file whose folder matches another name except for U+FFFD."""
    _ = (project_root / PYPROJECT_FILE).write_text(RUFF_EXCLUDES_NAMED)
    (folder := project_root / REPLACEMENT_CHAR_LOOKALIKE).mkdir()
    modules = (project_root / REPLACEMENT_CHAR_FILE, folder / OWN_FILE)

    for module in modules:
        _ = module.write_text(UNUSED_IMPORT_PY)

    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    args = chain.from_iterable(("-w", fspath(module)) for module in modules)
    result = CliRunner().invoke(manager, ["prettify", *args])
    assert result.exit_code == 0, result.output
    assert {module.read_text() for module in modules} == {GOOD_PY}


def test_prettify_stops_ruff_on_invalid_settings(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shows ruff's error, and formats nothing, when its settings are invalid."""
    _ = (project_root / PYPROJECT_FILE).write_text(UNKNOWN_RUFF_SETTING)
    recorder = _install(monkeypatch, project_root)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 1
    assert "unknown field `bogus`" in result.stderr
    assert recorder.calls == []


@pytest.mark.parametrize(
    ("report", "message"),
    [
        ('[{"filename": "/gone.py"}]', "a path that doesn't exist: '/gone.py'"),
        ('[{"filename": "/bad\ufffd.py"}]', "because it contains U+FFFD"),
        ("oops", "an unreadable report"),
        ("{}", "an unreadable report"),
    ],
    ids=["unknown-path", "undecodable-path", "not-json", "not-a-list"],
)
def test_prettify_stops_ruff_on_a_bad_report(
    project_root: Path, monkeypatch: pytest.MonkeyPatch, report: str, message: str
) -> None:
    """Formats nothing when ruff's report can't show which files are links."""
    recorder = _install(monkeypatch, project_root)

    def fake_capture(*_args: StrPath, cwd: Path | None = None) -> str:
        assert cwd == project_root
        return report

    monkeypatch.setattr("manage._lint.capture_utf8", fake_capture)
    result = CliRunner().invoke(manager, ["prettify"])
    assert result.exit_code == 1
    assert message in result.stderr
    assert recorder.calls == []


@POSIX_ONLY
def test_lint_excludes_only_the_link(
    project_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Reports a file whose name matches a link's except for the comma."""
    outside = tmp_path_factory.mktemp("outside") / LINK_FILE
    _ = outside.write_text(FORMATTED_PY)
    (project_root / "a,b.py").symlink_to(outside)
    _ = (project_root / "a\tb.py").write_text(UNUSED_IMPORT_PY)
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    result = CliRunner().invoke(manager, ["lint"])
    assert result.exit_code == 1
    assert result.output.splitlines()[0] == "ruff check: failed"
    assert "F401" in capfd.readouterr().out


def test_lint_runs_the_checks_after_a_non_utf8_file(project_root: Path) -> None:
    """Names the file in a failed check's error, then runs the next check."""
    _ = (project_root / PYPROJECT_FILE).write_text(ZERO_CASTS)
    _ = (project_root / MODULE_FILE).write_bytes(b"# \xff\n")
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    result = CliRunner().invoke(manager, ["lint", "--names", "--escapes"])
    assert result.exit_code == 1
    assert result.stderr == f"names: {project_root / MODULE_FILE} isn't valid UTF-8\n"
    assert result.stdout.splitlines()[-2:] == ["names: failed", "escapes: passed"]


@pytest.mark.parametrize("check", ["names", "spacing"])
def test_lint_accepts_a_byte_order_mark(project_root: Path, check: str) -> None:
    """Passes a clean file that starts with a byte order mark."""
    module = project_root / MODULE_FILE
    _ = module.write_text(FORMATTED_PY, encoding="utf-8-sig")
    _ = capture(GIT, "init", "--quiet", cwd=project_root)
    result = CliRunner().invoke(manager, ["lint", f"--{check}"])
    assert (result.exit_code, result.output) == (0, f"{check}: passed\n")


def test_lint_runs_outside_a_repo(project_root: Path) -> None:
    """Runs the default checks on a folder that git doesn't track."""
    _ = (project_root / MODULE_FILE).write_text(FORMATTED_PY)
    result = CliRunner().invoke(manager, ["lint"])
    assert result.exit_code == 0, result.output


@given(FILE_LISTS, FILE_LISTS)
@example([MODULE_FILE, README_FILE], ["ci.yml", "x.yaml", "notes.txt", MODULE_FILE])
def test_split_staged_splits_each_part(first: list[str], second: list[str]) -> None:
    """Buckets each name at most once."""
    staged = _split_staged(*first, *second)
    parts = zip(_split_staged(*first), _split_staged(*second), strict=True)
    assert all(sum(name in bucket for bucket in staged) <= 1 for name in first + second)
    assert set(chain.from_iterable(staged)) <= {*first, *second}
    assert list(staged) == [a + b for a, b in parts]
