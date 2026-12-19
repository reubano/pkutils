"""Tests the upgrade command with a faked uv in a temporary project."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from manage import _upgrade
from manage._upgrade import UPGRADE_COMMAND, _gen_upgrades
from tests import ALPHA, LOCK_COMMAND, SHORT_VERSION, TODAY, UV, VENV_VAR

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

PYPROJECT = """\
[project]
name = "my-pkg"
version = "1.0"
dependencies = ["alpha>=1.0,<2"]
"""

OLD_LOCK = """\
[[package]]
name = "alpha"
version = "1.0"

[[package]]
name = "ruff"
version = "0.17.6"

[[package]]
name = "gone"
version = "1.0"
"""

NEW_LOCK = """\
[[package]]
name = "alpha"
version = "1.0"

[[package]]
name = "ruff"
version = "0.17.7"

[[package]]
name = "fresh"
version = "2.0"
"""

CONFIG = "      - additional_dependencies: [ruff==0.17.6]  # pinned\n"

Call = tuple[tuple[str, ...], "Mapping[str, str] | None", "Path | None"]


class _FakeUv:
    """Fakes uv by writing ``uv.lock`` and swapping ``.venv`` symlinks with a folder."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.calls: list[Call] = []
        self.codes: dict[str, int] = {}
        self.new_lock: str = NEW_LOCK

    def __call__(
        self,
        *args: str,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> int:
        self.calls.append((args, env, cwd))
        code = self.codes.get(args[1], 0)

        if args[1] == LOCK_COMMAND and not code:
            _ = (self.root / "uv.lock").write_text(self.new_lock)

        if args[1] == "sync" and "--active" not in args:
            venv = self.root / ".venv"
            _ = venv.rename(self.root / ".venv-link")
            venv.mkdir()

        return code


@pytest.fixture(autouse=True)
def fake_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeUv:
    """Runs every test in a temp project with uv faked and today fixed."""
    root = tmp_path / "project"
    root.mkdir()
    _ = (root / "pyproject.toml").write_text(PYPROJECT)
    _ = (root / "uv.lock").write_text(OLD_LOCK)
    _ = (root / ".pre-commit-config.yaml").write_text(CONFIG)
    venv = tmp_path / "shared-venv"
    venv.mkdir()
    (root / ".venv").symlink_to(venv)
    monkeypatch.chdir(root)
    monkeypatch.setenv(VENV_VAR, "/some/other/venv")
    fake = _FakeUv(root)
    monkeypatch.setattr(_upgrade, "run", fake)
    monkeypatch.setattr(_upgrade, "get_today", lambda: TODAY)
    return fake


def _invoke(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(UPGRADE_COMMAND, list(args))
    return result.exit_code, result.output


def test_gen_upgrades_shows_added_removed_and_multiple_versions() -> None:
    """Marks added and removed packages and joins multi-marker versions."""
    before = {"gone": [SHORT_VERSION], "split": [SHORT_VERSION, "2.0"]}
    after = {"fresh": ["2.0"], "split": ["1.1", "2.0"]}
    assert list(_gen_upgrades(before, after)) == [
        "fresh (none) -> 2.0",
        "gone 1.0 -> (none)",
        "split 1.0, 2.0 -> 1.1, 2.0",
    ]


def test_upgrade_relocks_repins_syncs_and_warns(fake_uv: _FakeUv) -> None:
    """Relocks without VIRTUAL_ENV, syncs the resolved venv, and stamps the day."""
    root = fake_uv.root
    code, output = _invoke()
    assert code == 0
    (lock_args, lock_env, lock_cwd), (sync_args, sync_env, sync_cwd) = fake_uv.calls
    assert lock_args == (UV, LOCK_COMMAND, "--upgrade")
    assert lock_env is not None
    assert VENV_VAR not in lock_env
    assert sync_args == (UV, "sync", "--active", "--locked", "--group", "dev")
    assert sync_env is not None
    assert sync_env[VENV_VAR] == str((root / ".venv").resolve())
    assert sync_env[VENV_VAR] != str(root / ".venv")
    assert lock_cwd == sync_cwd == root
    assert (root / ".venv").is_symlink()
    config = (root / ".pre-commit-config.yaml").read_text()
    assert config == CONFIG.replace("0.17.6", "0.17.7")
    *lines, warning = output.splitlines()
    assert lines == [
        "fresh (none) -> 2.0",
        "gone 1.0 -> (none)",
        "ruff 0.17.6 -> 0.17.7",
        "Pinned the .pre-commit-config.yaml hooks to the locked versions",
    ]
    assert warning.startswith("Warning: cap alpha")
    assert (root / ".cache" / "upgrade-stamp").read_text() == "2026-12-18\n"


def test_upgrade_named_packages_without_sync(fake_uv: _FakeUv) -> None:
    """Upgrades only the named packages, skips the sync, and leaves no stamp."""
    root = fake_uv.root
    fake_uv.new_lock = OLD_LOCK
    _ = (root / ".pre-commit-config.yaml").write_text(
        CONFIG.replace("ruff==0.17.6", "gone==1.0")
    )
    code, output = _invoke("-P", ALPHA, "--package", "ruff", "--no-sync")
    assert code == 0
    assert [args for args, _, _ in fake_uv.calls] == [
        (UV, LOCK_COMMAND, "--upgrade-package=alpha", "--upgrade-package=ruff")
    ]
    assert output.splitlines()[0] == "No locked versions changed"
    assert "Pinned" not in output
    assert not (root / ".cache").exists()


def test_upgrade_without_lock_or_hooks(fake_uv: _FakeUv) -> None:
    """Treats a missing lock as empty and skips a missing hook config."""
    root = fake_uv.root

    for name in ("uv.lock", ".pre-commit-config.yaml"):
        _ = (root / name).replace(root.parent / name)

    code, output = _invoke("-P", ALPHA)
    assert code == 0
    assert output.splitlines()[:3] == [
        "alpha (none) -> 1.0",
        "fresh (none) -> 2.0",
        "ruff (none) -> 0.17.7",
    ]
    assert not (root / ".cache").exists()


@pytest.mark.parametrize(("step", "calls"), [(LOCK_COMMAND, 1), ("sync", 2)])
def test_upgrade_stops_when_uv_fails(fake_uv: _FakeUv, step: str, calls: int) -> None:
    """Exits with uv's code at the failing step on stderr, and without stamping."""
    fake_uv.codes[step] = 3
    result = CliRunner().invoke(UPGRADE_COMMAND, [])
    assert result.exit_code == fake_uv.codes[step]
    assert len(fake_uv.calls) == calls
    assert result.stderr == f"uv {step} failed with exit code 3\n"
    assert "Warning" not in result.output
    assert not (fake_uv.root / ".cache").exists()


def test_daily_skips_after_todays_upgrade(fake_uv: _FakeUv) -> None:
    """Skips when the stamp holds today, and upgrades when it holds another day."""
    stamp = fake_uv.root / ".cache" / "upgrade-stamp"
    stamp.parent.mkdir()
    _ = stamp.write_text("2026-12-18\n")
    code, output = _invoke("--daily")
    assert (code, fake_uv.calls) == (0, [])
    assert "already upgraded today" in output
    _ = stamp.write_text("2026-12-17\n")
    code, _ = _invoke("-d")
    assert code == 0
    assert len(fake_uv.calls) == 2  # noqa: PLR2004
    assert stamp.read_text() == "2026-12-18\n"
