"""
Checks the declared dependency bounds against the releases on PyPI.

Dependencies take floors only. This module reports three kinds of bound:

- ``cap``: an upper bound (``<``, ``<=``, ``==``, ``~=``, ``===``), except the
  ``uv_build`` cap in ``[build-system]`` (which uv's own docs recommend)
- ``unreachable-floor``: no release satisfies the requirement among the releases
  older than the ``[tool.uv] exclude-newer`` window that support the oldest Python
  the requirement's table declares
- ``broken-floor``: the floor release is missing from PyPI or yanked.

The caps need no network and the floors read the PyPI JSON API. When PyPI is unreachable
the check warns and reports only the caps.
"""

import re
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, NamedTuple, TypeAlias, cast
from urllib.error import HTTPError
from urllib.request import urlopen

import click
import msgspec
from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from ._project import CheckResult, Project, PyProject, load_config

if TYPE_CHECKING:
    from http.client import HTTPResponse

_FRIENDLY = re.compile(r"^\s*(\d+)\s*(hour|day|week)s?\s*$", re.IGNORECASE)
_ISO_DURATION = re.compile(r"^P(?:(\d+)W|(\d+)D|T(\d+)H)$", re.IGNORECASE)
_HOURS = {"hour": 1, "day": 24, "week": 24 * 7}
CAP_OPERATORS = frozenset({"<", "<=", "==", "~=", "==="})
FLOOR_OPERATORS = frozenset({">=", "==", "~=", "==="})

# a marker's lower bound on Python, e.g. python_version >= "3.10"
MARKER_PYTHON_CLAUSE = re.compile(
    r'python(?:_full)?_version\s*(>=|>|==)\s*"(\d+(?:\.\d+)*)"'
)

# uv recommends capping its build backend below the next minor release
CAP_EXEMPT = "uv-build"
PYPI_URL = "https://pypi.org/pypi/{name}/json"
TIMEOUT = 30
NOT_FOUND = 404


class BoundKind(StrEnum):
    """The kinds of bound :class:`BoundIssue` reports."""

    CAP = "cap"
    UNREACHABLE_FLOOR = "unreachable-floor"
    BROKEN_FLOOR = "broken-floor"


class BoundIssue(NamedTuple):
    """
    A declared dependency bound that PyPI contradicts or the floors-only rule forbids.

    Attributes:
        kind: The kind of bound.
        name: The canonical distribution name.
        message: Where the bound is declared and what is wrong with it.
    """

    kind: BoundKind
    name: str
    message: str

    def __str__(self) -> str:
        """Renders the issue as one ``kind name: message`` line."""
        return f"{self.kind} {self.name}: {self.message}"


class Declared(NamedTuple):
    """
    A pyproject.toml requirement string and the table that declares it.

    Attributes:
        requirement: The parsed requirement.
        where: The declaring table, e.g. ``[dependency-groups].lint``.
        python_floor: The oldest Python the table supports (``None`` when undeclared).
    """

    requirement: Requirement
    where: str
    python_floor: Version | None


class ReleaseFile(
    msgspec.Struct, frozen=True, rename={"uploaded": "upload_time_iso_8601"}
):
    """
    PyPI release file fields that decide whether its release counts.

    Attributes:
        uploaded: The upload time (PyPI's ``upload_time_iso_8601``).
        yanked: Whether the file is yanked.
        requires_python: The file's ``Requires-Python`` (``None`` when absent).
    """

    uploaded: datetime
    yanked: bool = False
    requires_python: str | None = None


Releases: TypeAlias = dict[str, list[ReleaseFile]]


class PyPIProject(msgspec.Struct, frozen=True):
    """
    The part of a PyPI JSON API project response the bounds check reads.

    Attributes:
        releases: Each release version string mapped to its files.
    """

    releases: Releases


def get_python_floor(requires_python: str) -> Version | None:
    """
    Gets the oldest Python a ``requires-python`` specifier admits.

    Args:
        requires_python: The specifier, e.g. ``>=3.8``.

    Returns:
        The oldest admitted version, or ``None`` when the specifier sets no floor.

    Examples:
        >>> get_python_floor(">=3.8")
        <Version('3.8')>
        >>> get_python_floor("!=3.0.*")
    """
    specs = SpecifierSet(requires_python)
    floors = (
        Version(spec.version)
        for spec in specs
        if spec.operator in FLOOR_OPERATORS and not spec.version.endswith("*")
    )
    return max(floors, default=None)


def _bump_last(version: Version) -> Version:
    """Gets the release after ``version`` in its last release component."""
    *head, last = version.release
    return Version(".".join(map(str, (*head, last + 1))))


def get_marker_python_floor(marker: Marker | None) -> Version | None:
    """
    Gets the lowest Python a requirement's environment marker admits.

    Reads the marker's ``python_version`` and ``python_full_version`` clauses with
    ``>=``, ``>``, or ``==``. Every ``and``-only marker clause must hold, so its
    floor is the highest bound. An ``or`` marker can admit a lower Python through
    another branch, so it gives no floor.

    Args:
        marker: The requirement's marker.

    Returns:
        The marker's Python floor, or ``None`` when it can't be reduced to one.

    Examples:
        >>> get_marker_python_floor(Marker('python_version >= "3.10"'))
        <Version('3.10')>
        >>> get_marker_python_floor(Marker('python_version > "3.9"'))
        <Version('3.10')>
        >>> either = Marker('python_version >= "3.10" or os_name == "nt"')
        >>> print(get_marker_python_floor(either))
        None
    """

    def gen_bounds() -> Iterator[Version]:
        if marker is not None and " or " not in (text := str(marker)):
            for clause in MARKER_PYTHON_CLAUSE.finditer(text):
                version = Version(clause.group(2))
                yield _bump_last(version) if clause.group(1) == ">" else version

    return max(gen_bounds(), default=None)


def _parse(entry: str, where: str, python: str | None) -> Declared:
    """Parses one requirement string declared in ``where``."""
    try:
        requirement = Requirement(entry)
    except InvalidRequirement as error:
        msg = f"{where} has an invalid requirement {entry!r}: {error}"
        raise click.ClickException(msg) from error

    if python is None:
        floor = None
    else:
        # a marker that admits only newer Pythons raises the table's floor
        marker_floor = get_marker_python_floor(requirement.marker)
        py_floor = get_python_floor(python)
        floors = (f for f in (py_floor, marker_floor) if f is not None)
        floor = max(floors, default=None)

    return Declared(requirement, where, floor)


def gen_declared(config: PyProject) -> Iterator[Declared]:
    r"""
    Reads pyproject.toml's requirements.

    Covers ``[project].dependencies``, the optional extras, the dependency groups, and
    ``[build-system].requires``. Obtains each requirement's Python floor from the
    project's ``requires-python``. For a group and when ``[tool.uv.dependency-groups]``
    is set, uses its ``requires-python``. A requirement whose marker admits only a
    newer Python (see ``get_marker_python_floor``) gets that floor instead.

    Build requirements get no floor.

    Args:
        config: The pyproject.toml tables.

    Yields:
        Declared requirements, in table then list order.

    Raises:
        ClickException: When a requirement is malformed.

    Examples:
        >>> from manage._project import parse_pyproject
        >>>
        >>> head = '[project]\nname = "x"\nversion = "1.0"\nrequires-python = ">=3.8"\n'
        >>> config = parse_pyproject(f'{head}dependencies = ["click>=8"]\n')
        >>>
        >>> for declared in gen_declared(config):
        ...     print(declared.where, declared.requirement, declared.python_floor)
        [project].dependencies click>=8 3.8
    """
    python = config.project.requires_python
    where = "[project].dependencies"

    for entry in config.project.dependencies:
        yield _parse(entry, where, python)

    for extra, entries in config.project.optional_dependencies.items():
        where = f"[project.optional-dependencies].{extra}"

        for entry in entries:
            yield _parse(entry, where, python)

    uv_groups = config.tool.uv.dependency_groups

    for group, entries in config.dependency_groups.items():
        where = f"[dependency-groups].{group}"
        settings = uv_groups.get(group)
        group_python = (settings and settings.requires_python) or python

        # an {include-group = ...} table declares no requirement of its own
        for entry in entries:
            if isinstance(entry, str):
                yield _parse(entry, where, group_python)

    where = "[build-system].requires"

    # the build backend runs on the building Python, not the supported ones
    for entry in config.build_system.requires:
        yield _parse(entry, where, None)


def gen_caps(declared: Declared) -> Iterator[str]:
    """
    Generates a declared requirement's upper bounds.

    Args:
        declared: The declared requirement.

    Yields:
        Capping specifiers (excluding the build backend).

    Examples:
        >>> next(gen_caps(Declared(Requirement("ruff>=0.17,<0.18"), "[project]", None)))
        '<0.18'
        >>> list(gen_caps(Declared(Requirement("ruff>=0.17"), "[project]", None)))
        []
    """
    requirement = declared.requirement
    build_system = declared.where.startswith("[build-system]")

    if not (build_system and (canonicalize_name(requirement.name) == CAP_EXEMPT)):
        for s in sorted(requirement.specifier, key=str):
            if s.operator in CAP_OPERATORS:
                yield str(s)


def gen_cap_issues(config: PyProject) -> Iterator[BoundIssue]:
    r"""
    Flags declared upper bounds as ``cap`` issues.

    Args:
        config: The pyproject.toml tables.

    Yields:
        Cap issues.

    Examples:
        >>> from manage._project import parse_pyproject
        >>>
        >>> head = '[project]\nname = "x"\nversion = "1.0"\nrequires-python = ">=3.8"\n'
        >>> config = parse_pyproject(f'{head}dependencies = ["click>=8,<9", "attrs"]\n')
        >>>
        >>> for issue in gen_cap_issues(config):
        ...     print(issue)
        cap click: [project].dependencies caps it with <9. Use a floor.
    """
    for declared in gen_declared(config):
        if caps := ", ".join(gen_caps(declared)):
            name = canonicalize_name(declared.requirement.name)
            message = f"{declared.where} caps it with {caps}. Use a floor."
            yield BoundIssue(BoundKind.CAP, name, message)


def parse_exclude_newer(value: object, now: datetime) -> datetime:
    """
    Gets the newest upload time ``[tool.uv] exclude-newer`` allows.

    Treats naive timestamps as local time, and dates as the start of that day in local
    time.

    Args:
        value: The ``exclude-newer`` setting. Can be a friendly duration (e.g,
            ``1 week``, ``7 days``), an ISO 8601 duration (e.g.,``P1W``, ``P7D``), a
            date, or a timestamp (TOML date or datetime, or an ISO 8601 string). Treats
            falsy values or ``false`` as ``now``.
        now: The current time to count back from.

    Returns:
        The cutoff time (``now`` when the setting is absent or ``false``).

    Raises:
        ClickException: When the setting can't be read or is beyond the datetime range.

    Examples:
        >>> now = datetime(2026, 12, 18, tzinfo=UTC)
        >>> parse_exclude_newer("1 week", now).isoformat()
        '2026-12-11T00:00:00+00:00'
        >>> parse_exclude_newer("P2D", now).isoformat()
        '2026-12-16T00:00:00+00:00'
    """
    text = value if isinstance(value, str) else ""

    # a malformed setting raises ValueError, and one beyond the datetime range either
    try:
        if not value or value == "false":
            cutoff = now
        elif friendly := _FRIENDLY.match(text):
            hours = int(friendly.group(1)) * _HOURS[friendly.group(2).lower()]
            cutoff = now - timedelta(hours=hours)
        elif iso := _ISO_DURATION.match(text.strip()):
            weeks, days, hours = (int(group or 0) for group in iso.groups())
            cutoff = now - timedelta(weeks=weeks, days=days, hours=hours)
        elif isinstance(value, datetime):
            cutoff = value.astimezone()
        elif isinstance(value, date):
            cutoff = datetime(value.year, value.month, value.day).astimezone()
        else:
            cutoff = datetime.fromisoformat(text).astimezone()
    except (OverflowError, ValueError) as error:
        msg = f"Can't read [tool.uv] exclude-newer {value!r}"
        raise click.ClickException(msg) from error

    return cutoff


def parse_releases(data: bytes) -> Releases:
    """
    Gets each release's files from a PyPI JSON API response.

    Args:
        data: The JSON API response body.

    Returns:
        Each release version string mapped to its files.

    Raises:
        ClickException: When the response isn't shaped like a PyPI project.

    Examples:
        >>> file = b'{"upload_time_iso_8601": "2026-01-02T03:04:05Z", "yanked": true}'
        >>> parse_releases(b'{"releases": {"1.0": [' + file + b"]}}")["1.0"][0].yanked
        True
    """
    try:
        return msgspec.json.decode(data, type=PyPIProject).releases
    except msgspec.DecodeError as error:
        msg = f"PyPI sent a malformed project response: {error}"
        raise click.ClickException(msg) from error


def fetch_releases(name: str) -> Releases:
    """
    Fetches a distribution's releases from the PyPI JSON API.

    Args:
        name: The distribution name.

    Returns:
        Each release version string mapped to its files.

    Raises:
        OSError: When PyPI doesn't answer (``HTTPError`` for an unknown project).
    """
    # canonicalize_name prevents ``file:`` or custom schemes
    url = PYPI_URL.format(name=canonicalize_name(name))
    opened = cast("HTTPResponse", urlopen(url, timeout=TIMEOUT))  # noqa: S310

    with opened as response:
        return parse_releases(response.read())


def _parse_version(text: str) -> Version | None:
    """Parses a PEP 440 release version."""
    try:
        version = Version(text)
    except InvalidVersion:
        version = None

    return version


def _admits(python_floor: Version | None, file: ReleaseFile) -> bool:
    """Checks whether a release file installs on the oldest supported Python."""
    try:
        specifier = SpecifierSet(file.requires_python or "")
    except InvalidSpecifier:
        # pip and uv ignore an unreadable Requires-Python, so the file counts
        specifier = SpecifierSet()

    return python_floor is None or specifier.contains(python_floor, prereleases=True)


def _gen_floor_files(
    floor: Version, releases: Releases, versions: Mapping[str, Version | None]
) -> Iterator[ReleaseFile]:
    """
    Generates a floor's release files.

    Uses the final releases extending a release segment when it can't find an exact
    ``floor`` match. E.g., stub package's date-suffixed ``3.4.2.20241115`` counts as a
    ``3.4.2`` floor.
    """
    found_exact = False

    for text, version in versions.items():
        if version == floor:
            found_exact = True
            yield from releases[text]

    if not found_exact:
        rfloor, floor_cnt = floor.release, len(floor.release)

        for text, version in versions.items():
            if version is None:
                continue
            elif not version.is_prerelease and version.release[:floor_cnt] == rfloor:
                yield from releases[text]


def _gen_eligible(
    releases: Releases,
    cutoff: datetime,
    python_floor: Version | None,
    versions: Mapping[str, Version | None],
) -> Iterator[Version]:
    py_admits = partial(_admits, python_floor)

    for text, version in versions.items():
        files = releases[text]

        if version is not None and any(
            not file.yanked and file.uploaded <= cutoff and py_admits(file)
            for file in files
        ):
            yield version


def gen_floor_issues(
    declared: Declared, releases: Releases, cutoff: datetime
) -> Iterator[BoundIssue]:
    """
    Checks a declared requirement's floor against its PyPI releases.

    Args:
        declared: The declared requirement.
        releases: The PyPI release metadata.
        cutoff: The newest upload time to consider.

    Yields:
        An ``unreachable-floor`` issue when no eligible release satisfies the
        requirement, then a ``broken-floor`` issue per missing or yanked floor.

    Examples:
        >>> uploaded = datetime(2026, 1, 1, tzinfo=UTC)
        >>> releases = {"1.0": [ReleaseFile(uploaded, False, None)]}
        >>> declared = Declared(Requirement("x>=1.0"), "[project]", None)
        >>> list(gen_floor_issues(declared, releases, uploaded))
        []
        >>> declared = Declared(Requirement("x>=2.0"), "[project]", None)
        >>> issues = gen_floor_issues(declared, releases, uploaded)
        >>> [issue.kind.value for issue in issues]
        ['unreachable-floor', 'broken-floor']
    """
    requirement = declared.requirement
    name = canonicalize_name(requirement.name)
    specifier = requirement.specifier
    python_floor = declared.python_floor
    versions = {text: _parse_version(text) for text in releases}
    eligible = _gen_eligible(releases, cutoff, python_floor, versions)

    if not any(map(specifier.contains, eligible)):
        on_python = "" if python_floor is None else f" on Python {python_floor}"
        when = f"uploaded by {cutoff:%Y-%m-%d}{on_python}"
        message = f"{declared.where}: no release {when} satisfies {specifier}"
        yield BoundIssue(BoundKind.UNREACHABLE_FLOOR, name, message)

    for spec in sorted(specifier, key=str):
        floor = _parse_version(spec.version)

        if spec.operator not in FLOOR_OPERATORS or floor is None:
            continue
        elif not (files := list(_gen_floor_files(floor, releases, versions))):
            message = f"{declared.where}: floor release {floor} is not on PyPI"
            yield BoundIssue(BoundKind.BROKEN_FLOOR, name, message)
        elif all(file.yanked for file in files):
            message = f"{declared.where}: floor release {floor} is yanked"
            yield BoundIssue(BoundKind.BROKEN_FLOOR, name, message)


def _get_unreachable_warning(error: OSError) -> str:
    """Gets the warning that PyPI is unreachable."""
    return f"Warning: PyPI is unreachable ({error}). Skipping the floor checks."


class BoundReport(NamedTuple):
    """
    The bound issues, and the warning when PyPI didn't answer.

    Attributes:
        issues: The ``cap`` issues, then the floor issues in declaration order.
        warning: Why the floor checks stopped early.
    """

    issues: tuple[BoundIssue, ...]
    warning: str = ""


class PyPIReleases(NamedTuple):
    """
    The part of PyPI the floor checks read.

    Attributes:
        releases: Each fetched project's canonical name mapped to its releases.
        missing: The canonical names PyPI has no project for.
        warning: Why fetching stopped early.
    """

    releases: dict[str, Releases]
    missing: frozenset[str] = frozenset()
    warning: str = ""


def fetch_declared_releases(config: PyProject) -> PyPIReleases:
    """
    Fetches the releases of every project ``config`` declares a bound on.

    Fetches each project once, skips bare names, and stops at the first response that
    isn't a project or 404 (PyPI is down).

    Args:
        config: The pyproject.toml tables.

    Returns:
        The fetched releases, the projects PyPI doesn't have, and any warning.

    Raises:
        ClickException: When a requirement or a PyPI response is malformed.
    """
    releases: dict[str, Releases] = {}
    missing: set[str] = set()
    warning = ""

    for declared in gen_declared(config):
        name = canonicalize_name(declared.requirement.name)

        if not declared.requirement.specifier or name in releases or name in missing:
            continue

        try:
            releases[name] = fetch_releases(name)
        except HTTPError as error:
            error.close()

            if error.code != NOT_FOUND:
                warning = _get_unreachable_warning(error)
                break

            missing.add(name)
        except OSError as error:
            warning = _get_unreachable_warning(error)
            break

    return PyPIReleases(releases, frozenset(missing), warning)


def get_bound_report(
    config: PyProject, pypi: PyPIReleases, *, now: datetime
) -> BoundReport:
    """
    Gets every bound issue.

    Stops the floor checks where fetching stopped.

    Args:
        config: The pyproject.toml tables.
        pypi: The declared projects' releases (see ``fetch_declared_releases``).

    Keyword Args:
        now: Time the ``exclude-newer`` window counts back from.

    Returns:
        The issues, plus a warning when PyPI is down (the floor checks then stop).

    Raises:
        ClickException: When a requirement or ``exclude-newer`` is malformed.
    """
    cutoff = parse_exclude_newer(config.tool.uv.exclude_newer, now)
    issues = list(gen_cap_issues(config))

    for declared in gen_declared(config):
        name = canonicalize_name(declared.requirement.name)

        if not declared.requirement.specifier:
            continue

        if name in pypi.missing:
            message = f"{declared.where}: {name} is not on PyPI"
            issues.append(BoundIssue(BoundKind.BROKEN_FLOOR, name, message))
        elif (releases := pypi.releases.get(name)) is not None:
            issues.extend(gen_floor_issues(declared, releases, cutoff))
        else:
            break  # PyPI was down

    return BoundReport(tuple(issues), pypi.warning)


def lint_bounds(project: Project) -> CheckResult:
    """
    Checks the dependency bounds (reads PyPI).

    Args:
        project: The project to check.

    Returns:
        Any warning, then the issues, and a failed flag.

    Raises:
        ClickException: When pyproject.toml or a PyPI response is malformed.
    """
    config = load_config(project)
    pypi = fetch_declared_releases(config)
    report = get_bound_report(config, pypi, now=datetime.now(UTC))
    _lines = tuple(map(str, report.issues))
    lines = (report.warning, *_lines) if report.warning else _lines
    return CheckResult(lines, bool(lines))
