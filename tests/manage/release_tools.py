"""Provides the sample project and fake tools the release tests share."""

from __future__ import annotations

from subprocess import CalledProcessError
from typing import TYPE_CHECKING

from manage._project import Project, load_project
from tests import PACKAGE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    import pytest

PYPROJECT = '[project]\nname = "my-pkg"\nversion = "1.0.0"\n'
INIT = '"""My package."""\n\n__version__ = "1.0.0"\n'

CHANGES = """\
Changelog
=========

v1.0.0 (2026-12-18)
-------------------

Added
~~~~~

- The ``thing``.

v0.1.0 (2015-06-12)
-------------------

- First release.
"""

UNRELEASED = CHANGES.replace("v1.0.0 (2026-12-18)", "v1.0.0 (Unreleased)")


def _find_key(table: Iterable[tuple[str, ...]], *args: str) -> tuple[str, ...] | None:
    """Finds the longest key in ``table`` that ``args`` starts with."""
    found = [key for key in table if args[: len(key)] == key]
    return max(found, key=len, default=None)


class FakeTools:
    """Stands in for ``capture`` and ``run``."""

    def __init__(
        self,
        outputs: Mapping[tuple[str, ...], str | int | CalledProcessError],
        codes: dict[tuple[str, ...], int | Callable[[tuple[str, ...]], int]]
        | None = None,
    ) -> None:
        self.outputs: Mapping[tuple[str, ...], str | int | CalledProcessError] = outputs
        self.codes: dict[tuple[str, ...], int | Callable[[tuple[str, ...]], int]] = (
            codes or {}
        )
        self.calls: list[tuple[str, ...]] = []
        self.envs: list[dict[str, str] | None] = []
        self.cwds: list[Path] = []

    def capture(self, *args: str, cwd: Path | None = None) -> str:
        """Responds with the output, or raises for an error or int exit code."""
        assert cwd is not None
        self.calls.append(args)
        self.cwds.append(cwd)
        key = _find_key(self.outputs, *args)
        assert key is not None, f"no output for {args}"
        output = self.outputs[key]

        if isinstance(output, CalledProcessError):
            raise output

        if isinstance(output, int):
            raise CalledProcessError(output, args)

        return output

    def run(
        self, *args: str, env: dict[str, str] | None = None, cwd: Path | None = None
    ) -> int:
        """Records the call and answers with its exit code."""
        assert cwd is not None
        self.calls.append(args)
        self.envs.append(env)
        key = _find_key(self.codes, *args)
        code = 0 if key is None else self.codes[key]
        return code if isinstance(code, int) else code(args)


def install_tools(monkeypatch: pytest.MonkeyPatch, tools: FakeTools) -> None:
    """Routes ``manage._release``'s capture and run calls to ``tools``."""
    monkeypatch.setattr("manage._release.capture", tools.capture)
    monkeypatch.setattr("manage._release.run", tools.run)


def make_tree(root: Path, changes: str = CHANGES) -> Project:
    """Writes a minimal project under ``root`` and loads it."""
    _ = (root / "pyproject.toml").write_text(PYPROJECT)
    (root / PACKAGE).mkdir()
    _ = (root / PACKAGE / "__init__.py").write_text(INIT)
    _ = (root / "CHANGES.rst").write_text(changes)
    return load_project(root)


def ignore_line(_line: str) -> None:
    """Ignores a report line."""
