"""Tests parsing and bumping versions, and editing and reading the changelog."""

from __future__ import annotations

from datetime import date
from itertools import chain, pairwise
from pathlib import Path

import click
import pytest
import tomllib
from click.testing import CliRunner
from hypothesis import example, given
from hypothesis import strategies as st

from manage._project import Project, load_project
from manage._release import (
    BUMP_COMMAND,
    TABLE_HEADER_RE,
    BumpType,
    Release,
    _gen_table_spans,
    _replace_table_version,
    add_release_date,
    build_bumped,
    bump,
    bump_version,
    gen_releases,
    get_release,
    parse_version,
    replace_version_line,
    to_markdown,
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
from tests.strategies import FLAGS, LINE_BREAKS

_VERSION_PARTS = st.integers(0, 10**6)

_VERSIONS = st.tuples(*[_VERSION_PARTS] * 3).map(
    lambda parts: ".".join(map(str, parts))
)

_VERSION_PAIRS = st.lists(_VERSIONS, min_size=2, max_size=2, unique=True)
_BUMP_TYPES = st.sampled_from(BumpType)

_FILLER_CHARS = st.characters(
    codec="ascii", exclude_characters="=\n\r\x0b\x0c\x1c\x1d\x1e"
)

_FILLER_LINES = st.text(_FILLER_CHARS, max_size=12)
_VERSION_KEYS = st.sampled_from(["version", "__version__"])
_QUOTES = st.sampled_from("\"'")
_NO_COMMENT = st.just("")
_TRAILING_COMMENTS = _NO_COMMENT | _FILLER_LINES.map("  # {}".format)
_BODY_EXTRAS = st.sampled_from(["", "Added\n~~~~~", "- ``py.typed``"])
_BODY_LINES = _FILLER_LINES.map("- {}".format) | _BODY_EXTRAS
_BODIES = st.lists(_BODY_LINES, max_size=4).map("\n".join)
_CHANGELOG_VERSIONS = st.lists(_VERSIONS, min_size=2, max_size=4, unique=True)
_RELEASE_DATES = st.dates()
_TABLE_NAMES = ["project", "build-system", "tool.x", "tool.y", "[tool.z]"]
_TABLE_LINES = st.sampled_from(['name = "pkg"', "k = [1]", "# [project]", "", "x = 1"])
_OTHER_TABLE_NAMES = st.sampled_from(_TABLE_NAMES[1:])
_OTHER_TABLES = st.lists(_OTHER_TABLE_NAMES, unique=True, max_size=4)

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
_TABLE_QUERIES = st.sampled_from(["project", "tool.x", "tool.y", "[tool.z]", ""])
_TEXT_SNIPPETS = st.text(max_size=8)

_CHANGELOG_PIECES = st.sampled_from(
    ["v1.0.0 (x)\n-\n", "v1.0.1 ()\n--\n", "A\n~~\n", "``a``", "\n"]
)

_CHANGELOG_TEXT = st.lists(_TEXT_SNIPPETS | _CHANGELOG_PIECES, max_size=8).map("".join)
TODAY = date(2026, 12, 18)
TWO_WRITES = 2
CONFLICTING_INIT = f'{INIT}__version__ = "0.9.5"\n'


@given(_VERSIONS)
@example("0.0.0")
def test_parse_version_round_trips(version: str) -> None:
    """Reads ``X.Y.Z`` and ``vX.Y.Z`` back as the same version."""
    assert parse_version(version) == parse_version(f"v{version}") == version


@given(_VERSIONS, _BUMP_TYPES)
@example("0.0.0", BumpType.PATCH)
@example("1.9.9", BumpType.MINOR)
@example("3.0.2", BumpType.MAJOR)
def test_bump_version_increments_one_part(version: str, bump_type: BumpType) -> None:
    """A bump adds one to its part, zeroes the lower ones, and keeps the higher ones."""
    parts = [int(part) for part in version.split(".")]
    index = list(BumpType).index(bump_type)
    bumped = [*parts[:index], parts[index] + 1, *[0] * (2 - index)]
    expected = ".".join(map(str, bumped))
    assert bump_version(version, bump_type) == expected
    assert bump_version(version, bump_type.value) == expected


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
            _ = parse_version(text)


def test_bump_version_pads_short_versions() -> None:
    """Pads a short version (a bump type and its value bump the same part)."""
    assert bump_version("3", BumpType.PATCH) == "3.0.1"
    assert bump_version("3", BumpType.PATCH.value) == "3.0.1"


@pytest.mark.parametrize("bump_type", ["m", "x"])
def test_bump_version_rejects_an_unknown_bump_type(bump_type: str) -> None:
    """Refuses the command line's short aliases too."""
    with pytest.raises(
        click.ClickException, match="expected one of major, minor, patch"
    ):
        _ = bump_version("3.0.2", bump_type)


def test_bump_version_rejects_an_epoch() -> None:
    """Refuses an epoch, which the bumped ``X.Y.Z`` would drop."""
    with pytest.raises(click.ClickException, match="epoch"):
        _ = bump_version("1!1.0.0", BumpType.PATCH)


def test_bump_version_rejects_an_invalid_current_version() -> None:
    """Names the version it can't parse."""
    with pytest.raises(click.ClickException, match="'nope'"):
        _ = bump_version("nope", BumpType.MAJOR)


def test_replace_version_line_keeps_the_quote() -> None:
    """Keeps single quotes and leaves other mentions of the version alone."""
    text = "x = '1.0.0'\n__version__ = '1.0.0'  \n"
    patched = replace_version_line(text, "__version__", "1.0.0", "1.1.0")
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
    with pytest.raises(click.ClickException) as error:
        _ = replace_version_line(text, "version", "1.0.0", "1.1.0", filename="f.toml")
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
    project = Project(Path(), Path("pyproject.toml"), "my-pkg", "my_pkg", "1.0.0")
    sources = {
        project.pyproject: pyproject,
        Path("my_pkg/__init__.py"): INIT,
        Path("CHANGES.rst"): UNRELEASED,
    }
    bumped = build_bumped(project, "1.1.0", TODAY, sources)
    assert bumped[project.pyproject] == pyproject.replace("1.0.0", "1.1.0", 1)


def test_build_bumped_refuses_a_version_line_in_a_string() -> None:
    """Refuses to patch a ``[project]`` table that is text in a multiline string."""
    project = Project(Path(), Path("pyproject.toml"), "my-pkg", "my_pkg", "1.0.0")
    decoy = "[tool.other]\nnote = '''\n[project]\nversion = \"1.0.0\"\n'''\n"
    sources = {
        project.pyproject: f'{decoy}[project]\nversion = "1.0.0"\n',
        Path("my_pkg/__init__.py"): INIT,
        Path("CHANGES.rst"): UNRELEASED,
    }
    with pytest.raises(click.ClickException) as error:
        _ = build_bumped(project, "1.1.0", TODAY, sources)
    assert error.value.message == (
        "pyproject.toml: the bump changed more than [project].version"
    )


def test_build_bumped_needs_the_version_in_the_project_table() -> None:
    """Refuses a pyproject.toml whose only version line is in another table."""
    project = Project(Path(), Path("pyproject.toml"), "my-pkg", "my_pkg", "1.0.0")
    sources = {
        project.pyproject: '[tool.other]\nversion = "1.0.0"\n',
        Path("my_pkg/__init__.py"): INIT,
        Path("CHANGES.rst"): UNRELEASED,
    }
    with pytest.raises(click.ClickException) as error:
        _ = build_bumped(project, "1.1.0", TODAY, sources)
    assert error.value.message == (
        "pyproject.toml [project]: found 0 `version = '1.0.0'` lines, expected 1"
    )


def test_add_release_date_redates_a_dated_heading() -> None:
    """Redates the version's own heading rather than an unreleased one."""
    text = UNRELEASED.replace("v0.1.0 (2015-06-12)", "v0.1.0 (2015-06-11)")
    patched = add_release_date(text, "0.1.0", date(2015, 6, 12))
    assert patched == UNRELEASED


def test_add_release_date_retitles_the_unreleased_heading() -> None:
    """Gives an unreleased heading of another version the new version."""
    text = UNRELEASED.replace("v1.0.0 (Unreleased)", "v0.9.0 (unreleased)")
    assert add_release_date(text, "1.0.0", TODAY) == CHANGES


def test_add_release_date_inserts_above_the_first_release() -> None:
    """Adds a heading above the newest release when there is none to date."""
    patched = add_release_date(CHANGES, "1.1.0", TODAY)
    heading = "v1.1.0 (2026-12-18)\n-------------------\n\nv1.0.0"
    assert patched == CHANGES.replace("v1.0.0", heading, 1)


def test_add_release_date_appends_to_a_changelog_without_releases() -> None:
    """Adds the heading after the intro when the changelog lists no release."""
    patched = add_release_date("Changelog\n=========\n\n", "1.0.0", TODAY)
    assert (
        patched == "Changelog\n=========\n\nv1.0.0 (2026-12-18)\n-------------------\n"
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_bump_patches_files_and_relocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newline: str
) -> None:
    """Patches each file and relocks outside the venv."""
    unreleased = UNRELEASED.replace("v1.0.0 (U", "v1.1.0 (U")
    names = ["pyproject.toml", "my_pkg/__init__.py", "CHANGES.rst"]
    paths = [tmp_path / name for name in names]
    project = make_tree(tmp_path)
    _ = paths[0].write_bytes(PYPROJECT.replace("\n", newline).encode())
    _ = paths[1].write_bytes(INIT.replace("\n", newline).encode())
    _ = paths[2].write_bytes(unreleased.replace("\n", newline).encode())
    tools = FakeTools({})
    install_tools(monkeypatch, tools)
    monkeypatch.setenv("VIRTUAL_ENV", "/some/venv")
    lines: list[str] = []
    bump(project, "1.1.0", dry_run=False, today=TODAY, report=lines.append)
    assert lines == [
        "Bumped my-pkg from 1.0.0 to 1.1.0",
        "Review and commit these changes, then run `manage release`",
    ]
    expected = [
        PYPROJECT.replace("1.0.0", "1.1.0"),
        INIT.replace("1.0.0", "1.1.0"),
        CHANGES.replace("v1.0.0 (", "v1.1.0 ("),
    ]
    assert [path.read_bytes() for path in paths] == [
        text.replace("\n", newline).encode() for text in expected
    ]
    assert tools.calls == [("uv", "lock")]
    env = tools.envs[0]
    assert env is not None
    assert "VIRTUAL_ENV" not in env
    assert "PATH" in env


def test_bump_dry_run_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only reports the files it would patch."""
    project = make_tree(tmp_path)
    tools = FakeTools({})
    install_tools(monkeypatch, tools)
    lines: list[str] = []
    bump(project, "2.0.0", dry_run=True, today=TODAY, report=lines.append)
    assert lines == [
        "Would set 2.0.0 in pyproject.toml",
        "Would set 2.0.0 in my_pkg/__init__.py",
        "Would set 2.0.0 in CHANGES.rst",
        "Would run: uv lock",
    ]
    assert tools.calls == []
    assert project.pyproject.read_text() == PYPROJECT
    assert (tmp_path / "CHANGES.rst").read_text() == CHANGES
    assert (tmp_path / "my_pkg/__init__.py").read_text() == INIT


@pytest.mark.parametrize(
    ("init", "message"),
    [
        ('__version__ = "0.9.0"\n', r"__init__\.py: found 0"),
        (CONFLICTING_INIT, r"__init__\.py: found 2 `__version__ =` lines, expected 1"),
    ],
    ids=["missing", "conflicting"],
)
def test_bump_leaves_files_alone_when_a_line_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, init: str, message: str
) -> None:
    """Writes nothing when any file can't be patched."""
    project = make_tree(tmp_path)
    _ = (tmp_path / "my_pkg/__init__.py").write_text(init)
    install_tools(monkeypatch, FakeTools({}))
    with pytest.raises(click.ClickException, match=message):
        bump(project, "1.1.0", dry_run=False, today=TODAY, report=ignore_line)
    assert project.pyproject.read_text() == PYPROJECT


@pytest.mark.parametrize(
    "names", [["src/my_pkg/__init__.py"], []], ids=["src-layout", "no-files"]
)
def test_bump_patches_the_configured_version_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: list[str]
) -> None:
    """Patches pyproject.toml, each listed version file, and the changelog."""
    listed = ", ".join(f'"{name}"' for name in names)
    pyproject = f"{PYPROJECT}[tool.pkutils.release]\nversion-files = [{listed}]\n"
    _ = (tmp_path / "pyproject.toml").write_text(pyproject)
    _ = (tmp_path / "CHANGES.rst").write_text(UNRELEASED)

    for name in names:
        (tmp_path / name).parent.mkdir(parents=True)
        _ = (tmp_path / name).write_text(INIT)

    project = load_project(tmp_path)
    tools = FakeTools({})
    install_tools(monkeypatch, tools)
    bump(project, "1.1.0", dry_run=False, today=TODAY, report=ignore_line)
    assert project.pyproject.read_text() == pyproject.replace("1.0.0", "1.1.0")
    assert [(tmp_path / name).read_text() for name in names] == [
        INIT.replace("1.0.0", "1.1.0") for _ in names
    ]
    changes = (tmp_path / "CHANGES.rst").read_text()
    assert changes == CHANGES.replace("v1.0.0 (", "v1.1.0 (")
    assert tools.calls == [("uv", "lock")]


def test_bump_rejects_an_older_version(tmp_path: Path) -> None:
    """Refuses versions that aren't newer than the current one."""
    project = make_tree(tmp_path)
    with pytest.raises(click.ClickException, match="isn't newer than"):
        bump(project, "1.0.0", dry_run=False, today=TODAY, report=ignore_line)


def test_bump_reports_a_failed_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when uv lock does, and puts the files back."""
    project = make_tree(tmp_path)
    paths = (project.pyproject, *project.version_paths, project.changelog_path)
    originals = [path.read_bytes() for path in paths]
    install_tools(monkeypatch, FakeTools({}, {("uv", "lock"): 1}))
    with pytest.raises(click.ClickException, match="`uv lock` failed"):
        bump(project, "1.0.1", dry_run=False, today=TODAY, report=ignore_line)
    assert [path.read_bytes() for path in paths] == originals


def test_bump_restores_the_files_after_a_failed_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that fails partway puts the files already written back."""
    project = make_tree(tmp_path)
    paths = (project.pyproject, *project.version_paths, project.changelog_path)
    originals = [path.read_bytes() for path in paths]
    write_text, writes = Path.write_text, [0]

    def fail_second_write(
        path: Path, data: str, encoding: str | None = None, newline: str | None = None
    ) -> int:
        writes[0] += 1

        if writes[0] == TWO_WRITES:
            raise PermissionError(path)

        return write_text(path, data, encoding=encoding, newline=newline)

    monkeypatch.setattr(Path, "write_text", fail_second_write)
    install_tools(monkeypatch, FakeTools({}))
    with pytest.raises(PermissionError):
        bump(project, "1.0.1", dry_run=False, today=TODAY, report=ignore_line)
    assert [path.read_bytes() for path in paths] == originals


def test_add_release_date_dates_a_heading_at_the_end() -> None:
    """Finds a heading whose underline ends the text."""
    edited = add_release_date(
        "v1.1.0 (Unreleased)\n-------------------", "1.1.0", TODAY
    )
    assert edited.count("v1.1.0") == 1
    assert [release.date for release in gen_releases(edited)] == [TODAY.isoformat()]


@pytest.mark.parametrize(
    ("args", "version"),
    [
        (["n", "-d"], "1.1.0"),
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
    assert (tmp_path / "my_pkg/__init__.py").read_text() == INIT
    assert (tmp_path / "CHANGES.rst").read_text() == CHANGES


@pytest.mark.parametrize(
    ("version", "args", "message"),
    [
        ("1.0.0", ["x"], "Invalid release version 'x'"),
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
    _ = (tmp_path / "pyproject.toml").write_text(PYPROJECT.replace("1.0.0", version))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(BUMP_COMMAND, args)
    assert result.exit_code == 1
    assert f"Error: {message}" in result.output


def test_get_release_finds_nothing_without_headings() -> None:
    """Finds no section in a changelog without release headings."""
    assert get_release("Changelog\n=========\n", "1.0.0") is None


@st.composite
def _version_sources(draw: st.DrawFn) -> tuple[str, str, str, str]:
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
@example(('version = "1.0.0"\n', "version", "1.0.0", "1.0.1"))
@example(("x\n__version__='0.9.0'  # keep \n", "__version__", "0.9.0", "0.10.0"))
@example(('version = "1.0.0"\r\n', "version", "1.0.0", "1.0.1"))
def test_replace_version_line_round_trips(case: tuple[str, str, str, str]) -> None:
    """Replaces ``old`` with ``new``, then ``new`` with ``old``."""
    source, key, old, new = case
    patched = replace_version_line(source, key, old, new)
    assert replace_version_line(patched, key, new, old) == source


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
    label = draw(unreleased | _RELEASE_DATES.map(date.isoformat))
    body = draw(_BODIES)
    kept = named == version or not label[0].isdigit()
    dated = (
        _format_section(v, draw(_RELEASE_DATES).isoformat(), draw(_BODIES))
        for v in older
    )
    source = f"Changelog\n=========\n\n{_format_section(named, label, body)}"
    newline = draw(LINE_BREAKS)
    changelog = (source + "".join(dated)).replace("\n", newline)
    return changelog, version, body.replace("\n", newline) if kept else ""


@given(_changelogs(), _RELEASE_DATES)
@example(
    ("v1.1.0 (Unreleased)\n-------------------\n\n- New.\n", "1.1.0", "- New."),
    date(2026, 12, 18),
)
@example(
    (_format_section("2.0.0", "Unreleased", "- A."), "1.9.0", "- A."),
    date(2026, 1, 1),
)
@example(
    (
        "v1.1.0 (Unreleased)\r\n-------------------\r\n\r\nAdded\r\n~~~~~\r\n",
        "1.1.0",
        "Added\r\n~~~~~",
    ),
    date(2026, 12, 18),
)
@example(("Changelog\r\n=========\r\n\r\n", "1.0.0", ""), date(2026, 12, 18))
def test_add_release_date_reads_back(case: tuple[str, str, str], today: date) -> None:
    """Dating a version leaves one section dated today."""
    source, version, body = case
    newline = "\r\n" if "\r\n" in source else "\n"
    dated = add_release_date(source, version, today)
    found = [release for release in gen_releases(dated) if release.version == version]
    assert found == [Release(version, today.isoformat(), body.strip())]
    assert dated.count("\n") == dated.count(newline)


@st.composite
def _pyprojects(draw: st.DrawFn) -> tuple[str, str, str]:
    """Selects TOML tables that may assign ``version = "old"`` and two versions."""
    old, new = draw(_VERSION_PAIRS)
    others = draw(_OTHER_TABLES)
    orders = st.permutations(["project", *others])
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
        has_version = name == "project" or draw(FLAGS)
        shuffles = st.permutations([*draw(lines), *[version_line] * has_version])
        tables.append([header.format(name), *draw(shuffles)])

    source = eol.join([*preamble, *chain.from_iterable(tables)]) + eol
    return source, old, new


@given(_pyprojects())
@example(('version = "1.0.0"\n[project]\nversion = "1.0.0"\n', "1.0.0", "1.1.0"))
@example(
    ('[project]\nversion = "1.0.0"\n[tool.x]\nversion = "1.0.0"\n', "1.0.0", "2.0.0")
)
@example(('[project]\r\nversion = "1.0.0"\r\n[tool.x]\r\n', "1.0.0", "1.0.1"))
def test_replace_table_version_changes_only_the_project_table(
    case: tuple[str, str, str],
) -> None:
    """Bumping the ``[project]`` version changes nothing outside that table's span."""
    source, old, new = case
    patched = _replace_table_version(source, "project", old, new, "pyproject.toml")
    [(start, end)] = _gen_table_spans(source, "project")
    expected = tomllib.loads(source)
    expected["project"]["version"] = new
    assert patched[:start] == source[:start]
    assert patched[len(patched) - len(source) + end :] == source[end:]
    assert tomllib.loads(patched) == expected


@given(_pyprojects())
@example(("[project]\nversion = '1.0.0'\n[ tool.x ]  # c\n", "1.0.0", "1.0.1"))
@example(("[project]\r\nversion = '1.0.0'\r\n[tool.x]\r\n", "1.0.0", "1.0.1"))
def test_gen_table_spans_tile_the_tables(case: tuple[str, str, str]) -> None:
    """Splits the text after the first header into table body spans at each header."""
    source, *_ = case
    headers = list(TABLE_HEADER_RE.finditer(source))
    names = {header["name"].strip() for header in headers}
    spans = sorted(chain.from_iterable(_gen_table_spans(source, n) for n in names))
    gaps = [source[end:start] for (_, end), (start, _) in pairwise(spans)]
    assert (spans[0][0], spans[-1][1]) == (headers[0].end(), len(source))
    assert all(map(TABLE_HEADER_RE.fullmatch, gaps))
    assert len(spans) == len(headers)


def _scan_table_spans(source: str, table: str) -> list[tuple[int, int]]:
    """Finds a table's spans line by line, from its header's end to the next header."""
    headers: list[tuple[str, int, int]] = []
    offset = 0

    # a CRLF line's "\r" ends its header (so the span starts after it), not its name
    for line in source.split("\n"):
        if header := TABLE_HEADER_RE.fullmatch(line.removesuffix("\r")):
            headers.append((header["name"].strip(), offset, offset + len(line)))

        offset += len(line) + 1

    ends = [start for _, start, _ in headers[1:]] + [len(source)]
    pairs = zip(headers, ends, strict=False)
    return [(start, end) for (name, _, start), end in pairs if name == table]


@given(_OUTLINES, _TABLE_QUERIES)
@example("[ project ]\nversion = '1'\n[tool.x]", "project")
@example("  [tool.y]\n[tool.x] junk\n[]\n", "")
@example("[project]\r\nk = [1]\r\n[tool.x]  # a comment\r\n", "project")
def test_gen_table_spans_matches_a_line_scanner(source: str, table: str) -> None:
    """Finds the same table spans as a line-by-line scan."""
    assert list(_gen_table_spans(source, table)) == _scan_table_spans(source, table)


@given(_CHANGELOG_TEXT)
@example("v1.0.0 (a)\n-\nv1.0.1 (b)\n-\n``x``\nA\n~\n")
def test_changelog_readers_take_any_text(text: str) -> None:
    """Splits and converts text without raising."""
    _ = list(gen_releases(text))
    assert isinstance(to_markdown(text), str)
