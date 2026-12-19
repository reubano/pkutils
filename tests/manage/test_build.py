"""Tests cleaning artifacts and building distributions."""

from __future__ import annotations

import io
import tarfile
import zipfile
from os import fspath
from pathlib import Path
from typing import TYPE_CHECKING

import click
import pytest
from click.testing import CliRunner

from manage._build import (
    BUILD_COMMAND,
    CLEAN_COMMAND,
    build_checked_dists,
    build_dists,
    clean,
    gen_stray_members,
    gen_stray_names,
    read_member_names,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from manage._project import Project
    from manage._run import StrPath

PYPROJECT = '[project]\nname = "my-pkg"\nversion = "1.0"\n'

REMOVED = [
    "build/lib/x.py",
    "dist/old.whl",
    "my_pkg.egg-info/PKG-INFO",
    "my_pkg/__pycache__/x.cpython-311.pyc",
    "my_pkg/stale.pyc",
    "my_pkg/stale.pyo",
    "notes.txt~",
    ".coverage",
    "tests/.coverage.host.123",
]

KEPT = [
    "pyproject.toml",
    "my_pkg/__init__.py",
    ".coveragerc",
    "tests/data/build/keep.txt",
    "tests/data/dist/keep.txt",
    "tests/data/x.egg-info/keep.txt",
    ".venv/lib/x.pyc",
    ".git/x.pyc",
    ".tox/py/x.pyc",
]


def _make_tree(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("x")


def _write_dists(outdir: Path, *extra: str) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    wheel_names = ["my_pkg/__init__.py", "my_pkg-1.0.dist-info/METADATA", *extra]

    with zipfile.ZipFile(outdir / "my_pkg-1.0-py3-none-any.whl", "w") as wheel:
        for name in wheel_names:
            wheel.writestr(name, "x")

    with tarfile.open(outdir / "my_pkg-1.0.tar.gz", "w:gz") as sdist:
        for name in ["my_pkg-1.0/PKG-INFO", "my_pkg-1.0/tests/test_x.py"]:
            info = tarfile.TarInfo(name)
            info.size = 1
            sdist.addfile(info, io.BytesIO(b"x"))


def test_clean_removes_only_artifacts(tmp_path: Path) -> None:
    """Removes artifacts but keeps sources, nested test data, and tool folders."""
    _make_tree(tmp_path, *REMOVED, *KEPT)
    assert clean(tmp_path) == len(REMOVED)
    for name in REMOVED:
        assert not (tmp_path / name).exists(), name
    for name in KEPT:
        assert (tmp_path / name).exists(), name


def test_clean_never_follows_symlinks(tmp_path: Path) -> None:
    """Ignores symlinks and whatever they point to."""
    root, outside = tmp_path / "root", tmp_path / "outside"
    _make_tree(outside, "dist/keep.whl", "pkg/__pycache__/x.pyc", "stale.pyc")
    _make_tree(root, "pyproject.toml")
    (root / "dist").symlink_to(outside / "dist")
    (root / "linked").symlink_to(outside / "pkg")
    (root / "linked.pyc").symlink_to(outside / "stale.pyc")
    assert clean(root) == 0
    assert (outside / "dist" / "keep.whl").exists()
    assert (outside / "pkg" / "__pycache__" / "x.pyc").exists()
    assert (root / "linked.pyc").is_symlink()


def test_gen_stray_names_flags_top_level_files() -> None:
    """Flags sdist files outside the exact top folder, or in the runner folder."""
    names = ["README.rst", "my_pkg-1.0/x.py", "my_pkg-1.0/manage", "my_pkg-1.0/"]
    stray = list(gen_stray_names("my_pkg", "my_pkg-1.0", *names, "my_pkg-0.9/x.py"))
    assert stray == ["README.rst", "my_pkg-1.0/manage", "my_pkg-0.9/x.py"]


@pytest.mark.parametrize(
    ("name", "stray"),
    [
        ("my_pkg/cli.py", False),
        ("my_pkg-1.0.dist-info/METADATA", False),
        ("my_pkg-old/cli.py", True),
        ("my_pkg-0.9.dist-info/METADATA", True),
        ("my_pkg-0.9.data/scripts/manage", True),
        ("my_pkg-1.0.data/scripts/manage", True),
        ("my_pkg-1.0/x.py", True),
    ],
)
def test_gen_stray_names_checks_wheel_folders(name: str, *, stray: bool) -> None:
    """Accepts only the wheel's package and its exact dist-info folder."""
    found = list(gen_stray_names("my_pkg", "my_pkg-1.0", name, wheel=True))
    assert found == ([name] if stray else [])


def test_build_dists_runs_uv_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_project: Callable[..., Project],
) -> None:
    """Runs uv build into the outdir and returns the distributions."""
    calls: list[tuple[tuple[str, ...], Path | None]] = []

    def fake_run(*args: StrPath, cwd: Path | None = None) -> int:
        calls.append((tuple(fspath(arg) for arg in args), cwd))
        _write_dists(tmp_path / "out")
        return 0

    monkeypatch.setattr("manage._build.run", fake_run)
    dists = build_dists(make_project(tmp_path, name="my-pkg"), tmp_path / "out")
    assert [dist.name for dist in dists] == [
        "my_pkg-1.0-py3-none-any.whl",
        "my_pkg-1.0.tar.gz",
    ]
    out = str(tmp_path / "out")
    assert calls == [(("uv", "build", "--clear", "--out-dir", out), tmp_path)]


def test_build_checked_dists_reports_stray_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_project: Callable[..., Project],
) -> None:
    """Lists each stray member with its distribution."""

    def fake_run(*_: str, cwd: Path | None = None) -> int:
        assert cwd == tmp_path
        _write_dists(tmp_path / "out", "manage/cli.py")
        return 0

    monkeypatch.setattr("manage._build.run", fake_run)
    with pytest.raises(click.ClickException) as error:
        _ = build_checked_dists(make_project(tmp_path, name="my-pkg"), tmp_path / "out")
    assert "my_pkg-1.0-py3-none-any.whl: manage/cli.py" in error.value.message


def test_read_member_names_reads_wheels_and_sdists(tmp_path: Path) -> None:
    """Reads wheel and sdist member names."""
    _write_dists(tmp_path)
    wheel = tmp_path / "my_pkg-1.0-py3-none-any.whl"
    sdist = tmp_path / "my_pkg-1.0.tar.gz"
    assert read_member_names(wheel, sdist) == {
        wheel: ["my_pkg/__init__.py", "my_pkg-1.0.dist-info/METADATA"],
        sdist: ["my_pkg-1.0/PKG-INFO", "my_pkg-1.0/tests/test_x.py"],
    }


def test_gen_stray_members_flags_each_distribution() -> None:
    """Names each stray member under its distribution, and nothing for clean ones."""
    members = {
        Path("my_pkg-1.0.tar.gz"): ["my_pkg-1.0/PKG-INFO", "my_pkg-1.0/manage/cli.py"],
        Path("my_pkg-1.0-py3-none-any.whl"): ["my_pkg/__init__.py"],
    }
    strays = list(gen_stray_members("my_pkg", "my_pkg-1.0", members))
    assert strays == ["my_pkg-1.0.tar.gz: my_pkg-1.0/manage/cli.py"]


def test_build_dists_reports_a_failed_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_project: Callable[..., Project],
) -> None:
    """Fails with a failed build's exit code."""

    def fake_run(*_: str, cwd: Path | None = None) -> int:
        assert cwd == tmp_path
        return 2

    monkeypatch.setattr("manage._build.run", fake_run)
    with pytest.raises(click.ClickException, match="exit code 2"):
        _ = build_dists(make_project(tmp_path, name="my-pkg"), tmp_path / "out")


def test_clean_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cleans the project found from the current directory."""
    _make_tree(tmp_path, "dist/old.whl")
    _ = (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(CLEAN_COMMAND, [])
    assert result.exit_code == 0, result.output
    assert "Removed 1 build artifact(s)" in result.output
    assert not (tmp_path / "dist").exists()


def test_build_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Builds into the project's dist/ and names each distribution."""
    _ = (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    monkeypatch.chdir(tmp_path)

    def fake_run(*args: StrPath, cwd: Path | None = None) -> int:
        assert args[-1] == tmp_path.resolve() / "dist"
        assert cwd == tmp_path.resolve()
        _write_dists(tmp_path / "dist")
        return 0

    monkeypatch.setattr("manage._build.run", fake_run)
    result = CliRunner().invoke(BUILD_COMMAND, [])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "Built my_pkg-1.0-py3-none-any.whl",
        "Built my_pkg-1.0.tar.gz",
    ]
