"""Tests the dependency bound checks against faked PyPI responses."""

from __future__ import annotations

import contextlib
import io
import json
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError

import click
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from packaging.requirements import Requirement
from packaging.version import Version

from manage import _lint_bounds
from manage._lint_bounds import (
    _BoundIssue,
    _BoundKind,
    _Declared,
    _fetch_declared_releases,
    _gen_caps,
    _gen_declared,
    _gen_floor_issues,
    _get_bound_report,
    _get_python_floor,
    _parse_exclude_newer,
    _parse_releases,
    _PyPIReleases,
    _ReleaseFile,
    _Releases,
    fetch_pypi_releases,
    lint_bounds,
)
from manage._project import CheckResult, Project, PyProject, _parse_pyproject
from tests import ALPHA, DIST_NAME, PACKAGE, PROJECT_HEAD, PYPROJECT_FILE, SHORT_VERSION
from tests.strategies import FLAGS, TEXTS

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_DURATION_FORMATS = st.sampled_from(
    ["{} hour", "{} days", "{} WEEK", "P{}W", "P{}D", "PT{}H"]
)

_NAIVE_ZONES = st.none()
_UTC_ZONES = st.just(UTC)
_TIMEZONES = _NAIVE_ZONES | _UTC_ZONES
_TIMES = st.times(timezones=_TIMEZONES)
_UNSET = st.none()
_NUMBERS = st.integers()
PY38_FLOOR = ">=3.8"
PY310_FLOOR = ">=3.10"
CUTOFF = datetime(2026, 1, 2, 3, tzinfo=UTC)
LOCAL_CUTOFF = datetime(2026, 1, 2).astimezone()
NOW = datetime(2026, 12, 18, tzinfo=UTC)
OLD = NOW - timedelta(days=30)
NEW = NOW - timedelta(days=1)

PYPROJECT = """\
[project]
name = "my-pkg"
version = "1.0"
requires-python = ">=3.8"
dependencies = ["alpha>=1.0", "beta"]

[project.optional-dependencies]
extra = ["gamma>=1.0,<2"]

[dependency-groups]
lint = ["delta>=2.0"]
dev = [{include-group = "lint"}, "alpha>=1.0"]

[tool.uv.dependency-groups]
lint = {requires-python = ">=3.11"}

[build-system]
requires = ["uv_build>=0.13,<0.14", "other<1"]
"""

MALFORMED: list[object] = [
    [],
    {"releases": {SHORT_VERSION: {}}},
    {"releases": {SHORT_VERSION: [1]}},
    {"releases": {SHORT_VERSION: [{}]}},
    {"releases": {SHORT_VERSION: [{"upload_time_iso_8601": "not a time"}]}},
    {"releases": []},
    {
        "releases": {
            SHORT_VERSION: [
                {"upload_time_iso_8601": "2026-01-02", "requires_python": 3}
            ]
        }
    },
]

WHEN = "uploaded by 2026-12-11 on Python 3.8"

FULL_VERSION_MARKER = '; python_full_version > "3.9"'
EITHER_MARKER = '; python_version >= "3.10" or os_name == "nt"'

EITHER_OS_MARKER = (
    '; python_version >= "3.10" and (os_name == "nt" or os_name == "posix")'
)

# markers no checked environment satisfies set no floor
PYPY_MARKER = '; python_version >= "3.10" and platform_python_implementation == "PyPy"'
ARM_MARKER = '; python_version >= "3.10" and platform_machine == "aarch64"'

PROJECT_DEPS = "[project].dependencies"
BUILD_REQUIRES = "[build-system].requires"
EVERY_OPERATOR = "x<5,<=4,==3.*,~=2.0,!=1.5,>=1"
EVERY_CAP = ["<5", "<=4", "==3.*", "~=2.0"]


def _file(
    uploaded: datetime = OLD, *, yanked: bool = False, python: str | None = None
) -> _ReleaseFile:
    return _ReleaseFile(uploaded, yanked, python)


YANKED_AND_MISSING: _Releases = {
    SHORT_VERSION: [_file(yanked=True), _file(yanked=True)],
    "2.1": [_file()],
}

YANKED_EXACT: _Releases = {"8.0.0": [_file(yanked=True)], "8.0.1": [_file()]}
YANKED_AND_MISSING_FLOORS = ["1.0 is yanked", "2.0 is not on PyPI"]


def _make_config(text: str = PYPROJECT) -> PyProject:
    return _parse_pyproject(text)


def _declared(requirement: str, python: str | None = None) -> _Declared:
    python_floor = None if python is None else Version(python)
    return _Declared(Requirement(requirement), "[project].dependencies", python_floor)


def test_gen_declared_reads_every_table() -> None:
    """Reads deps, extras, groups (with their Python), and build requires."""
    declared = [
        (str(d.requirement), d.field, d.python_floor, d.build)
        for d in _gen_declared(_make_config())
    ]
    py38, py311 = Version("3.8"), Version("3.11")
    assert declared == [
        ("alpha>=1.0", "[project].dependencies", py38, False),
        ("beta", "[project].dependencies", py38, False),
        ("gamma<2,>=1.0", "[project.optional-dependencies].extra", py38, False),
        ("delta>=2.0", "[dependency-groups].lint", py311, False),
        ("alpha>=1.0", "[dependency-groups].dev", py38, False),
        ("uv_build<0.14,>=0.13", "[build-system].requires", None, True),
        ("other<1", "[build-system].requires", None, True),
    ]


def test_gen_declared_reads_a_bare_project() -> None:
    """Gives no Python floor when requires-python is absent."""
    project = _make_config(f'{PROJECT_HEAD}dependencies = ["alpha"]\n')
    assert [d.python_floor for d in _gen_declared(project)] == [None]


def test_gen_declared_rejects_an_invalid_requirement() -> None:
    """Raises on a requirement that isn't PEP 508."""
    config = _make_config(f'{PROJECT_HEAD}dependencies = ["a b c"]\n')

    with pytest.raises(click.ClickException, match="invalid requirement 'a b c'"):
        _ = list(_gen_declared(config))


def test_get_python_floor_takes_the_highest_lower_bound() -> None:
    """Uses the tightest floor among several specifiers."""
    assert _get_python_floor(">=3.7,~=3.8,!=3.9.*") == Version("3.8")


@pytest.mark.parametrize(
    "case",
    [
        # flags <, <=, ==, ~=, and ===; but not != or >=
        (EVERY_OPERATOR, PROJECT_DEPS, False, EVERY_CAP),
        ("x===1.0", PROJECT_DEPS, False, ["===1.0"]),
        # exempts uv_build only when the build system declares it
        ("uv_build<0.14", BUILD_REQUIRES, True, []),
        ("uv_build<0.14", PROJECT_DEPS, False, ["<0.14"]),
    ],
)
def test_gen_caps(case: tuple[str, str, bool, list[str]]) -> None:
    """Flags every upper bound but the build backend's."""
    requirement, field, build, caps = case
    declared = _Declared(Requirement(requirement), field, None, build)
    assert list(_gen_caps(declared)) == caps


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, NOW),
        (False, NOW),
        ("false", NOW),
        ("7 days", NOW - timedelta(days=7)),
        ("24 Hours", NOW - timedelta(hours=24)),
        ("2 weeks", NOW - timedelta(weeks=2)),
        ("P1W", NOW - timedelta(weeks=1)),
        ("PT12H", NOW - timedelta(hours=12)),
        (CUTOFF, CUTOFF),
        ("2026-01-02T03:00:00Z", CUTOFF),
        (date(2026, 1, 2), LOCAL_CUTOFF),
        ("2026-01-02", LOCAL_CUTOFF),
    ],
)
def test_parse_exclude_newer_reads_each_form(value: object, expected: datetime) -> None:
    """Reads durations, dates, and timestamps (dates as local midnight)."""
    assert _parse_exclude_newer(value, NOW) == expected


@pytest.mark.parametrize("value", ["1 fortnight", 7, "105710 weeks"])
def test_parse_exclude_newer_rejects_other_values(value: object) -> None:
    """Raises on a value uv wouldn't read either."""
    with pytest.raises(click.ClickException, match="exclude-newer"):
        _ = _parse_exclude_newer(value, NOW)


def test_parse_releases_reads_files() -> None:
    """Reads upload time, yanked flag, and Requires-Python per file."""
    file = {
        "upload_time_iso_8601": "2026-01-02T03:04:05Z",
        "requires_python": PY38_FLOOR,
    }
    body = {"releases": {SHORT_VERSION: [file], "2.0": []}}
    releases = _parse_releases(json.dumps(body).encode())
    uploaded = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert releases == {SHORT_VERSION: [_file(uploaded, python=PY38_FLOOR)], "2.0": []}


@pytest.mark.parametrize("payload", MALFORMED)
def test_parse_releases_rejects_malformed_responses(payload: object) -> None:
    """Raises on any response not shaped like a PyPI project."""
    with pytest.raises(click.ClickException, match="malformed"):
        _ = _parse_releases(json.dumps(payload).encode())


def test_fetch_releases_reads_the_json_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requests the canonical name's JSON URL and parses the releases."""
    body = {
        "releases": {SHORT_VERSION: [{"upload_time_iso_8601": "2026-01-02T00:00:00Z"}]}
    }
    urls: list[str] = []

    def fake_urlopen(url: str, timeout: int) -> io.BytesIO:
        urls.append(url)
        assert timeout == _lint_bounds._TIMEOUT
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(_lint_bounds, "urlopen", fake_urlopen)
    assert list(fetch_pypi_releases("My_Pkg")) == [SHORT_VERSION]
    assert urls == ["https://pypi.org/pypi/my-pkg/json"]


def test_gen_floor_issues_ignores_a_newer_ineligible_release() -> None:
    """Passes a floor an older eligible release meets, despite a too-new later one."""
    releases: _Releases = {SHORT_VERSION: [_file()], "2.0": [_file(NEW)]}
    cutoff = NOW - timedelta(days=7)
    assert not list(_gen_floor_issues(_declared("x>=1.0,<3"), releases, cutoff))


@pytest.mark.parametrize(
    ("floor", "marker", "python", "kinds"),
    [
        (PY38_FLOOR, "", PY310_FLOOR, ["unreachable-floor"]),
        (PY38_FLOOR, '; python_version >= "3.10"', PY310_FLOOR, []),
        (PY38_FLOOR, '; python_version > "3.9" and os_name == "nt"', PY310_FLOOR, []),
        (PY38_FLOOR, '; python_full_version >= "3.10.1"', PY310_FLOOR, []),
        (PY38_FLOOR, '; python_version == "3.10"', PY310_FLOOR, []),
        (PY38_FLOOR, EITHER_MARKER, PY310_FLOOR, ["unreachable-floor"]),
        (PY38_FLOOR, '; python_version >= "3.7"', PY310_FLOOR, ["unreachable-floor"]),
        (PY38_FLOOR, '; "3.10" <= python_version', PY310_FLOOR, []),
        (PY38_FLOOR, '; python_version ~= "3.10"', PY310_FLOOR, []),
        (PY38_FLOOR, EITHER_OS_MARKER, PY310_FLOOR, []),
        (PY38_FLOOR, PYPY_MARKER, PY310_FLOOR, []),
        (PY38_FLOOR, ARM_MARKER, PY310_FLOOR, []),
        # a python_full_version marker starts at the project's patch floor
        (">=3.9.1", FULL_VERSION_MARKER, ">=3.9.1,<3.10", []),
        (">=3.9.1", FULL_VERSION_MARKER, PY310_FLOOR, ["unreachable-floor"]),
    ],
)
def test_gen_floor_issues_reads_the_marker_python_floor(
    floor: str, marker: str, python: str, kinds: list[str]
) -> None:
    """Checks a floor on the newest Python both the table and the marker admit."""
    deps = f"dependencies = ['x>=2.0{marker}']\n"
    text = f"{PROJECT_HEAD}requires-python = '{floor}'\n{deps}"
    [declared] = _gen_declared(_make_config(text))
    releases: _Releases = {SHORT_VERSION: [_file()], "2.0": [_file(python=python)]}
    issues = _gen_floor_issues(declared, releases, NOW)
    assert [issue.kind.value for issue in issues] == kinds


def test_gen_floor_issues_skips_ineligible_releases() -> None:
    """Ignores yanked, too new, wrong-Python, and non-PEP 440 releases."""
    releases: _Releases = {
        "1.1": [_file(NEW)],
        "1.2": [_file(python=">=3.12")],
        "1.3": [_file(yanked=True)],
        "bogus release": [_file()],
    }
    cutoff = NOW - timedelta(days=7)
    issues = list(_gen_floor_issues(_declared("x>=1.1", "3.8"), releases, cutoff))
    assert issues == [
        _BoundIssue(
            _BoundKind.UNREACHABLE_FLOOR,
            "x",
            f"[project].dependencies: no release {WHEN} satisfies >=1.1",
        )
    ]


def test_gen_floor_issues_reads_unreadable_requires_python_as_any() -> None:
    """Counts a release whose Requires-Python doesn't parse (as pip and uv do)."""
    releases: _Releases = {SHORT_VERSION: [_file(python=">=3.x")]}
    assert list(_gen_floor_issues(_declared("x>=1.0", "3.8"), releases, NOW)) == []


@pytest.mark.parametrize(
    ("requirement", "releases", "messages"),
    [
        # a floor whose files are all yanked, and a floor PyPI lacks
        ("x>=1.0,!=2.5,~=2.0", YANKED_AND_MISSING, YANKED_AND_MISSING_FLOORS),
        # the exact floor release wins over a later patch release that extends it
        ("x>=8.0", YANKED_EXACT, ["8.0 is yanked"]),
    ],
)
def test_gen_floor_issues_reports_broken_floors(
    requirement: str, releases: _Releases, messages: list[str]
) -> None:
    """Reports a floor PyPI lacks and a floor whose files are all yanked."""
    issues = list(_gen_floor_issues(_declared(requirement), releases, NOW))
    assert issues == [
        _BoundIssue(
            _BoundKind.BROKEN_FLOOR, "x", f"[project].dependencies: floor release {m}"
        )
        for m in messages
    ]


def test_gen_floor_issues_matches_extended_releases() -> None:
    """Counts 8.0.0/dated stub as the floor and skips bad versions/wildcards."""
    releases: _Releases = {
        "nightly": [_file()],
        "8.0.0": [_file()],
        "3.4.2.20241115": [_file()],
    }
    assert list(_gen_floor_issues(_declared("x>=8.0"), releases, NOW)) == []
    assert list(_gen_floor_issues(_declared("x>=3.4.2"), releases, NOW)) == []
    assert list(_gen_floor_issues(_declared("x==8.*"), releases, NOW)) == []


class _FakePyPI:
    def __init__(
        self, releases: dict[str, _Releases], errors: dict[str, OSError]
    ) -> None:
        self.releases: dict[str, _Releases] = releases
        self.errors: dict[str, OSError] = errors
        self.fetched: list[str] = []

    def __call__(self, name: str) -> _Releases:
        self.fetched.append(name)

        if name in self.errors:
            raise self.errors[name]

        return self.releases.get(name, {"9.0": [_file()]})


def _not_found(code: int) -> HTTPError:
    return HTTPError("https://pypi.org", code, "nope", Message(), io.BytesIO())


def test_get_bound_report_checks_every_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reports caps then floors, fetch each project once, and skip bare names."""
    found = {ALPHA: {SHORT_VERSION: [_file()]}, "uv-build": {"0.13": [_file()]}}
    fake = _FakePyPI(found, {"other": _not_found(HTTPStatus.NOT_FOUND)})
    monkeypatch.setattr(_lint_bounds, "fetch_pypi_releases", fake)
    config = _make_config()
    issues, warning = _get_bound_report(
        config, _fetch_declared_releases(config), now=NOW
    )
    assert not warning
    assert [(issue.kind, issue.name) for issue in issues] == [
        ("cap", "gamma"),
        ("cap", "other"),
        ("unreachable-floor", "gamma"),
        ("broken-floor", "gamma"),
        ("broken-floor", "delta"),
        ("broken-floor", "other"),
    ]
    assert fake.fetched == [ALPHA, "gamma", "delta", "uv-build", "other"]
    assert issues[-1] == _BoundIssue(
        _BoundKind.BROKEN_FLOOR,
        "other",
        "[build-system].requires: other is not on PyPI",
    )


@pytest.mark.parametrize(
    "make_error",
    [lambda: _not_found(HTTPStatus.SERVICE_UNAVAILABLE), lambda: URLError("offline")],
)
def test_fetch_declared_releases_warns_when_pypi_is_down(
    monkeypatch: pytest.MonkeyPatch, make_error: Callable[[], OSError]
) -> None:
    """Warns, stops fetching, and keeps the caps."""
    fake = _FakePyPI({}, {ALPHA: make_error()})
    monkeypatch.setattr(_lint_bounds, "fetch_pypi_releases", fake)
    config = _make_config()
    issues, warning = _get_bound_report(
        config, _fetch_declared_releases(config), now=NOW
    )
    assert [issue.kind for issue in issues] == ["cap", "cap"]
    assert fake.fetched == [ALPHA]
    assert warning.startswith("Warning: PyPI is unreachable (")


def test_get_bound_report_stops_where_fetching_stopped() -> None:
    """Flags missing projects, and skips every floor after the first unfetched one."""
    releases = {ALPHA: {SHORT_VERSION: [_file()]}, "beta": {SHORT_VERSION: [_file()]}}
    pypi = _PyPIReleases(releases, frozenset({"gamma"}), "Warning: down.")
    deps = '["alpha>=1.0", "gamma>=1", "delta>=1", "beta>=2"]'
    config = _make_config(f"{PROJECT_HEAD}dependencies = {deps}\n")
    issues, warning = _get_bound_report(config, pypi, now=NOW)
    assert warning == "Warning: down."
    assert [(issue.kind, issue.name) for issue in issues] == [("broken-floor", "gamma")]


def test_lint_bounds_counts_the_window_back_from_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts the ``exclude-newer`` window back from the current time."""
    fresh = datetime.now(UTC) - timedelta(days=1)
    fake = _FakePyPI({ALPHA: {SHORT_VERSION: [_file(fresh)]}}, {})
    monkeypatch.setattr(_lint_bounds, "fetch_pypi_releases", fake)
    pyproject = tmp_path / PYPROJECT_FILE
    project = Project(tmp_path, pyproject, DIST_NAME, PACKAGE, SHORT_VERSION)
    _ = pyproject.write_text(f'{PROJECT_HEAD}dependencies = ["alpha>=1.0"]\n')
    assert lint_bounds(project) == CheckResult(())
    window = '[tool.uv]\nexclude-newer = "P7D"\n'
    _ = pyproject.write_text(f'{PROJECT_HEAD}dependencies = ["alpha>=1.0"]\n{window}')
    assert [line.split(" ")[0] for line in lint_bounds(project).lines] == [
        "unreachable-floor"
    ]


def test_lint_bounds_gets_each_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads the project's pyproject.toml and fails with each issue."""
    fake = _FakePyPI({ALPHA: {SHORT_VERSION: [_file()]}}, {})
    monkeypatch.setattr(_lint_bounds, "fetch_pypi_releases", fake)
    pyproject = tmp_path / PYPROJECT_FILE
    _ = pyproject.write_text(f'{PROJECT_HEAD}dependencies = ["alpha<2"]\n')
    project = Project(tmp_path, pyproject, DIST_NAME, PACKAGE, SHORT_VERSION)
    cap = "cap alpha: [project].dependencies caps it with <2. Use a floor."
    assert lint_bounds(project) == CheckResult((cap,), failed=True)


def test_lint_bounds_puts_the_warning_first_and_fails_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shows the PyPI warning before the issues, and fails even when it's alone."""
    fake = _FakePyPI({}, {ALPHA: URLError("offline")})
    monkeypatch.setattr(_lint_bounds, "fetch_pypi_releases", fake)
    pyproject = tmp_path / PYPROJECT_FILE
    _ = pyproject.write_text(f'{PROJECT_HEAD}dependencies = ["alpha>=1,<2"]\n')
    project = Project(tmp_path, pyproject, DIST_NAME, PACKAGE, SHORT_VERSION)
    result = lint_bounds(project)
    assert result.failed
    warning, cap = result.lines
    assert warning.startswith("Warning")
    assert cap.startswith("cap alpha")


def _build_exclude_newer(top: int, first: int, last: int) -> st.SearchStrategy[object]:
    """Builds settings with counts up to ``top`` and years ``first`` to ``last``."""
    counts = st.integers(0, top)
    durations = st.builds(str.format, _DURATION_FORMATS, counts)
    dates = st.dates(date(first, 1, 1), date(last, 12, 31))
    datetimes = st.builds(datetime.combine, dates, _TIMES)
    return st.one_of(_UNSET, FLAGS, _NUMBERS, TEXTS, durations, dates, datetimes)


@given(_build_exclude_newer(10**12, 1, 9999))
@example("1 week")
@example("P2D")
@example(date(2026, 1, 1))
@example("2026-01-01T00:00:00")
@example("105710 weeks")
@example(f"{10**8} hours")
@example("P99999999W")
@example(date(1, 1, 1))
@example(datetime(1, 1, 1))  # noqa: DTZ001
@example(datetime.max)  # noqa: DTZ901
def test_parse_exclude_newer_raises_only_click_errors(value: object) -> None:
    """Gets a cutoff, or raises ``ClickException``, for any setting."""
    with contextlib.suppress(click.ClickException):
        assert isinstance(_parse_exclude_newer(value, NOW), datetime)


def test_exclude_newer_reports_local_time_errors() -> None:
    """Windows can reject dates outside the local clock's range."""

    class OutOfRange(datetime):
        def astimezone(self, tz: object = None) -> datetime:
            _ = tz
            raise OSError(22, "Invalid argument")

    with pytest.raises(click.ClickException, match="exclude-newer"):
        _ = _parse_exclude_newer(OutOfRange(1, 1, 1), NOW)
