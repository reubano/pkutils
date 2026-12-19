"""Tests running the suite (and ratcheting coverage) under pytest or tox."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import click
import pytest
from click.testing import CliRunner

from manage import _test
from manage._test import TEST_COMMAND, get_uncovered

if TYPE_CHECKING:
    from collections.abc import Mapping

    from click.testing import Result

PYPROJECT = """\
[project]
name = "pkg"
version = "1.0"

[tool.pkutils.coverage]
uncovered = 10
uncovered-lowered = 2026-01-01
"""

COV = ["--cov", "--cov-branch", "--cov-report=term-missing"]
FAILED = 2
USAGE_ERROR = 2
PYTEST_USAGE_ERROR = 4


class Call(NamedTuple):
    """One recorded run."""

    args: tuple[str, ...]
    env: Mapping[str, str] | None
    cwd: Path | None


class FakeRun:
    """Records each run, returns a fixed code, and writes any JSON report asked for."""

    def __init__(self, code: int = 0, report: object = None) -> None:
        self.code: int = code
        self.report: object = report
        self.calls: list[Call] = []

    def __call__(
        self,
        *args: str,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> int:
        """Records the run and gets the fixed code."""
        self.calls.append(Call(args, env, cwd))
        prefix = "--cov-report=json:"
        paths = [arg.removeprefix(prefix) for arg in args if arg.startswith(prefix)]

        # Skip coverage.json for failed pytest runs (no report given)
        for path in paths if self.report is not None else ():
            _ = Path(path).write_text(json.dumps(self.report))

        return self.code


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Makes a temp project the current directory."""
    pyproject = tmp_path / "pyproject.toml"
    _ = pyproject.write_text(PYPROJECT)
    monkeypatch.chdir(tmp_path)
    return pyproject


def _invoke(monkeypatch: pytest.MonkeyPatch, fake: FakeRun, *args: str) -> Result:
    monkeypatch.setattr(_test, "run", fake)
    return CliRunner().invoke(TEST_COMMAND, list(args))


def _report(lines: int, branches: int) -> dict[str, object]:
    return {"totals": {"missing_lines": lines, "missing_branches": branches}}


def test_runs_pytest_from_the_root_by_default(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs pytest's testpaths from the project root and passes along its exit code."""
    fake = FakeRun(code=FAILED)
    result = _invoke(monkeypatch, fake, "-x", "-f", "-q")
    assert result.exit_code == FAILED
    pytest_args = (sys.executable, "-m", "pytest", "-x", "--lf", "-q")
    assert fake.calls == [Call(pytest_args, None, project.parent)]


@pytest.mark.usefixtures("project")
def test_runs_given_paths_from_the_current_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs the given paths (with coverage) where the user is."""
    fake = FakeRun()
    result = _invoke(monkeypatch, fake, "tests", "--cov")
    assert result.exit_code == 0, result.output
    args = (sys.executable, "-m", "pytest", "tests", *COV)
    assert fake.calls == [Call(args, None, None)]


def test_runs_tox_without_the_virtualenv(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs the ``test`` label, in parallel, with VIRTUAL_ENV dropped."""
    monkeypatch.setenv("VIRTUAL_ENV", str(project.parent))
    monkeypatch.setenv("KEPT_VARIABLE", "kept")
    fake = FakeRun()
    result = _invoke(monkeypatch, fake, "--tox", "--parallel", "-q")
    assert result.exit_code == 0, result.output
    [call] = fake.calls
    assert call.args == ("tox", "-q", "-m", "test", "-p", "auto")
    assert call.env is not None
    assert "VIRTUAL_ENV" not in call.env
    assert call.env["KEPT_VARIABLE"] == "kept"


@pytest.mark.usefixtures("project")
def test_runs_named_tox_envs_with_pytest_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs each named env (implying --tox), and passes paths and flags to pytest."""
    fake = FakeRun()
    result = _invoke(monkeypatch, fake, "tests", "-x", "-e", "py38", "-e", "py313")
    assert result.exit_code == 0, result.output
    [call] = fake.calls
    assert call.args == ("tox", "-e", "py38,py313", "--", "tests", "-x")


# missed lines, missed branches, then the expected exit code and ceiling
@pytest.mark.parametrize("case", [(3, 4, 0, 7), (6, 4, 0, 10), (6, 5, 1, 10)])
def test_ratchets_the_full_suite(
    project: Path, monkeypatch: pytest.MonkeyPatch, case: tuple[int, int, int, int]
) -> None:
    """Lowers, holds, or fails the ceiling from the report's missed totals."""
    lines, branches, code, ceiling = case
    fake = FakeRun(report=_report(lines, branches))
    result = _invoke(monkeypatch, fake, "--ratchet", "-x")
    assert result.exit_code == code, result.output

    # the ratchet message goes to stderr only when the count exceeds the ceiling
    assert (bool(result.stdout), bool(result.stderr)) == (not code, bool(code))
    [call] = fake.calls
    *args, report = call.args
    assert args == [sys.executable, "-m", "pytest", "-x", *COV]
    assert report.startswith("--cov-report=json:")
    assert call.cwd == project.parent
    assert f"uncovered = {ceiling}\n" in project.read_text()


def test_ratchet_skips_a_failed_run(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passes on pytest's exit code, without reading a report or the ceiling."""
    result = _invoke(monkeypatch, FakeRun(code=PYTEST_USAGE_ERROR), "--ratchet")
    assert result.exit_code == PYTEST_USAGE_ERROR
    assert "Error" not in result.output
    assert project.read_text() == PYPROJECT


@pytest.mark.parametrize(
    "args",
    [
        ["--ratchet", "tests"],
        ["--ratchet", "--failed"],
        ["--ratchet", "--tox"],
        ["--ratchet", "-e", "py38"],
        ["--cov", "--tox"],
        ["--parallel"],
    ],
)
def test_rejects_conflicting_options(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    """Before running anything, refuses option combinations that can't run as asked."""
    fake = FakeRun()
    result = _invoke(monkeypatch, fake, *args)
    assert result.exit_code == USAGE_ERROR
    assert "Error:" in result.output
    assert not fake.calls


@pytest.mark.parametrize(
    "report",
    [[], {}, {"totals": {"missing_lines": 1}}, {"totals": {"missing_lines": 1.0}}],
)
def test_get_uncovered_rejects_missing_totals(report: object) -> None:
    """Raises on a non-table report, or a missing or non-integer total."""
    with pytest.raises(click.ClickException, match="lacks missed line and branch"):
        _ = get_uncovered(json.dumps(report).encode())
