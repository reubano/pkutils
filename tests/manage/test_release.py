"""Tests parsing and bumping versions, and editing and reading the changelog."""

from __future__ import annotations

import os
import re
from contextlib import nullcontext
from datetime import date
from itertools import chain, pairwise
from pathlib import Path
from typing import IO, TYPE_CHECKING

import click
import pytest
import tomllib
from click.testing import CliRunner
from hypothesis import example, given
from hypothesis import strategies as st

from manage._files import read_path
from manage._project import Project, load_project
from manage._release import (
    _TABLE_HEADER_RE,
    BUMP_COMMAND,
    _add_release_date,
    _build_bumped,
    _bump,
    _bump_version,
    _BumpType,
    _ChangelogRelease,
    _gen_changelog_releases,
    _gen_table_spans,
    _get_changelog_release,
    _parse_version,
    _replace_project_version,
    _replace_version_line,
    _to_markdown,
    _VersionKey,
)
from tests import (
    CHANGES_FILE,
    DIST_NAME,
    INIT_FILE,
    LOCK_COMMAND,
    NEW_VERSION,
    PACKAGE,
    POSIX_ONLY,
    PYPROJECT_FILE,
    TODAY,
    UV,
    VENV_VAR,
    VERSION,
)
from tests.manage.release_tools import (
    CHANGES,
    INIT,
    PYPROJECT,
    UNRELEASED,
    FakeTools,
    ignore_line,
    install_tools,
    make_tree,
)
from tests.strategies import DATES, EMPTY_TEXT, FLAGS, LINE_BREAKS

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from manage._files import FileContents
    from manage._run import StrPath

_VERSION_PARTS = st.integers(0, 10**6)

_VERSIONS = st.tuples(*[_VERSION_PARTS] * 3).map(
    lambda parts: ".".join(map(str, parts))
)

_VERSION_PAIRS = st.lists(_VERSIONS, min_size=2, max_size=2, unique=True)
_BUMP_TYPES = st.sampled_from(_BumpType)

_FILLER_CHARS = st.characters(
    codec="ascii", exclude_characters="=\n\r\x0b\x0c\x1c\x1d\x1e"
)

_FILLER_LINES = st.text(_FILLER_CHARS, max_size=12)
_VERSION_KEYS = st.sampled_from(_VersionKey)
_QUOTES = st.sampled_from("\"'")
_TRAILING_COMMENTS = EMPTY_TEXT | _FILLER_LINES.map("  # {}".format)
_BODY_EXTRAS = st.sampled_from(["", "Added\n~~~~~", "- ``py.typed``"])
_BODY_LINES = _FILLER_LINES.map("- {}".format) | _BODY_EXTRAS
_BODIES = st.lists(_BODY_LINES, max_size=4).map("\n".join)
_CHANGELOG_VERSIONS = st.lists(_VERSIONS, min_size=2, max_size=4, unique=True)
_TABLE_LINES = st.sampled_from(['name = "pkg"', "k = [1]", "# [project]", "", "x = 1"])

_HEADER_LINES = st.sampled_from(
    [
        "[project]",
        "[ project ]",
        "[[tool.z]]",
        "[tool.x]  # a comment",
        "  [tool.y]",
        "[tool.x] junk",
        "[]",
        "k = [1]",
        "# [project]",
    ]
)

_OUTLINE_LINES = _FILLER_LINES | _HEADER_LINES
_OUTLINE_LINE_LISTS = st.lists(_OUTLINE_LINES, max_size=8)
_OUTLINES = st.builds(str.join, LINE_BREAKS, _OUTLINE_LINE_LISTS)
_TEXT_SNIPPETS = st.text(max_size=8)

_CHANGELOG_PIECES = st.sampled_from(
    ["v1.0.0 (x)\n-\n", "v1.0.1 ()\n--\n", "A\n~~\n", "``a``", "\n"]
)

_CHANGELOG_TEXT = st.lists(_TEXT_SNIPPETS | _CHANGELOG_PIECES, max_size=8).map("".join)
PROJECT_TABLE = "project"
_TABLE_NAMES = [PROJECT_TABLE, "build-system", "tool.x", "tool.y", "[tool.z]"]
_OTHER_TABLE_NAMES = st.sampled_from(_TABLE_NAMES[1:])
_OTHER_TABLES = st.lists(_OTHER_TABLE_NAMES, unique=True, max_size=4)
_TABLE_QUERIES = st.sampled_from([PROJECT_TABLE, "tool.x", "tool.y", "[tool.z]", ""])
NOT_UTF8 = b"\xff\xfeA\x00"
PATCH_VERSION = "1.0.1"
OPEN_MODE = 0o777  # os.open's default mode
TWO_WRITES = 2
WRITE_MODES = {"w", "x"}
BUMPED_INIT = INIT.replace(VERSION, PATCH_VERSION)
OTHER_INIT = f"{INIT}OTHER = True\n"
CONFLICTING_INIT = f'{INIT}__version__ = "0.9.5"\n'
ANNOTATED_CONFLICTING_INIT = f'{INIT}__version__: str = "0.9.5"\n'
ANNOTATED_INIT = INIT.replace("__version__ =", "__version__: str =")
LOCK_FAILURE = pytest.raises(click.ClickException, match="`uv lock` failed")
UNKNOWN_BUMP = "expected one of major, minor, patch"
STRING_DECOY = "[tool.other]\nnote = '''\n[project]\nversion = \"1.0.0\"\n'''\n"
CHANGED_MORE = "pyproject.toml: the bump changed more than [project].version"

NO_VERSION_LINE = (
    "pyproject.toml [project]: found 0 `version = '1.0.0'` lines, expected 1"
)


def _before_writes(
    monkeypatch: pytest.MonkeyPatch, hook: Callable[[Path], None]
) -> None:
    """
    Calls ``hook`` with the path to each file about to be created or emptied.

    It sees both a ``Path.open`` write and an ``os.open`` create, so the tests run
    against a write in place and a write through a temporary file alike.
    """
    open_, os_open = Path.open, os.open

    def os_open_after_hook(
        path: StrPath, flags: int, mode: int = OPEN_MODE, *, dir_fd: int | None = None
    ) -> int:
        if flags & os.O_CREAT:
            hook(Path(path))

        return os_open(path, flags, mode, dir_fd=dir_fd)

    def open_after_hook(  # noqa: PLR0913, PLR0917 (Path.open's parameters)
        path: Path,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> IO[str] | IO[bytes]:
        if set(mode) & WRITE_MODES:
            hook(path)

        return open_(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", open_after_hook)
    monkeypatch.setattr(os, "open", os_open_after_hook)


def _link_version_file(
    link: Path, other_source: str
) -> tuple[Path, Path, Callable[[], None]]:
    """
    Turns a version file into a link to a.py that can be redirected to b.py.

    Args:
        link: The version file's path. Its content moves to a.py.
        other_source: b.py's content.

    Returns:
        The a.py path, the b.py path, and a function that points the link at b.py.
    """
    first, second = link.with_name("a.py"), link.with_name("b.py")
    _ = link.rename(first)
    _ = second.write_text(other_source)
    link.symlink_to(first.name)

    def redirect() -> None:
        (swap := link.with_name("next.py")).symlink_to(second.name)
        _ = swap.replace(link)

    return first, second, redirect


@given(_VERSIONS)
@example("0.0.0")
def test_parse_version_round_trips(version: str) -> None:
    """Reads ``X.Y.Z`` and ``vX.Y.Z`` back as the same version."""
    assert _parse_version(version) == _parse_version(f"v{version}") == version


@given(_VERSIONS, _BUMP_TYPES)
@example("0.0.0", _BumpType.PATCH)
@example("1.9.9", _BumpType.MINOR)
@example("3.0.2", _BumpType.MAJOR)
def test_bump_version_increments_one_part(version: str, bump_type: _BumpType) -> None:
    """A bump adds one to its part, zeroes the lower ones, and keeps the higher ones."""
    parts = [int(part) for part in version.split(".")]
    index = list(_BumpType).index(bump_type)
    bumped = [*parts[:index], parts[index] + 1, *[0] * (2 - index)]
    expected = ".".join(map(str, bumped))
    assert _bump_version(version, bump_type) == expected
    assert _bump_version(version, bump_type.value) == expected


def test_parse_version_rejects_partial_versions() -> None:
    """Rejects all but three-part versions (vX.Y.Z)."""
    for text in (
        "3.1",
        "v3.1.0rc1",
        "version 3.1.0",
        "\u0661.0.0",
        "\uff11.0.0",
        "01.0.0",
    ):
        with pytest.raises(click.ClickException, match="Invalid release version"):
            _ = _parse_version(text)


def test_bump_version_pads_short_versions() -> None:
    """Pads a short version (a bump type and its value bump the same part)."""
    assert _bump_version("3", _BumpType.PATCH) == "3.0.1"
    assert _bump_version("3", _BumpType.PATCH.value) == "3.0.1"


@pytest.mark.parametrize(
    ("version", "bump_type", "match"),
    [
        # the command line's short aliases aren't bump types here
        ("3.0.2", "m", UNKNOWN_BUMP),
        ("3.0.2", "x", UNKNOWN_BUMP),
        # the bumped X.Y.Z would drop an epoch
        ("1!1.0.0", _BumpType.PATCH, "epoch"),
        ("nope", _BumpType.MAJOR, "'nope'"),
    ],
)
def test_bump_version_refuses_bad_input(
    version: str, bump_type: _BumpType | str, match: str
) -> None:
    """Refuses an unknown bump type, an epoch, and a version it can't parse."""
    with pytest.raises(click.ClickException, match=match):
        _ = _bump_version(version, bump_type)


def test_replace_version_line_keeps_the_quote() -> None:
    """Keeps single quotes and leaves other mentions of the version alone."""
    text = "x = '1.0.0'\n__version__ = '1.0.0'  \n"
    patched = _replace_version_line(text, _VersionKey.MODULE, VERSION, NEW_VERSION)
    assert patched == "x = '1.0.0'\n__version__ = '1.1.0'\n"


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ('version = "0.9.0"\n', 0),
        ('# version = "1.0.0"\n', 0),
        ('version = "1.0.0"\nversion = "1.0.0"\n', 2),
    ],
)
def test_replace_version_line_needs_exactly_one_line(text: str, count: int) -> None:
    """Fails unless exactly one line contains the old version."""
    args = (text, _VersionKey.PYPROJECT, VERSION, NEW_VERSION)

    with pytest.raises(click.ClickException) as error:
        _ = _replace_version_line(*args, path="f.toml")

    assert error.value.message == (
        f"f.toml: found {count} `version = '1.0.0'` lines, expected 1"
    )


@pytest.mark.parametrize(
    "pyproject",
    [
        '[project]\nversion = "1.0.0"  # c\n\n[tool.other]\nversion = "1.0.0"\n',
        '[project]\nversion = "1.0.0"\n\n[tool.other]\nversion = "1.0.0"\n',
    ],
    ids=["comment", "two-tables"],
)
def test_build_bumped_patches_only_the_project_version(pyproject: str) -> None:
    """Patches the [project] version and no other table's."""
    project = Project(Path(), Path(PYPROJECT_FILE), DIST_NAME, PACKAGE, VERSION)
    sources = {
        project.pyproject: pyproject,
        Path(INIT_FILE): INIT,
        Path(CHANGES_FILE): UNRELEASED,
    }
    bumped = _build_bumped(project, NEW_VERSION, TODAY, sources)
    assert bumped[project.pyproject] == pyproject.replace(VERSION, NEW_VERSION, 1)


@pytest.mark.parametrize(
    ("pyproject", "message"),
    [
        # a [project] table that is text in a multiline string
        (f'{STRING_DECOY}[project]\nversion = "1.0.0"\n', CHANGED_MORE),
        # the only version line is in another table
        ('[tool.other]\nversion = "1.0.0"\n', NO_VERSION_LINE),
    ],
)
def test_build_bumped_refuses_a_version_outside_the_project_table(
    pyproject: str, message: str
) -> None:
    """Refuses to patch a version line that isn't in the real ``[project]`` table."""
    project = Project(Path(), Path(PYPROJECT_FILE), DIST_NAME, PACKAGE, VERSION)
    sources = {
        project.pyproject: pyproject,
        Path(INIT_FILE): INIT,
        Path(CHANGES_FILE): UNRELEASED,
    }

    with pytest.raises(click.ClickException) as error:
        _ = _build_bumped(project, NEW_VERSION, TODAY, sources)

    assert error.value.message == message


def test_add_release_date_redates_a_dated_heading() -> None:
    """Redates the version's own heading rather than an unreleased one."""
    text = UNRELEASED.replace("v0.1.0 (2015-06-12)", "v0.1.0 (2015-06-11)")
    patched = _add_release_date(text, "0.1.0", date(2015, 6, 12))
    assert patched == UNRELEASED


def test_add_release_date_retitles_the_unreleased_heading() -> None:
    """Gives an unreleased heading of another version the new version."""
    text = UNRELEASED.replace("v1.0.0 (Unreleased)", "v0.9.0 (unreleased)")
    assert _add_release_date(text, VERSION, TODAY) == CHANGES


def test_add_release_date_inserts_above_the_first_release() -> None:
    """Adds a heading above the newest release when there is none to date."""
    patched = _add_release_date(CHANGES, NEW_VERSION, TODAY)
    heading = "v1.1.0 (2026-12-18)\n-------------------\n\nv1.0.0"
    assert patched == CHANGES.replace("v1.0.0", heading, 1)


def test_add_release_date_appends_to_a_changelog_without_releases() -> None:
    """Adds the heading after the intro when the changelog lists no release."""
    patched = _add_release_date("Changelog\n=========\n\n", VERSION, TODAY)
    assert (
        patched == "Changelog\n=========\n\nv1.0.0 (2026-12-18)\n-------------------\n"
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_bump_patches_files_and_relocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newline: str
) -> None:
    """Patches each file and relocks outside the venv."""
    unreleased = UNRELEASED.replace("v1.0.0 (U", "v1.1.0 (U")
    relative = [PYPROJECT_FILE, INIT_FILE, CHANGES_FILE]
    paths = [tmp_path / path for path in relative]
    project = make_tree(tmp_path)
    _ = paths[0].write_bytes(PYPROJECT.replace("\n", newline).encode())
    _ = paths[1].write_bytes(INIT.replace("\n", newline).encode())
    _ = paths[2].write_bytes(unreleased.replace("\n", newline).encode())
    tools = FakeTools({})
    install_tools(monkeypatch, tools)
    monkeypatch.setenv(VENV_VAR, "/some/venv")
    lines: list[str] = []
    _bump(project, NEW_VERSION, dry_run=False, today=TODAY, report=lines.append)
    assert lines == [
        "Bumped my-pkg from 1.0.0 to 1.1.0",
        "Review and commit these changes, then run `manage release`",
    ]
    expected = [
        PYPROJECT.replace(VERSION, NEW_VERSION),
        INIT.replace(VERSION, NEW_VERSION),
        CHANGES.replace("v1.0.0 (", "v1.1.0 ("),
    ]
    assert [path.read_bytes() for path in paths] == [
        text.replace("\n", newline).encode() for text in expected
    ]
    assert tools.calls == [(UV, LOCK_COMMAND)]
    env = tools.envs[0]
    assert env is not None
    assert VENV_VAR not in env
    assert "PATH" in env


def test_bump_dry_run_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only reports the files it would patch."""
    project = make_tree(tmp_path)
    tools = FakeTools({})
    install_tools(monkeypatch, tools)
    lines: list[str] = []
    _bump(project, "2.0.0", dry_run=True, today=TODAY, report=lines.append)
    assert lines == [
        "Would set 2.0.0 in pyproject.toml",
        "Would set 2.0.0 in my_pkg/__init__.py",
        "Would set 2.0.0 in CHANGES.rst",
        "Would run: uv lock",
    ]
    assert tools.calls == []
    assert project.pyproject.read_text() == PYPROJECT
    assert (tmp_path / CHANGES_FILE).read_text() == CHANGES
    assert (tmp_path / INIT_FILE).read_text() == INIT


@pytest.mark.parametrize(
    ("init", "message"),
    [
        ('__version__ = "0.9.0"\n', r"__init__\.py: found 0"),
        (CONFLICTING_INIT, r"__init__\.py: found 2 `__version__ =` lines, expected 1"),
        (ANNOTATED_CONFLICTING_INIT, r"__init__\.py: found 2"),
    ],
    ids=["missing", "conflicting", "annotated"],
)
def test_bump_leaves_files_alone_when_a_line_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, init: str, message: str
) -> None:
    """Writes nothing when any file can't be patched."""
    project = make_tree(tmp_path)
    _ = (tmp_path / INIT_FILE).write_text(init)
    install_tools(monkeypatch, FakeTools({}))

    with pytest.raises(click.ClickException, match=message):
        _bump(project, NEW_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert project.pyproject.read_text() == PYPROJECT


def test_bump_keeps_a_version_annotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patches an annotated ``__version__`` line and keeps its annotation."""
    project = make_tree(tmp_path)
    _ = (init := tmp_path / INIT_FILE).write_text(ANNOTATED_INIT)
    install_tools(monkeypatch, FakeTools({}))
    _bump(project, NEW_VERSION, dry_run=False, today=TODAY, report=ignore_line)
    assert init.read_text() == ANNOTATED_INIT.replace(VERSION, NEW_VERSION)


# the version-files setting, then the paths it lists
@pytest.mark.parametrize(
    "case",
    [
        ('version-files = ["src/my_pkg/__init__.py"]', "src/my_pkg/__init__.py"),
        ("version-files = []",),
    ],
    ids=["src-layout", "no-files"],
)
def test_bump_patches_the_configured_version_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: tuple[str, ...]
) -> None:
    """Patches pyproject.toml, each listed version file, and the changelog."""
    setting, *paths = case
    pyproject = f"{PYPROJECT}[tool.pkutils.release]\n{setting}\n"
    _ = (tmp_path / PYPROJECT_FILE).write_text(pyproject)
    _ = (tmp_path / CHANGES_FILE).write_text(UNRELEASED)

    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True)
        _ = (tmp_path / path).write_text(INIT)

    project = load_project(tmp_path)
    tools = FakeTools({})
    install_tools(monkeypatch, tools)
    _bump(project, NEW_VERSION, dry_run=False, today=TODAY, report=ignore_line)
    assert project.pyproject.read_text() == pyproject.replace(VERSION, NEW_VERSION)
    assert [(tmp_path / path).read_text() for path in paths] == [
        INIT.replace(VERSION, NEW_VERSION) for _ in paths
    ]
    changes = (tmp_path / CHANGES_FILE).read_text()
    assert changes == CHANGES.replace("v1.0.0 (", "v1.1.0 (")
    assert tools.calls == [(UV, LOCK_COMMAND)]


def test_bump_rejects_an_older_version(tmp_path: Path) -> None:
    """Refuses versions that aren't newer than the current one."""
    project = make_tree(tmp_path)

    with pytest.raises(click.ClickException, match="isn't newer than"):
        _bump(project, VERSION, dry_run=False, today=TODAY, report=ignore_line)


def test_bump_reports_a_failed_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when uv lock does, and puts the files back."""
    project = make_tree(tmp_path)
    paths = (project.pyproject, *project.version_paths, project.changelog_path)
    originals = [path.read_bytes() for path in paths]
    install_tools(monkeypatch, FakeTools({}, {(UV, LOCK_COMMAND): 1}))

    with pytest.raises(click.ClickException, match="`uv lock` failed"):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert [path.read_bytes() for path in paths] == originals


def test_bump_keeps_a_file_edited_during_a_failed_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaves (and names) a file edited while uv lock ran, and restores the rest."""
    project = make_tree(tmp_path)
    changelog, init = project.changelog_path, project.version_paths[0]

    def edit_and_fail(_args: tuple[str, ...]) -> int:
        with changelog.open("a") as writer:
            _ = writer.write("Independent edit\n")

        return 1

    install_tools(monkeypatch, FakeTools({}, {(UV, LOCK_COMMAND): edit_and_fail}))

    with pytest.raises(
        click.ClickException, match=r"(?s)`uv lock` failed.*CHANGES\.rst"
    ):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert changelog.read_text().endswith("Independent edit\n")
    assert (project.pyproject.read_text(), init.read_text()) == (PYPROJECT, INIT)


@pytest.mark.parametrize("content", [None, NOT_UTF8], ids=["directory", "not-utf8"])
def test_bump_keeps_a_file_made_unreadable_during_a_failed_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes | None
) -> None:
    """Leaves (and names) a file replaced by unreadable data, and restores the rest."""
    project = make_tree(tmp_path)
    changelog, init = project.changelog_path, project.version_paths[0]

    def replace_and_fail(_args: tuple[str, ...]) -> int:
        _ = changelog.rename(tmp_path / "moved.rst")

        if content is None:
            changelog.mkdir()
        else:
            _ = changelog.write_bytes(content)

        return 1

    install_tools(monkeypatch, FakeTools({}, {(UV, LOCK_COMMAND): replace_and_fail}))

    with pytest.raises(
        click.ClickException, match=r"(?s)`uv lock` failed.*CHANGES\.rst"
    ):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    current = None if changelog.is_dir() else changelog.read_bytes()
    assert current == content
    assert (project.pyproject.read_text(), init.read_text()) == (PYPROJECT, INIT)


@POSIX_ONLY
def test_bump_restores_the_file_a_redirected_link_pointed_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restores the file it bumped, not the one its link points to after uv lock."""
    project = make_tree(tmp_path)
    link = project.version_paths[0]
    first, second, redirect = _link_version_file(link, BUMPED_INIT)

    def redirect_and_fail(_args: tuple[str, ...]) -> int:
        redirect()
        return 1

    install_tools(monkeypatch, FakeTools({}, {(UV, LOCK_COMMAND): redirect_and_fail}))

    with pytest.raises(click.ClickException, match="`uv lock` failed"):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert (first.read_text(), second.read_text()) == (INIT, BUMPED_INIT)
    assert link.readlink() == Path(second.name)


@POSIX_ONLY
@pytest.mark.parametrize(
    ("lock_code", "outcome", "expected"),
    [
        pytest.param(0, nullcontext(), BUMPED_INIT, id="lock_succeeds"),
        pytest.param(1, LOCK_FAILURE, INIT, id="lock_fails"),
    ],
)
def test_bump_reads_the_file_a_redirected_link_pointed_to(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lock_code: int,
    outcome: AbstractContextManager[object],
    expected: str,
) -> None:
    """Never mixes two files when a link is redirected before the bump's first read."""
    project = make_tree(tmp_path)
    link = project.version_paths[0]
    first, second, redirect = _link_version_file(link, OTHER_INIT)

    def redirect_and_read(
        path: Path, *, missing_ok: bool = False, translate_newlines: bool = True
    ) -> str:
        if link.readlink() == Path(first.name):
            redirect()

        return read_path(
            path, missing_ok=missing_ok, translate_newlines=translate_newlines
        )

    monkeypatch.setattr("manage._release.read_path", redirect_and_read)
    install_tools(monkeypatch, FakeTools({}, {(UV, LOCK_COMMAND): lock_code}))

    with outcome:
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert (first.read_text(), second.read_text()) == (expected, OTHER_INIT)
    assert link.readlink() == Path(second.name)


def _swap_file(path: Path, other: Path) -> None:
    _ = path.rename(path.with_name("old.py"))
    path.symlink_to(other)


def _swap_folder(path: Path, other: Path) -> None:
    _ = path.parent.rename(path.parent.with_name("old"))
    path.parent.symlink_to(other.parent, target_is_directory=True)


def _swap_for_loop(path: Path, _other: Path) -> None:
    _ = path.rename(path.with_name("old.py"))
    path.symlink_to(path.name)


@POSIX_ONLY
@pytest.mark.parametrize(
    "swap", [_swap_file, _swap_folder, _swap_for_loop], ids=["file", "folder", "loop"]
)
def test_bump_leaves_the_file_a_swapped_in_link_points_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: Callable[[Path, Path], None]
) -> None:
    """Names a path replaced by a link during uv lock, and restores the rest."""
    project = make_tree(tmp_path)
    init, changelog = project.version_paths[0], project.changelog_path
    original = changelog.read_text()
    (folder := tmp_path / "other").mkdir()
    _ = (other := folder / init.name).write_text(BUMPED_INIT)

    def swap_and_fail(_args: tuple[str, ...]) -> int:
        swap(init, other)
        return 1

    install_tools(monkeypatch, FakeTools({}, {(UV, LOCK_COMMAND): swap_and_fail}))
    match = rf"(?s)`uv lock` failed.*Not restored .*: {re.escape(INIT_FILE)}$"

    with pytest.raises(click.ClickException, match=match):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert other.read_text() == BUMPED_INIT
    assert (project.pyproject.read_text(), changelog.read_text()) == (
        PYPROJECT,
        original,
    )


@POSIX_ONLY
@pytest.mark.parametrize(
    "swap", [_swap_file, _swap_folder, _swap_for_loop], ids=["file", "folder", "loop"]
)
def test_bump_writes_nothing_after_a_link_is_swapped_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: Callable[[Path, Path], None]
) -> None:
    """Names a path replaced by a link before the first write, even with equal text."""
    project = make_tree(tmp_path)
    init, changelog = project.version_paths[0], project.changelog_path
    original = changelog.read_text()
    (folder := tmp_path / "other").mkdir()
    _ = (other := folder / init.name).write_text(INIT)

    def build_and_swap(
        project: Project, version: str, today: date, sources: FileContents
    ) -> FileContents:
        bumped = _build_bumped(project, version, today, sources)
        swap(init, other)
        return bumped

    monkeypatch.setattr("manage._release._build_bumped", build_and_swap)
    match = f"Nothing was bumped.*: {re.escape(INIT_FILE)}$"

    with pytest.raises(click.ClickException, match=match):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert other.read_text() == INIT
    assert (project.pyproject.read_text(), changelog.read_text()) == (
        PYPROJECT,
        original,
    )


def test_bump_keeps_a_file_edited_before_the_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names a file edited after it was read, and writes nothing."""
    project = make_tree(tmp_path)
    init = project.version_paths[0]

    def build_and_edit(
        project: Project, version: str, today: date, sources: FileContents
    ) -> FileContents:
        bumped = _build_bumped(project, version, today, sources)
        _ = init.write_text(OTHER_INIT)
        return bumped

    monkeypatch.setattr("manage._release._build_bumped", build_and_edit)
    match = f"Nothing was bumped.*: {re.escape(INIT_FILE)}$"

    with pytest.raises(click.ClickException, match=match):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert init.read_text() == OTHER_INIT
    assert project.pyproject.read_text() == PYPROJECT


def test_bump_keeps_a_file_edited_while_others_are_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaves (and names) the changelog when it's edited after an earlier restore."""
    project = make_tree(tmp_path)
    changelog, init = project.changelog_path, project.version_paths[0]
    writes: list[Path] = []

    def edit_on_restoring_init(path: Path) -> None:
        # the bump writes the version file once, then the restore writes it again
        if path.parent == init.parent:
            writes.append(path)

            if len(writes) == TWO_WRITES:
                with changelog.open("a") as writer:
                    _ = writer.write("Independent edit\n")

    _before_writes(monkeypatch, edit_on_restoring_init)
    install_tools(monkeypatch, FakeTools({}, {(UV, LOCK_COMMAND): 1}))

    with pytest.raises(
        click.ClickException, match=r"(?s)`uv lock` failed.*CHANGES\.rst"
    ):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert changelog.read_text().endswith("Independent edit\n")
    assert (project.pyproject.read_text(), init.read_text()) == (PYPROJECT, INIT)


def test_bump_restores_the_files_after_a_failed_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that fails partway puts the files already written back."""
    project = make_tree(tmp_path)
    paths = (project.pyproject, *project.version_paths, project.changelog_path)
    originals = [path.read_bytes() for path in paths]
    writes: list[Path] = []

    def fail_second_write(path: Path) -> None:
        writes.append(path)

        if len(writes) == TWO_WRITES:
            raise PermissionError(path)

    _before_writes(monkeypatch, fail_second_write)
    install_tools(monkeypatch, FakeTools({}))

    with pytest.raises(PermissionError):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert [path.read_bytes() for path in paths] == originals


def test_bump_keeps_a_file_whose_write_fails_partway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that fails after emptying its file keeps the old bytes and no litter."""
    project = make_tree(tmp_path)
    init = project.version_paths[0]
    original, replace = init.read_bytes(), Path.replace

    # a write in place fails after emptying the file
    def empty_and_fail(path: Path) -> None:
        if path == init:
            os.truncate(path, 0)
            raise OSError(path)

    # a write through a temporary file fails after writing it
    def fail_the_swap(temp: Path, target: Path) -> Path:
        if target == init:
            raise OSError(target)

        return replace(temp, target)

    _before_writes(monkeypatch, empty_and_fail)
    monkeypatch.setattr(Path, "replace", fail_the_swap)
    install_tools(monkeypatch, FakeTools({}))

    with pytest.raises(OSError, match="__init__"):
        _bump(project, PATCH_VERSION, dry_run=False, today=TODAY, report=ignore_line)

    assert init.read_bytes() == original
    assert [path.name for path in init.parent.iterdir()] == ["__init__.py"]


def test_add_release_date_dates_a_heading_at_the_end() -> None:
    """Finds a heading whose underline ends the text."""
    edited = _add_release_date(
        "v1.1.0 (Unreleased)\n-------------------", NEW_VERSION, TODAY
    )
    assert edited.count("v1.1.0") == 1
    assert [release.date for release in _gen_changelog_releases(edited)] == [
        TODAY.isoformat()
    ]


@pytest.mark.parametrize(
    ("args", "version"),
    [
        (["n", "-d"], NEW_VERSION),
        (["major", "--dry-run"], "2.0.0"),
        (["v1.0.5", "--dry-run"], "1.0.5"),
    ],
)
def test_bump_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], version: str
) -> None:
    """Bumps by type or to a set version."""
    _ = make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(BUMP_COMMAND, args)
    assert result.exit_code == 0, result.output
    assert result.output.startswith(f"Would set {version} in pyproject.toml\n")


def test_bump_command_echoes_the_current_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shows the current version and changes nothing when given no target."""
    project = make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(BUMP_COMMAND, [])
    assert result.exit_code == 0, result.output
    assert result.output == "Current version: 1.0.0\n"
    assert project.pyproject.read_text() == PYPROJECT
    assert (tmp_path / INIT_FILE).read_text() == INIT
    assert (tmp_path / CHANGES_FILE).read_text() == CHANGES


@pytest.mark.parametrize(
    ("version", "args", "message"),
    [
        (VERSION, ["x"], "Invalid release version 'x'"),
        ("not.a.version", ["2.0.0", "-d"], "Invalid current version 'not.a.version'"),
    ],
    ids=["target", "current"],
)
def test_bump_command_refuses_a_bad_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    args: list[str],
    message: str,
) -> None:
    """Refuses invalid targets and set versions over an invalid current one."""
    _ = make_tree(tmp_path)
    _ = (tmp_path / PYPROJECT_FILE).write_text(PYPROJECT.replace(VERSION, version))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(BUMP_COMMAND, args)
    assert result.exit_code == 1
    assert f"Error: {message}" in result.output


def test_get_release_finds_nothing_without_headings() -> None:
    """Finds no section in a changelog without release headings."""
    assert _get_changelog_release("Changelog\n=========\n", VERSION) is None


@st.composite
def _version_sources(draw: st.DrawFn) -> tuple[str, _VersionKey, str, str]:
    """Selects a source with one ``key = "old"`` line among fillers and decoys."""
    key = draw(_VERSION_KEYS)
    old, new = draw(_VERSION_PAIRS)
    decoys = [f'{key}_info = "{old}"', f'# {key} = "{new}"', f'    {key} = "{old}"']
    decoy_lines = st.sampled_from(decoys)
    fillers = st.lists(_FILLER_LINES | decoy_lines, max_size=3)
    gap = st.sampled_from(["", " ", "  ", "\t"])
    quote = draw(_QUOTES)
    comment = draw(_TRAILING_COMMENTS)
    line = f"{key}{draw(gap)}={draw(gap)}{quote}{old}{quote}{comment}"
    lines = [*draw(fillers), line, *draw(fillers)]
    eol = draw(LINE_BREAKS)
    endings = st.sampled_from(["", eol])
    source = eol.join(lines) + draw(endings)
    return source, key, old, new


@given(_version_sources())
@example(('version = "1.0.0"\n', _VersionKey.PYPROJECT, VERSION, PATCH_VERSION))
@example(("x\n__version__='0.9.0'  # keep \n", _VersionKey.MODULE, "0.9.0", "0.10.0"))
@example(('version = "1.0.0"\r\n', _VersionKey.PYPROJECT, VERSION, PATCH_VERSION))
def test_replace_version_line_round_trips(
    case: tuple[str, _VersionKey, str, str],
) -> None:
    """Replaces ``old`` with ``new``, then ``new`` with ``old``."""
    source, key, old, new = case
    patched = _replace_version_line(source, key, old, new)
    assert _replace_version_line(patched, key, new, old) == source


def _format_section(version: str, label: str, body: str) -> str:
    """Formats a changelog section's underlined heading and body."""
    heading = f"v{version} ({label})"
    return f"{heading}\n{'-' * len(heading)}\n\n{body}\n\n"


@st.composite
def _changelogs(draw: st.DrawFn) -> tuple[str, str, str]:
    """Selects a changelog, the version to date, and the body it reads back with."""
    version, other, *older = draw(_CHANGELOG_VERSIONS)
    headed = st.sampled_from([version, other])
    named = draw(headed)
    unreleased = st.sampled_from(["Unreleased", "unreleased", "UNRELEASED"])
    label = draw(unreleased | DATES.map(date.isoformat))
    body = draw(_BODIES)
    kept = named == version or not label[0].isdigit()
    dated = (_format_section(v, draw(DATES).isoformat(), draw(_BODIES)) for v in older)
    source = f"Changelog\n=========\n\n{_format_section(named, label, body)}"
    newline = draw(LINE_BREAKS)
    changelog = (source + "".join(dated)).replace("\n", newline)
    return changelog, version, body.replace("\n", newline) if kept else ""


@given(_changelogs(), DATES)
@example(
    ("v1.1.0 (Unreleased)\n-------------------\n\n- New.\n", NEW_VERSION, "- New."),
    TODAY,
)
@example(
    (_format_section("2.0.0", "Unreleased", "- A."), "1.9.0", "- A."),
    date(2026, 1, 1),
)
@example(
    (
        "v1.1.0 (Unreleased)\r\n-------------------\r\n\r\nAdded\r\n~~~~~\r\n",
        NEW_VERSION,
        "Added\r\n~~~~~",
    ),
    TODAY,
)
@example(("Changelog\r\n=========\r\n\r\n", VERSION, ""), TODAY)
def test_add_release_date_reads_back(case: tuple[str, str, str], today: date) -> None:
    """Dating a version leaves one section dated today."""
    source, version, body = case
    newline = "\r\n" if "\r\n" in source else "\n"
    dated = _add_release_date(source, version, today)
    releases = _gen_changelog_releases(dated)
    found = [release for release in releases if release.version == version]
    assert found == [_ChangelogRelease(version, today.isoformat(), body.strip())]
    assert dated.count("\n") == dated.count(newline)


@st.composite
def _pyprojects(draw: st.DrawFn) -> tuple[str, str, str]:
    """Selects TOML tables that may assign ``version = "old"`` and two versions."""
    old, new = draw(_VERSION_PAIRS)
    others = draw(_OTHER_TABLES)
    orders = st.permutations([PROJECT_TABLE, *others])
    names = draw(orders)
    version_line = f'version = "{old}"'
    top = st.sampled_from([version_line, 'name = "top"'])
    preambles = st.lists(top, unique=True, max_size=2)
    preamble = draw(preambles)
    eol = draw(LINE_BREAKS)

    headers = st.sampled_from(["[{}]", "[ {} ]", "[{}]  # a comment"])
    lines = st.lists(_TABLE_LINES, unique=True, max_size=4)
    tables: list[list[str]] = []

    for name in names:
        header = "[{}]" if name[0] == "[" else draw(headers)
        has_version = name == PROJECT_TABLE or draw(FLAGS)
        shuffles = st.permutations([*draw(lines), *[version_line] * has_version])
        tables.append([header.format(name), *draw(shuffles)])

    source = eol.join([*preamble, *chain.from_iterable(tables)]) + eol
    return source, old, new


@given(_pyprojects())
@example(('version = "1.0.0"\n[project]\nversion = "1.0.0"\n', VERSION, NEW_VERSION))
@example(
    (
        '[project]\nversion = "1.0.0"\n[tool.x]\nversion = "1.0.0"\n',
        VERSION,
        "2.0.0",
    )
)
@example(('[project]\r\nversion = "1.0.0"\r\n[tool.x]\r\n', VERSION, PATCH_VERSION))
def test_replace_project_version_changes_only_its_table(
    case: tuple[str, str, str],
) -> None:
    """Bumping the ``[project]`` version changes nothing outside that table's span."""
    source, old, new = case
    patched = _replace_project_version(source, old, new, PYPROJECT_FILE)
    [(start, end)] = _gen_table_spans(source, PROJECT_TABLE)
    expected = tomllib.loads(source)
    expected[PROJECT_TABLE]["version"] = new
    assert patched[:start] == source[:start]
    assert patched[len(patched) - len(source) + end :] == source[end:]
    assert tomllib.loads(patched) == expected


@given(_pyprojects())
@example(("[project]\nversion = '1.0.0'\n[ tool.x ]  # c\n", VERSION, PATCH_VERSION))
@example(("[project]\r\nversion = '1.0.0'\r\n[tool.x]\r\n", VERSION, PATCH_VERSION))
def test_gen_table_spans_tile_the_tables(case: tuple[str, str, str]) -> None:
    """Splits the text after the first header into table body spans at each header."""
    source, *_ = case
    headers = list(_TABLE_HEADER_RE.finditer(source))
    names = {header["name"].strip() for header in headers}
    spans = sorted(chain.from_iterable(_gen_table_spans(source, n) for n in names))
    gaps = [source[end:start] for (_, end), (start, _) in pairwise(spans)]
    assert (spans[0][0], spans[-1][1]) == (headers[0].end(), len(source))
    assert all(map(_TABLE_HEADER_RE.fullmatch, gaps))
    assert len(spans) == len(headers)


def _scan_table_spans(source: str, table: str) -> list[tuple[int, int]]:
    """Finds a table's spans line by line, from its header's end to the next header."""
    headers: list[tuple[str, int, int]] = []
    offset = 0

    # a CRLF line's "\r" ends its header (so the span starts after it), not its name
    for line in source.split("\n"):
        if header := _TABLE_HEADER_RE.fullmatch(line.removesuffix("\r")):
            headers.append((header["name"].strip(), offset, offset + len(line)))

        offset += len(line) + 1

    ends = [start for _, start, _ in headers[1:]] + [len(source)]
    pairs = zip(headers, ends, strict=False)
    return [(start, end) for (name, _, start), end in pairs if name == table]


@given(_OUTLINES, _TABLE_QUERIES)
@example("[ project ]\nversion = '1'\n[tool.x]", PROJECT_TABLE)
@example("  [tool.y]\n[tool.x] junk\n[]\n", "")
@example("[project]\r\nk = [1]\r\n[tool.x]  # a comment\r\n", PROJECT_TABLE)
def test_gen_table_spans_matches_a_line_scanner(source: str, table: str) -> None:
    """Finds the same table spans as a line-by-line scan."""
    assert list(_gen_table_spans(source, table)) == _scan_table_spans(source, table)


@given(_CHANGELOG_TEXT)
@example("v1.0.0 (a)\n-\nv1.0.1 (b)\n-\n``x``\nA\n~\n")
def test_changelog_readers_take_any_text(text: str) -> None:
    """Splits and converts text without raising."""
    _ = list(_gen_changelog_releases(text))
    assert isinstance(_to_markdown(text), str)
