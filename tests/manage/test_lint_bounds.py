"""Tests the dependency bound checks against faked PyPI responses."""

from __future__ import annotations

import contextlib
import io
import json
from datetime import UTC, date, datetime, timedelta
from email.message import Message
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
    BoundIssue,
    BoundKind,
    Declared,
    PyPIReleases,
    ReleaseFile,
    Releases,
    fetch_declared_releases,
    fetch_releases,
    gen_caps,
    gen_declared,
    gen_floor_issues,
    get_bound_report,
    get_python_floor,
    lint_bounds,
    parse_exclude_newer,
    parse_releases,
)
from manage._project import CheckResult, Project, PyProject, parse_pyproject
from tests.strategies import FLAGS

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
_TEXTS = st.text()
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

PROJECT_HEAD = '[project]\nname = "my-pkg"\nversion = "1.0"\n'

MALFORMED: list[object] = [
    [],
    {"releases": {"1.0": {}}},
    {"releases": {"1.0": [1]}},
    {"releases": {"1.0": [{}]}},
    {"releases": {"1.0": [{"upload_time_iso_8601": "not a time"}]}},
    {"releases": []},
    {
        "releases": {
            "1.0": [{"upload_time_iso_8601": "2026-01-02", "requires_python": 3}]
        }
    },
]

WHEN = "uploaded by 2026-12-11 on Python 3.8"


def _make_config(text: str = PYPROJECT) -> PyProject:
    return parse_pyproject(text)


def _file(
    uploaded: datetime = OLD, *, yanked: bool = False, python: str | None = None
) -> ReleaseFile:
    return ReleaseFile(uploaded, yanked, python)


def _declared(requirement: str, python: str | None = None) -> Declared:
    python_floor = None if python is None else Version(python)
    return Declared(Requirement(requirement), "[project].dependencies", python_floor)


def test_gen_declared_reads_every_table() -> None:
    """Reads deps, extras, groups (with their Python), and build requires."""
    declared = [
        (str(d.requirement), d.where, d.python_floor)
        for d in gen_declared(_make_config())
    ]
    py38, py311 = Version("3.8"), Version("3.11")
    assert declared == [
        ("alpha>=1.0", "[project].dependencies", py38),
        ("beta", "[project].dependencies", py38),
        ("gamma<2,>=1.0", "[project.optional-dependencies].extra", py38),
        ("delta>=2.0", "[dependency-groups].lint", py311),
        ("alpha>=1.0", "[dependency-groups].dev", py38),
        ("uv_build<0.14,>=0.13", "[build-system].requires", None),
        ("other<1", "[build-system].requires", None),
    ]


def test_gen_declared_reads_a_bare_project() -> None:
    """Gives no Python floor when requires-python is absent."""
    project = _make_config(f'{PROJECT_HEAD}dependencies = ["alpha"]\n')
    assert [d.python_floor for d in gen_declared(project)] == [None]


def test_gen_declared_rejects_an_invalid_requirement() -> None:
    """Raises on a requirement that isn't PEP 508."""
    config = _make_config(f'{PROJECT_HEAD}dependencies = ["a b c"]\n')
    with pytest.raises(click.ClickException, match="invalid requirement 'a b c'"):
        _ = list(gen_declared(config))


def test_get_python_floor_takes_the_highest_lower_bound() -> None:
    """Uses the tightest floor among several specifiers."""
    assert get_python_floor(">=3.7,~=3.8,!=3.9.*") == Version("3.8")


def test_gen_caps_lists_every_upper_operator() -> None:
    """Flags <, <=, ==, ~=, and ===; but not != or >=."""
    declared = _declared("x<5,<=4,==3.*,~=2.0,!=1.5,>=1")
    assert list(gen_caps(declared)) == ["<5", "<=4", "==3.*", "~=2.0"]
    assert list(gen_caps(_declared("x===1.0"))) == ["===1.0"]


def test_gen_caps_exempts_only_the_build_backend() -> None:
    """Exempts uv_build only when the build system declares it."""
    build = Declared(Requirement("uv_build<0.14"), "[build-system].requires", None)
    assert list(gen_caps(build)) == []
    assert list(gen_caps(_declared("uv_build<0.14"))) == ["<0.14"]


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
        (datetime(2026, 1, 2, 3, tzinfo=UTC), datetime(2026, 1, 2, 3, tzinfo=UTC)),
        ("2026-01-02T03:00:00Z", datetime(2026, 1, 2, 3, tzinfo=UTC)),
        (date(2026, 1, 2), datetime(2026, 1, 2).astimezone()),
        ("2026-01-02", datetime(2026, 1, 2).astimezone()),
    ],
)
def test_parse_exclude_newer_reads_each_form(value: object, expected: datetime) -> None:
    """Reads durations, dates, and timestamps (dates as local midnight)."""
    assert parse_exclude_newer(value, NOW) == expected


@pytest.mark.parametrize("value", ["1 fortnight", 7, "105710 weeks"])
def test_parse_exclude_newer_rejects_other_values(value: object) -> None:
    """Raises on a value uv wouldn't read either."""
    with pytest.raises(click.ClickException, match="exclude-newer"):
        _ = parse_exclude_newer(value, NOW)


def test_parse_releases_reads_files() -> None:
    """Reads upload time, yanked flag, and Requires-Python per file."""
    file = {"upload_time_iso_8601": "2026-01-02T03:04:05Z", "requires_python": ">=3.8"}
    body = {"releases": {"1.0": [file], "2.0": []}}
    releases = parse_releases(json.dumps(body).encode())
    uploaded = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert releases == {"1.0": [_file(uploaded, python=">=3.8")], "2.0": []}


@pytest.mark.parametrize("payload", MALFORMED)
def test_parse_releases_rejects_malformed_responses(payload: object) -> None:
    """Raises on any response not shaped like a PyPI project."""
    with pytest.raises(click.ClickException, match="malformed"):
        _ = parse_releases(json.dumps(payload).encode())


def test_fetch_releases_reads_the_json_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requests the canonical name's JSON URL and parses the releases."""
    body = {"releases": {"1.0": [{"upload_time_iso_8601": "2026-01-02T00:00:00Z"}]}}
    urls: list[str] = []

    def fake_urlopen(url: str, timeout: int) -> io.BytesIO:
        urls.append(url)
        assert timeout == _lint_bounds.TIMEOUT
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(_lint_bounds, "urlopen", fake_urlopen)
    assert list(fetch_releases("My_Pkg")) == ["1.0"]
    assert urls == ["https://pypi.org/pypi/my-pkg/json"]


def test_gen_floor_issues_ignores_a_newer_ineligible_release() -> None:
    """Passes a floor an older eligible release meets, despite a too-new later one."""
    releases: Releases = {"1.0": [_file()], "2.0": [_file(NEW)]}
    cutoff = NOW - timedelta(days=7)
    assert not list(gen_floor_issues(_declared("x>=1.0,<3"), releases, cutoff))


@pytest.mark.parametrize(
    ("marker", "kinds"),
    [
        ("", ["unreachable-floor"]),
        ('; python_version >= "3.10"', []),
        ('; python_version > "3.9" and os_name == "nt"', []),
        ('; python_full_version >= "3.10.1"', []),
        ('; python_version == "3.10"', []),
        ('; python_version >= "3.10" or os_name == "nt"', ["unreachable-floor"]),
        ('; python_version >= "3.7"', ["unreachable-floor"]),
    ],
)
def test_gen_floor_issues_reads_the_marker_python_floor(
    marker: str, kinds: list[str]
) -> None:
    """Checks a floor on the newest Python both the table and the marker admit."""
    text = (
        f"{PROJECT_HEAD}requires-python = '>=3.8'\ndependencies = ['x>=2.0{marker}']\n"
    )
    [declared] = gen_declared(_make_config(text))
    releases: Releases = {"1.0": [_file()], "2.0": [_file(python=">=3.10")]}
    issues = gen_floor_issues(declared, releases, NOW)
    assert [issue.kind.value for issue in issues] == kinds


def test_gen_floor_issues_skips_ineligible_releases() -> None:
    """Ignores yanked, too new, wrong-Python, and non-PEP 440 releases."""
    releases: Releases = {
        "1.1": [_file(NEW)],
        "1.2": [_file(python=">=3.12")],
        "1.3": [_file(yanked=True)],
        "bogus release": [_file()],
    }
    cutoff = NOW - timedelta(days=7)
    issues = list(gen_floor_issues(_declared("x>=1.1", "3.8"), releases, cutoff))
    assert issues == [
        BoundIssue(
            BoundKind.UNREACHABLE_FLOOR,
            "x",
            f"[project].dependencies: no release {WHEN} satisfies >=1.1",
        )
    ]


def test_gen_floor_issues_reads_unreadable_requires_python_as_any() -> None:
    """Counts a release whose Requires-Python doesn't parse (as pip and uv do)."""
    releases: Releases = {"1.0": [_file(python=">=3.x")]}
    assert list(gen_floor_issues(_declared("x>=1.0", "3.8"), releases, NOW)) == []


def test_gen_floor_issues_reports_missing_and_yanked_floors() -> None:
    """Reports a floor PyPI lacks and a floor whose files are all yanked."""
    releases: Releases = {
        "1.0": [_file(yanked=True), _file(yanked=True)],
        "2.1": [_file()],
    }
    issues = list(gen_floor_issues(_declared("x>=1.0,!=2.5,~=2.0"), releases, NOW))
    assert issues == [
        BoundIssue(
            BoundKind.BROKEN_FLOOR,
            "x",
            "[project].dependencies: floor release 1.0 is yanked",
        ),
        BoundIssue(
            BoundKind.BROKEN_FLOOR,
            "x",
            "[project].dependencies: floor release 2.0 is not on PyPI",
        ),
    ]


def test_gen_floor_issues_prefers_the_exact_floor_release() -> None:
    """Reports a yanked floor even when a later patch release extends it."""
    releases: Releases = {"8.0.0": [_file(yanked=True)], "8.0.1": [_file()]}
    assert list(gen_floor_issues(_declared("x>=8.0"), releases, NOW)) == [
        BoundIssue(
            BoundKind.BROKEN_FLOOR,
            "x",
            "[project].dependencies: floor release 8.0 is yanked",
        )
    ]


def test_gen_floor_issues_matches_extended_releases() -> None:
    """Counts 8.0.0/dated stub as the floor and skips bad versions/wildcards."""
    releases: Releases = {
        "nightly": [_file()],
        "8.0.0": [_file()],
        "3.4.2.20241115": [_file()],
    }
    assert list(gen_floor_issues(_declared("x>=8.0"), releases, NOW)) == []
    assert list(gen_floor_issues(_declared("x>=3.4.2"), releases, NOW)) == []
    assert list(gen_floor_issues(_declared("x==8.*"), releases, NOW)) == []


class _FakePyPI:
    def __init__(
        self, releases: dict[str, Releases], errors: dict[str, OSError]
    ) -> None:
        self.releases: dict[str, Releases] = releases
        self.errors: dict[str, OSError] = errors
        self.fetched: list[str] = []

    def __call__(self, name: str) -> Releases:
        self.fetched.append(name)

        if name in self.errors:
            raise self.errors[name]

        return self.releases.get(name, {"9.0": [_file()]})


def _not_found(code: int) -> HTTPError:
    return HTTPError("https://pypi.org", code, "nope", Message(), io.BytesIO())


def test_get_bound_report_checks_every_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reports caps then floors, fetch each project once, and skip bare names."""
    found = {"alpha": {"1.0": [_file()]}, "uv-build": {"0.13": [_file()]}}
    fake = _FakePyPI(found, {"other": _not_found(404)})
    monkeypatch.setattr(_lint_bounds, "fetch_releases", fake)
    config = _make_config()
    issues, warning = get_bound_report(config, fetch_declared_releases(config), now=NOW)
    assert not warning
    assert [(issue.kind, issue.name) for issue in issues] == [
        ("cap", "gamma"),
        ("cap", "other"),
        ("unreachable-floor", "gamma"),
        ("broken-floor", "gamma"),
        ("broken-floor", "delta"),
        ("broken-floor", "other"),
    ]
    assert fake.fetched == ["alpha", "gamma", "delta", "uv-build", "other"]
    assert issues[-1] == BoundIssue(
        BoundKind.BROKEN_FLOOR, "other", "[build-system].requires: other is not on PyPI"
    )


@pytest.mark.parametrize(
    "make_error", [lambda: _not_found(503), lambda: URLError("offline")]
)
def test_fetch_declared_releases_warns_when_pypi_is_down(
    monkeypatch: pytest.MonkeyPatch, make_error: Callable[[], OSError]
) -> None:
    """Warns, stops fetching, and keeps the caps."""
    fake = _FakePyPI({}, {"alpha": make_error()})
    monkeypatch.setattr(_lint_bounds, "fetch_releases", fake)
    config = _make_config()
    issues, warning = get_bound_report(config, fetch_declared_releases(config), now=NOW)
    assert [issue.kind for issue in issues] == ["cap", "cap"]
    assert fake.fetched == ["alpha"]
    assert warning.startswith("Warning: PyPI is unreachable (")


def test_get_bound_report_stops_where_fetching_stopped() -> None:
    """Flags missing projects, and skips every floor after the first unfetched one."""
    releases = {"alpha": {"1.0": [_file()]}, "beta": {"1.0": [_file()]}}
    pypi = PyPIReleases(releases, frozenset({"gamma"}), "Warning: down.")
    deps = '["alpha>=1.0", "gamma>=1", "delta>=1", "beta>=2"]'
    config = _make_config(f"{PROJECT_HEAD}dependencies = {deps}\n")
    issues, warning = get_bound_report(config, pypi, now=NOW)
    assert warning == "Warning: down."
    assert [(issue.kind, issue.name) for issue in issues] == [("broken-floor", "gamma")]


def test_lint_bounds_counts_the_window_back_from_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts the ``exclude-newer`` window back from the current time."""
    fresh = datetime.now(UTC) - timedelta(days=1)
    fake = _FakePyPI({"alpha": {"1.0": [_file(fresh)]}}, {})
    monkeypatch.setattr(_lint_bounds, "fetch_releases", fake)
    pyproject = tmp_path / "pyproject.toml"
    project = Project(tmp_path, pyproject, "my-pkg", "my_pkg", "1.0")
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
    fake = _FakePyPI({"alpha": {"1.0": [_file()]}}, {})
    monkeypatch.setattr(_lint_bounds, "fetch_releases", fake)
    pyproject = tmp_path / "pyproject.toml"
    _ = pyproject.write_text(f'{PROJECT_HEAD}dependencies = ["alpha<2"]\n')
    project = Project(tmp_path, pyproject, "my-pkg", "my_pkg", "1.0")
    cap = "cap alpha: [project].dependencies caps it with <2. Use a floor."
    assert lint_bounds(project) == CheckResult((cap,), failed=True)


def test_lint_bounds_puts_the_warning_first_and_fails_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shows the PyPI warning before the issues, and fails even when it's alone."""
    fake = _FakePyPI({}, {"alpha": URLError("offline")})
    monkeypatch.setattr(_lint_bounds, "fetch_releases", fake)
    pyproject = tmp_path / "pyproject.toml"
    _ = pyproject.write_text(f'{PROJECT_HEAD}dependencies = ["alpha>=1,<2"]\n')
    project = Project(tmp_path, pyproject, "my-pkg", "my_pkg", "1.0")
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
    return st.one_of(_UNSET, FLAGS, _NUMBERS, _TEXTS, durations, dates, datetimes)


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
        assert isinstance(parse_exclude_newer(value, NOW), datetime)
