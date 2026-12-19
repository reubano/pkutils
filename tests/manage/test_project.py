"""Tests finding and reading the project's pyproject.toml."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import click
import msgspec
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from manage._project import (
    GroupSettings,
    describe_error,
    filter_names,
    get_table,
    get_today,
    lint_files,
    load_config,
    load_project,
    parse_pyproject,
)
from tests.strategies import FILE_LISTS

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import tzinfo

_GLOBS = st.sampled_from(["*.py", "*.rst", "*", "*.y*", "a*/*", "*.txt"])
_GLOB_LISTS = st.lists(_GLOBS, max_size=3)
PYPROJECT = '[project]\nname = "my-pkg"\nversion = "1.2.3"\n'

# 21:00 on 2026-12-18 at UTC-6 is 2026-12-19 in UTC
LOCAL_ZONE = timezone(timedelta(hours=-6))
EVENING = datetime(2026, 12, 19, 3, tzinfo=UTC)
COVERAGE_TABLE = "[tool.pkutils.coverage]\nuncovered = 0\n"
DEFAULT_VERSION_FILES = ["my_pkg/__init__.py"]
LISTED_VERSION_FILES = ["src/my_pkg/v.py", "V.py"]

LISTED_FILES_TABLE = (
    '[tool.pkutils.release]\nversion-files = ["src/my_pkg/v.py", "V.py"]\n'
)

CHANGELOG_TABLE = '[tool.pkutils.release]\nchangelog = "docs/HISTORY.rst"\n'
STRING_VERSION_FILES = f'{PYPROJECT}[tool.pkutils.release]\nversion-files = "x"\n'


def test_load_project_walks_up_to_the_pyproject(tmp_path: Path) -> None:
    """Finds the nearest pyproject.toml above the start folder."""
    _ = (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    nested = tmp_path / "src" / "deep"
    nested.mkdir(parents=True)
    project = load_project(nested)
    assert project.root == tmp_path.resolve()
    assert project.pyproject == tmp_path.resolve() / "pyproject.toml"
    assert (project.name, project.package, project.version) == (
        "my-pkg",
        "my_pkg",
        "1.2.3",
    )


def test_load_project_defaults_to_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Searches from the current directory without a start folder."""
    _ = (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    monkeypatch.chdir(tmp_path)
    assert load_project().root == tmp_path.resolve()


def test_load_project_without_a_pyproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when no folder up to the filesystem root has a pyproject.toml."""

    def is_file(_: Path) -> bool:
        return False

    monkeypatch.setattr(Path, "is_file", is_file)
    with pytest.raises(click.ClickException, match=r"No pyproject\.toml found"):
        _ = load_project(tmp_path)


def test_load_project_needs_a_string_version(tmp_path: Path) -> None:
    """Fails naming the file and the field when ``[project].version`` isn't a string."""
    text = '[project]\nname = "x"\nversion = 1\n'
    _ = (pyproject := tmp_path / "pyproject.toml").write_text(text)
    detail = "Expected `str`, got `int` at project.version"
    match = f"^{re.escape(f'{pyproject.resolve()} is malformed: {detail}')}$"
    with pytest.raises(click.ClickException, match=match):
        _ = load_project(tmp_path)


def test_load_project_rejects_malformed_release_settings(tmp_path: Path) -> None:
    """Fails naming the key when ``[tool.pkutils.release]`` has a wrong-typed value."""
    text = f'{PYPROJECT}[tool.pkutils.release]\nchangelog = ["a.rst"]\n'
    _ = (tmp_path / "pyproject.toml").write_text(text)
    match = r"pyproject\.toml is malformed: .* at tool\.pkutils\.release\.changelog$"
    with pytest.raises(click.ClickException, match=match):
        _ = load_project(tmp_path)


@pytest.mark.parametrize(
    ("table", "files", "changelog"),
    [
        (COVERAGE_TABLE, DEFAULT_VERSION_FILES, "CHANGES.rst"),
        (LISTED_FILES_TABLE, LISTED_VERSION_FILES, "CHANGES.rst"),
        ("[tool.pkutils.release]\nversion-files = []\n", [], "CHANGES.rst"),
        (CHANGELOG_TABLE, DEFAULT_VERSION_FILES, "docs/HISTORY.rst"),
    ],
    ids=["defaults", "listed-files", "no-files", "custom-changelog"],
)
def test_load_project_reads_the_release_settings(
    tmp_path: Path, table: str, files: list[str], changelog: str
) -> None:
    """Resolves the version files and changelog."""
    _ = (tmp_path / "pyproject.toml").write_text(f"{PYPROJECT}{table}")
    project = load_project(tmp_path)
    root = tmp_path.resolve()
    assert project.version_paths == tuple(root / name for name in files)
    assert project.changelog_path == root / changelog


def test_load_project_skips_the_other_tables(tmp_path: Path) -> None:
    """Loads despite a malformed table only some checks read."""
    pyproject = tmp_path / "pyproject.toml"
    _ = pyproject.write_text(f"{PYPROJECT}[tool.uv]\ndependency-groups = 1\n")
    project = load_project(tmp_path)
    assert project.version == "1.2.3"
    with pytest.raises(click.ClickException, match=r"at tool\.uv\.dependency-groups$"):
        _ = load_config(project)


def test_load_config_reads_the_pyproject(tmp_path: Path) -> None:
    """Parses every table the manage commands read from the project's pyproject.toml."""
    _ = (tmp_path / "pyproject.toml").write_text(f'{PYPROJECT}dependencies = ["a"]\n')
    assert load_config(load_project(tmp_path)).project.dependencies == ["a"]


def test_parse_pyproject_reads_the_kebab_case_tables() -> None:
    """Reads the tables the manage commands use, with defaults for the absent ones."""
    text = (
        f'{PYPROJECT}requires-python = ">=3.8"\n'
        '[project.optional-dependencies]\nextra = ["a>=1"]\n'
        '[dependency-groups]\ndev = ["b>=2", {include-group = "test"}]\n'
        "[tool.uv]\nexclude-newer = 2026-01-02\n"
        '[tool.uv.dependency-groups]\ndev = {requires-python = ">=3.11"}\n'
    )
    config = parse_pyproject(text)
    assert config.project.requires_python == ">=3.8"
    assert config.project.optional_dependencies == {"extra": ["a>=1"]}
    assert config.dependency_groups == {"dev": ["b>=2", {"include-group": "test"}]}
    assert config.tool.uv.exclude_newer == date(2026, 1, 2)
    assert config.tool.uv.dependency_groups == {
        "dev": GroupSettings(requires_python=">=3.11")
    }
    assert config.build_system.requires == []


@pytest.mark.parametrize(
    ("text", "detail"),
    [
        ("[project\n", "at line 1"),
        ('[project]\nname = "x"\n', "missing required field `version`"),
        (f'{PYPROJECT}dependencies = ["a", 1]\n', r" at project\.dependencies\[1\]$"),
        (f"{PYPROJECT}requires-python = 3\n", r" at project\.requires-python$"),
        (STRING_VERSION_FILES, r" at tool\.pkutils\.release\.version-files$"),
    ],
    ids=[
        "not-toml",
        "missing-field",
        "wrong-type",
        "wrong-python-type",
        "wrong-version-files-type",
    ],
)
def test_parse_pyproject_rejects_malformed_text(text: str, detail: str) -> None:
    """Fails with the file name and msgspec's detail."""
    with pytest.raises(
        click.ClickException, match=rf"x\.toml is malformed: .*{detail}"
    ):
        _ = parse_pyproject(text, filename="x.toml")


def test_get_table_rejects_a_non_table() -> None:
    """Fails when a key holds a value instead of a table."""
    with pytest.raises(click.ClickException, match=r"\[tool\.uv\] must be a table"):
        _ = get_table({"tool": {"uv": 1}}, "tool", "uv")


def test_describe_error_keeps_a_pathless_message() -> None:
    """Leaves a message without a key path (e.g., a TOML syntax error) as it is."""
    error = msgspec.DecodeError("Invalid TOML")
    assert describe_error(error) == "Invalid TOML"


class _EveningDatetime(datetime):
    """``EVENING`` datetime in a UTC-6 local time zone."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> _EveningDatetime:
        """Gets EVENING as a naive local time, or in ``tz``."""
        moment = EVENING.astimezone(tz or LOCAL_ZONE)
        return cls(*moment.timetuple()[:6], tzinfo=tz and moment.tzinfo)


def test_get_today_is_the_local_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gets a calendar date (not a datetime) in the local time zone, not UTC's."""
    monkeypatch.setattr("manage._project.datetime", _EveningDatetime)
    today = get_today()
    assert type(today) is date
    assert today == date(2026, 12, 18)


def _lint_lines(text: str, filename: str) -> Iterator[str]:
    """Reports one issue per line, under ``filename``."""
    for lineno, _ in enumerate(text.splitlines(), 1):
        yield f"{filename}:{lineno}: issue"


@pytest.mark.parametrize(
    ("under_root", "expected"),
    [(True, "docs/a.rst:1: issue"), (False, "{outside}:1: issue")],
    ids=["under-root", "outside-root"],
)
def test_lint_files_reports_names_relative_to_the_root(
    tmp_path: Path,
    under_root: bool,  # noqa: FBT001
    expected: str,
) -> None:
    """Reads relative paths from the root and names files outside it as given."""
    root, outside = tmp_path / "root", tmp_path / "outside.rst"
    (root / "docs").mkdir(parents=True)
    _ = (root / "docs" / "a.rst").write_text("x\n")
    _ = outside.write_text("x\n")
    path = Path("docs/a.rst") if under_root else outside
    assert lint_files(_lint_lines, path, root=root) == [
        expected.format(outside=outside)
    ]


def test_lint_files_without_a_root_names_files_as_given(tmp_path: Path) -> None:
    """Reads and names each path as given when there's no root."""
    path = tmp_path / "a.rst"
    _ = path.write_text("x\ny\n")
    assert lint_files(_lint_lines, path) == [f"{path}:1: issue", f"{path}:2: issue"]


@given(FILE_LISTS, FILE_LISTS, _GLOB_LISTS)
@example(["a.rst", "docs/b.rst", "c.py"], ["a.rst"], ["*.rst", "*"])
def test_filter_names_keeps_an_ordered_subsequence(
    first: list[str], second: list[str], patterns: list[str]
) -> None:
    """Keeps a subsequence of the names."""
    kept = list(filter_names(first + second, *patterns))
    names = iter(first + second)
    assert all(name in names for name in kept)
    assert kept == [*filter_names(first, *patterns), *filter_names(second, *patterns)]
