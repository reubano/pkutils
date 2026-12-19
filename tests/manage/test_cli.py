"""Tests the command group and running it as ``python -m manage``."""

from __future__ import annotations

import importlib
import runpy
import sys

import pytest
from click.testing import CliRunner

from manage.cli import manager

COMMANDS = [
    "build",
    "bump",
    "check",
    "clean",
    "lint",
    "missing",
    "prettify",
    "release",
    "release-notes",
    "test",
    "upgrade",
]


def test_registers_every_command() -> None:
    """Lists each task runner command in the group's help."""
    assert sorted(manager.commands) == COMMANDS
    result = CliRunner().invoke(manager, ["--help"])
    assert result.exit_code == 0
    listed = result.output.split("Commands:\n", 1)[1].splitlines()
    assert [line.split()[0] for line in listed] == COMMANDS


def test_main_module_runs_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs the command group as ``python -m manage``."""
    # doctest collection may have imported it already and runpy warns on a re-run
    monkeypatch.delitem(sys.modules, "manage.__main__", raising=False)
    monkeypatch.setattr(sys, "argv", ["manage", "--help"])

    with pytest.raises(SystemExit) as exited:
        _ = runpy.run_module("manage", run_name="__main__")

    assert exited.value.code == 0


def test_main_module_imports_without_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leaves the CLI alone when imported rather than run."""
    monkeypatch.delitem(sys.modules, "manage.__main__", raising=False)
    module = importlib.import_module("manage.__main__")
    assert getattr(module, "manager", None) is manager
