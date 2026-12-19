"""Bumps the version, tags and signs releases, and lists unpublished releases."""

import hashlib
import os
import re
import shlex
import tempfile
import tomllib
import typing
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import date
from enum import Enum, StrEnum
from functools import partial
from itertools import chain, pairwise, repeat
from pathlib import Path
from subprocess import CalledProcessError
from time import monotonic, sleep
from typing import NamedTuple, TypeAlias

import click
import msgspec
from packaging.version import InvalidVersion, Version

from ._build import DIST_FOLDER, build_checked_dists
from ._files import FileContents, copy_path, read_bytes, read_path, write_files
from ._lint_bounds import fetch_pypi_releases
from ._project import (
    COMMENT,
    LINE_CHAR,
    Project,
    decode,
    get_today,
    load_project,
    map_to,
)
from ._run import StrPath, capture, get_output, run, strip_venv

_RealPaths: TypeAlias = Mapping[Path, Path]  # each configured path's real path

# Only accept vX.Y.Z tags of ASCII digits without a leading zero
_PART = "(?:0|[1-9][0-9]*)"
_RELEASE = rf"{_PART}\.{_PART}\.{_PART}"

_MAIN_BRANCH = "master"
_REMOTE = "origin"
_UNRELEASED = "Unreleased"
_UNRELEASED_KEY = _UNRELEASED.casefold()

# how often, and how long, to wait for CI to create the GitHub release
_POLL_SECONDS = 15
_SECONDS_PER_MINUTE = 60
_WAIT_SECONDS = 15 * _SECONDS_PER_MINUTE

# what `gh release view` prints to stderr for a tag with no release
_GH_NOT_FOUND = "release not found"

# what the dry run shows in place of the dists and signatures it hasn't built
_DIST_PLACEHOLDER = f"{DIST_FOLDER}/<dist>"
_SIGNATURE_PLACEHOLDER = f"{DIST_FOLDER}/*.asc"
_VERSION_RE = re.compile(rf"v?(?P<version>{_RELEASE})")
_TAG_RE = re.compile(rf"v{_RELEASE}")

# a release heading and its underline (which may end the text)
_HEADING_RE = re.compile(
    rf"^v(?P<version>{_RELEASE}) \((?P<date>[^)\r\n]+)\)\r?\n-+(?:\r?\n|\Z)",
    re.MULTILINE,
)

_VERSION_ASSIGNMENT_RE = re.compile(r"^__version__\s*(?::[^=\n]*)?=(?!=)", re.MULTILINE)
_SUBHEADING_RE = re.compile(r"^(?P<title>[^\n]+)\n~+$", re.MULTILINE)
_LITERAL_RE = re.compile(r"``(?P<code>[^`]+)``")

# an unindented TOML table header (``[name]`` or ``[[name]]``), with any comment, up to
# its line break (``\n`` or ``\r\n``)
_TABLE_HEADER_RE = re.compile(
    rf"^\[(?P<name>{LINE_CHAR}*?)\][ \t]*{COMMENT}\r?$", re.MULTILINE
)


class _BumpType(StrEnum):
    """
    The version part a bump increments, in release-tuple order.

    Attributes:
        MAJOR: The major part (``X`` of ``X.Y.Z``).
        MINOR: The minor part (``Y``).
        PATCH: The patch part (``Z``).
    """

    MAJOR = "major"
    MINOR = "minor"
    PATCH = "patch"


class _VersionKey(StrEnum):
    """
    The name a file assigns the version to.

    Attributes:
        PYPROJECT: The name in pyproject.toml.
        MODULE: The name in a Python module.
    """

    PYPROJECT = "version"
    MODULE = "__version__"


_BUMP_TYPES: dict[str, _BumpType] = {
    "m": _BumpType.MAJOR,
    "major": _BumpType.MAJOR,
    "n": _BumpType.MINOR,
    "minor": _BumpType.MINOR,
    "p": _BumpType.PATCH,
    "patch": _BumpType.PATCH,
}


class _ChangelogRelease(NamedTuple):
    """A release section of the changelog."""

    version: str
    date: str
    body: str


def _parse_version(text: str) -> str:
    """
    Gets the release version in ``text``, a version or tag.

    Args:
        text: A version like ``3.1.0`` or a tag like ``v3.1.0``.

    Returns:
        The version, without the ``v``.

    Raises:
        ClickException: When ``text`` isn't a three-part release version.

    Examples:
        >>> _parse_version("v3.1.0")
        '3.1.0'
    """
    if match := _VERSION_RE.fullmatch(text):
        result = match.group("version")
    else:
        msg = f"Invalid release version {text!r} (expected X.Y.Z or vX.Y.Z)"
        raise click.ClickException(msg)

    return result


def _to_version(version: str) -> Version:
    """Parses a version string."""
    try:
        return Version(version)
    except InvalidVersion as error:
        msg = f"Invalid current version {version!r}"
        raise click.ClickException(msg) from error


def _bump_version(version: str, bump_type: _BumpType | str) -> str:
    """
    Bumps one part of ``version`` and resets the parts after it.

    Args:
        version: The current version.
        bump_type: The part to bump: a BumpType or its value.

    Returns:
        The new version.

    Raises:
        ClickException: When ``version`` isn't a valid version or has an epoch, or
            ``bump_type`` isn't a bump type.

    Examples:
        >>> _bump_version("3.0.2", _BumpType.MINOR)
        '3.1.0'
        >>> _bump_version("3.0.2", "major")
        '4.0.0'
    """
    parsed = _to_version(version)

    if parsed.epoch:
        # the release tags are vX.Y.Z, so a bump would drop the epoch and go backwards
        msg = f"Can't bump {version!r}. Versions with an epoch aren't supported."
        raise click.ClickException(msg)

    try:
        part = _BumpType(bump_type)
    except ValueError as error:
        values = ", ".join(_BumpType)
        msg = f"Invalid bump type {bump_type!r} (expected one of {values})"
        raise click.ClickException(msg) from error

    # the members are in release-tuple order, so a member's position is its index
    members = tuple(_BumpType)
    member_cnt = len(members)
    index = members.index(part)
    parts = [*parsed.release, 0, 0][:member_cnt]
    bumped = chain(parts[:index], [parts[index] + 1], [0] * (member_cnt - 1 - index))
    return ".".join(map(str, bumped))


def _get_version_line_re(key: _VersionKey, version: str) -> re.Pattern[str]:
    """Gets a ``key = "version"`` line regex (``key: type = "version"`` too)."""
    quoted = rf"""(?P<quote>["']){re.escape(version)}(?P=quote)"""
    tail = rf"(?P<tail>[ \t]*#{LINE_CHAR}*)?"

    # the line ends before its line break (``\n`` or ``\r\n``), so the patch keeps it
    end = r"[ \t]*(?=\r?$)"
    head = rf"(?P<head>{key}\s*(?::[^=\n]*)?=\s*)"
    return re.compile(rf"^{head}{quoted}{tail}{end}", re.MULTILINE)


def _gen_table_spans(source: str, table: str) -> Iterator[tuple[int, int]]:
    """Finds each TOML table's name and where its own lines start and end."""
    headers = _TABLE_HEADER_RE.finditer(source)
    bounds = ((h.group("name").strip(), h.end(), h.start()) for h in headers)
    final_bound = ("", 0, len(source))

    # each table ends where the next header starts, the last one at the end of the file
    for (name, start, _), (*_, end) in pairwise(chain(bounds, [final_bound])):
        if name == table:
            yield start, end


def _replace_version_line(
    source: str, key: _VersionKey, old: str, new: str, path: StrPath = "text"
) -> str:
    r"""
    Replaces ``old`` with ``new`` in the one ``key = "old"`` line of ``text``.

    Args:
        source: The file contents.
        key: The name assigned the version.
        old: The current version.
        new: The new version.

    Keyword Args:
        path: The path to report errors under.

    Returns:
        The patched text.

    Raises:
        ClickException: Unless exactly one line assigns ``old`` to ``key``.

    Examples:
        >>> text = 'requires = ["semver>=2.2.1"]\nversion = "3.0.2"\n'
        >>> args = (text, _VersionKey.PYPROJECT, "3.0.2", "3.1.0")
        >>> print(_replace_version_line(*args), end="")
        requires = ["semver>=2.2.1"]
        version = "3.1.0"
    """
    pattern = _get_version_line_re(key, old)

    def repl(match: re.Match[str]) -> str:
        quote, tail = match.group("quote"), match.group("tail") or ""
        return f"{match.group('head')}{quote}{new}{quote}{tail}"

    patched, count = pattern.subn(repl, source)

    if count != 1:
        msg = f"{path}: found {count} `{key} = {old!r}` lines, expected 1"
        raise click.ClickException(msg)

    return patched


def _replace_project_version(source: str, old: str, new: str, path: StrPath) -> str:
    """Replaces ``old`` with ``new`` in ``[project]``'s one ``version = "old"`` line."""
    spans = _gen_table_spans(source, "project")
    start, end = next(spans, (0, 0))
    where = f"{path} [project]"
    key = _VersionKey.PYPROJECT
    patched = _replace_version_line(source[start:end], key, old, new, where)
    return f"{source[:start]}{patched}{source[end:]}"


def _gen_changelog_releases(source: str) -> Iterator[_ChangelogRelease]:
    r"""
    Splits a changelog into its release sections, in document order.

    Args:
        source: The changelog's reStructuredText.

    Yields:
        Releases stripped of surrounding blank lines.

    Examples:
        >>> title = "Changelog\n=========\n\n"
        >>> new = "v1.1.0 (Unreleased)\n-------------------\n\n- New.\n\n"
        >>> old = "v1.0.0 (2026-12-18)\n-------------------\n\n- Old.\n"
        >>> for release in _gen_changelog_releases(title + new + old):
        ...     print(release)
        _ChangelogRelease(version='1.1.0', date='Unreleased', body='- New.')
        _ChangelogRelease(version='1.0.0', date='2026-12-18', body='- Old.')
    """
    matches = list(_HEADING_RE.finditer(source))

    # each body ends where the next heading starts, the last one at the end of text
    ends = [match.start() for match in matches[1:]] + [len(source)] * bool(matches)

    for match, end in zip(matches, ends, strict=True):
        body = source[match.end() : end].strip()
        yield _ChangelogRelease(match.group("version"), match.group("date"), body)


def _get_changelog_release(source: str, version: str) -> _ChangelogRelease | None:
    r"""
    Gets the changelog section of ``version``.

    Args:
        source: The changelog's reStructuredText.
        version: The release version (without ``v``).

    Returns:
        The release, or None when the changelog has no section for it.

    Examples:
        >>> text = "v1.1.0 (Unreleased)\n-------------------\n\n- New.\n"
        >>> _get_changelog_release(text, "1.1.0")
        _ChangelogRelease(version='1.1.0', date='Unreleased', body='- New.')
        >>> _get_changelog_release(text, "1.0.0")
    """
    releases = _gen_changelog_releases(source)
    return next((rel for rel in releases if rel.version == version), None)


def _add_release_date(source: str, version: str, today: date) -> str:
    r"""
    Adds a date to the changelog heading containing ``version``.

    Uses the first unreleased heading if none contain ``version``. Inserts a heading
    above the first release when the changelog has neither. New lines end in ``\r\n``
    when ``source`` has any, else ``\n``.

    Args:
        source: The changelog's reStructuredText.
        version: The release version (without ``v``).
        today: The release date.

    Returns:
        The patched changelog.

    Examples:
        >>> source = "v1.1.0 (Unreleased)\n-------------------\n\n- New.\n"
        >>> print(_add_release_date(source, "1.1.0", date(2026, 12, 18)), end="")
        v1.1.0 (2026-12-18)
        -------------------
        <BLANKLINE>
        - New.
    """
    newline = "\r\n" if "\r\n" in source else "\n"
    heading = f"v{version} ({today.isoformat()})"
    block = f"{heading}{newline}{'-' * len(heading)}{newline}"
    headings = list(_HEADING_RE.finditer(source))
    released = (m for m in headings if m.group("version") == version)
    unreleased = (m for m in headings if m.group("date").casefold() == _UNRELEASED_KEY)

    if (found := next(chain(released, unreleased), None)) is not None:
        result = source[: found.start()] + block + source[found.end() :]
    elif headings:
        at = headings[0].start()
        result = f"{source[:at]}{block}{newline}{source[at:]}"
    else:
        result = f"{source.rstrip()}{newline}{newline}{block}"

    return result


def _to_markdown(body: str) -> str:
    r"""
    Converts a changelog section body to Markdown.

    Args:
        body: The section's reStructuredText without its heading.

    Returns:
        The text with ``~~~`` subheadings as ``###`` headings and inline literals in
        single backticks.

    Examples:
        >>> print(_to_markdown("Added\n~~~~~\n\n- ``py.typed``"))
        ### Added
        <BLANKLINE>
        - `py.typed`
    """
    with_headings = _SUBHEADING_RE.sub(r"### \g<title>", body)
    return _LITERAL_RE.sub(r"`\g<code>`", with_headings)


def _gen_missing_tags(*tags: str, published: Iterable[str]) -> Iterator[str]:
    """
    Finds the release tags absent from ``published``, oldest first.

    Args:
        tags: The repo's tags.

    Keyword Args:
        published: The tags a publication target has.

    Yields:
        Each unpublished ``vX.Y.Z`` tag.

    Examples:
        >>> tags = ("v0.10.0", "v0.9.0", "v1.0.0", "x")
        >>> list(_gen_missing_tags(*tags, published=["v1.0.0"]))
        ['v0.9.0', 'v0.10.0']
    """
    missing = set(filter(_TAG_RE.fullmatch, tags)).difference(published)
    yield from sorted(missing, key=Version)


def _describe_failure(returncode: int, *args: StrPath) -> str:
    """Describes a tool run that exited with ``returncode``."""
    command = shlex.join(os.fspath(arg) for arg in args)
    return f"`{command}` failed with exit code {returncode}"


def _check_run(*args: StrPath, cwd: Path, env: dict[str, str] | None = None) -> None:
    """Runs a tool and fails when it does."""
    if returncode := run(*args, env=env, cwd=cwd):
        raise click.ClickException(_describe_failure(returncode, *args))


def _check_capture(*args: str, cwd: Path) -> str:
    """Gets a tool's stripped output and fails when the tool does."""
    try:
        return capture(*args, cwd=cwd).strip()
    except CalledProcessError as error:
        msg = _describe_failure(error.returncode, *args)
        raise click.ClickException(msg) from error


def _count_version_assignments(source: str) -> int:
    """Counts the lines that assign ``__version__``."""
    return len(_VERSION_ASSIGNMENT_RE.findall(source))


def _gen_paths(
    sources: FileContents, *paths: Path, old: str, new: str
) -> Iterator[tuple[Path, str]]:
    """Replaces ``old`` with ``new`` in each version file, which must assign it once."""
    replace = partial(_replace_version_line, key=_VersionKey.MODULE, old=old, new=new)

    for path in paths:
        if (count := _count_version_assignments(sources[path])) > 1:
            msg = f"{path}: found {count} `__version__ =` lines, expected 1"
            raise click.ClickException(msg)
        else:
            yield path, replace(sources[path], path=path)


def _build_bumped(
    project: Project, version: str, today: date, sources: FileContents
) -> FileContents:
    r"""
    Builds the content a bump changes.

    Args:
        project: The project.
        version: The new version.
        today: The release date.

        sources: pyproject.toml, version files, and changelog paths; each mapped to
            their source.

    Returns:
        pyproject.toml, version files, and changelog paths; each mapped to their bumped
        text.

    Raises:
        ClickException: When ``version`` isn't newer than the current version, a
            version line isn't found exactly once, a version file assigns
            ``__version__`` more than once, or the patched pyproject.toml differs from
            the original in more than ``[project].version``.

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> sources = {
        ...     Path("pyproject.toml"): '[project]\nversion = "1.0.0"\n',
        ...     Path("pkg/__init__.py"): '__version__ = "1.0.0"\n',
        ...     Path("CHANGES.rst"): "v1.1.0 (Unreleased)\n-------------------\n",
        ... }
        >>> bumped = _build_bumped(project, "1.1.0", date(2026, 12, 18), sources)
        >>> for path, text in bumped.items():
        ...     line = next(line for line in text.splitlines() if "1.1.0" in line)
        ...     print(f"{path}: {line}")
        pyproject.toml: version = "1.1.0"
        pkg/__init__.py: __version__ = "1.1.0"
        CHANGES.rst: v1.1.0 (2026-12-18)
    """
    old = project.version

    if Version(version) <= _to_version(old):
        msg = f"{version} isn't newer than the current version {old}"
        raise click.ClickException(msg)

    pyproject, changelog = project.pyproject, project.changelog_path
    source = sources[pyproject]
    patched = _replace_project_version(source, old, version, pyproject.name)
    original = tomllib.loads(source)
    _project = typing.cast("dict[str, object]", original.get("project", {}))  # noqa: TID251
    expected = {**original, "project": {**_project, "version": version}}

    if tomllib.loads(patched) != expected:
        # a version line inside a multiline string looks like [project]'s
        msg = f"{pyproject.name}: the bump changed more than [project].version"
        raise click.ClickException(msg)

    paths = dict(_gen_paths(sources, *project.version_paths, old=old, new=version))
    release_date = _add_release_date(sources[changelog], version, today)
    return {pyproject: patched, **paths, changelog: release_date}


def _get_bump_paths(project: Project) -> tuple[Path, ...]:
    """Gets the configured path for each file a bump changes."""
    return (project.pyproject, *project.version_paths, project.changelog_path)


def _read_version_files(real_paths: _RealPaths) -> FileContents:
    """Reads each configured path's source from its recorded real path."""
    read = partial(read_path, translate_newlines=False)
    return {path: read(real_path) for path, real_path in real_paths.items()}


def _write_real_files(sources: FileContents, real_paths: _RealPaths) -> None:
    """Writes each configured path's source to its recorded real path."""
    real_sources = {real_paths[path]: source for path, source in sources.items()}
    write_files(real_sources, translate_newlines=False)


def _read_unmoved(path: Path) -> str | None:
    """Reads a resolved path's source if it's readable and hasn't moved."""
    kwargs = {"missing_ok": True, "translate_newlines": False}

    try:
        static_path = path.resolve(strict=True) == path
        source = read_path(path, **kwargs) if static_path else None
    except (OSError, RuntimeError, click.ClickException):
        # it's missing or unreadable, or its links form a loop
        source = None

    return source


def _join_names(root: Path, *paths: Path) -> str:
    """Lists ``paths`` by their names relative to ``root``."""
    return ", ".join(path.relative_to(root).as_posix() for path in paths)


def _check_unchanged(root: Path, sources: FileContents, real_paths: _RealPaths) -> None:
    """
    Checks that no file was edited or repointed since it was read.

    Args:
        root: The folder to name files relative to.
        sources: Each configured path mapped to the source read from it.
        real_paths: Each configured path mapped to its recorded real path.

    Raises:
        ClickException: When any file has changed. The error names each one.
    """
    changed = [p for p, src in sources.items() if _read_unmoved(real_paths[p]) != src]

    if changed:
        names = _join_names(root, *changed)
        msg = f"Nothing was bumped, since these changed after being read: {names}"
        raise click.ClickException(msg)


def _split_restorable(
    path: Path, source: str, bumped: str, current: str | None
) -> tuple[dict[Path, str], list[Path]]:
    """
    Decides whether a failed bump restores a file, or leaves it as changed since.

    Args:
        path: The filepath.
        source: Its source before the bump.
        bumped: Source the bump wrote.
        current: Its source now (``None`` when ``path`` leads to another file or can't
            be read).

    Returns:
        The filepath mapped to its old source when it still holds what the bump wrote,
        and the filepath when it holds neither (each empty otherwise).

    Examples:
        >>> p = Path("CHANGES.rst")
        >>> restorable, changed = _split_restorable(p, "a", "b", "c")
        >>> restorable, [path.name for path in changed]
        ({}, ['CHANGES.rst'])
    """
    restorable = {path: source} if current == bumped else {}
    changed = [path] if current not in {bumped, source} else []
    return restorable, changed


def _bump(
    project: Project,
    version: str,
    *,
    dry_run: bool,
    today: date,
    report: Callable[[str], None],
) -> None:
    """
    Sets the project's version and changelog heading date, and relocks.

    Stops before writing anything if a file was edited or repointed since it was read. A
    failed bump restores each file that still holds what the bump wrote (even one that
    replaced the original during the bump) and skips any files edited or repointed by
    then. Overwrites edits and writes through swapped links made just after each check.

    Args:
        project: The project.
        version: The new version.

    Keyword Args:
        dry_run: Whether to only report the changes.
        today: The release date.
        report: Shows a progress line.

    Raises:
        ClickException:
            - When ``version`` isn't newer than the current version, a file is missing
              or has changed since it was read, or a version line isn't found exactly
              once. Raised before writing any file.
            - When ``uv lock`` fails, or when a write fails and a changed file can't be
              restored. Raised after restoring the unchanged files.

            The error names any changed or moved files.

        OSError: When a file can't be written. Raised after restoring the other files
            already written.
    """
    # resolve links first, so redirecting one later has no effect
    real_paths = map_to(Path.resolve, _get_bump_paths(project))

    # build every file before writing any, so a failure leaves no file half-bumped
    sources = _read_version_files(real_paths)
    bumped = _build_bumped(project, version, today, sources)

    if dry_run:
        for path in bumped:
            report(f"Would set {version} in {path.relative_to(project.root)}")

        report("Would run: uv lock")
    else:
        _check_unchanged(project.root, sources, real_paths)

        try:
            _write_real_files(bumped, real_paths)

            # uv lock must use the project's own environment, not whichever is active
            _check_run("uv", "lock", env=strip_venv(os.environ), cwd=project.root)
        except (OSError, click.ClickException) as error:
            changed: list[Path] = []

            # read each file just before restoring it to keep edits made after bumping
            for path, source in sources.items():
                current = _read_unmoved(real_paths[path])
                args = (path, source, bumped[path], current)
                restorable, edited = _split_restorable(*args)
                _write_real_files(restorable, real_paths)
                changed.extend(edited)

            if changed:
                names = _join_names(project.root, *changed)
                msg = (
                    f"{error}\nNot restored (changed since the bump wrote it): {names}"
                )
                raise click.ClickException(msg) from error

            raise

        report(f"Bumped {project.name} from {project.version} to {version}")
        report("Review and commit these changes, then run `manage release`")


class _Checkout(NamedTuple):
    """
    The part of the checkout the tag checks read.

    Attributes:
        status: ``git status --porcelain`` output (empty for a clean tree).
        branch: The current branch.
        heads: The HEAD and upstream commits (``None`` when either can't be resolved).
        tagged: Whether the release tag already exists.
        version_sources: Each version path mapped to its source text.
        changelog_source: The changelog source text.
    """

    status: str
    branch: str
    heads: tuple[str, str] | None
    tagged: bool
    version_sources: FileContents
    changelog_source: str


def _load_checkout(project: Project) -> _Checkout:
    """
    Reads what the tag checks need from the project's checkout.

    Args:
        project: The project.

    Returns:
        The part of the checkout the tag checks read.

    Raises:
        ClickException: When a git query fails or a checked file is missing.
    """
    root = project.root
    status = _check_capture("git", "status", "--porcelain", cwd=root)
    branch = _check_capture("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=root)
    main = f"refs/heads/{_MAIN_BRANCH}"

    try:
        # the remote's own head, since the local origin/master can be stale
        head = capture("git", "rev-parse", "HEAD", cwd=root).strip()
        listing = capture("git", "ls-remote", _REMOTE, main, cwd=root)
    except CalledProcessError:
        heads = None
    else:
        heads = (head, remote[0]) if (remote := listing.split()[:1]) else None

    tagged = _check_capture("git", "tag", "--list", f"v{project.version}", cwd=root)

    return _Checkout(
        status=status,
        branch=branch,
        heads=heads,
        tagged=bool(tagged),
        version_sources=map_to(read_path, project.version_paths),
        changelog_source=read_path(project.changelog_path),
    )


def _gen_version_problems(project: Project, checkout: _Checkout) -> Iterator[str]:
    """Finds the version files that don't set ``__version__`` to the version once."""
    version = project.version
    version_re = _get_version_line_re(_VersionKey.MODULE, version)

    for path, source in checkout.version_sources.items():
        name = path.relative_to(project.root).as_posix()

        if (count := _count_version_assignments(source)) > 1:
            yield f"{name} sets __version__ {count} times, expected 1"
        elif not version_re.search(source):
            yield f"{name} doesn't set __version__ to {version!r}"


def _gen_tag_problems(project: Project, checkout: _Checkout) -> Iterator[str]:
    r"""
    Checks whether the project's version can be tagged.

    Args:
        project: The project.
        checkout: The project's checkout.

    Yields:
        Reasons it can't be.

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> init = {Path("pkg/__init__.py"): '__version__ = "1.0.0"\n'}
        >>> changes = "v1.0.0 (2026-12-18)\n---\n"
        >>> checkout = _Checkout("", "dev", ("abc", "abc"), False, init, changes)
        >>> list(_gen_tag_problems(project, checkout))
        ['the branch is dev, not master']
    """
    version = project.version
    tag, upstream = f"v{version}", f"{_REMOTE}/{_MAIN_BRANCH}"

    if checkout.status:
        yield "the working tree has uncommitted changes"

    if checkout.branch != _MAIN_BRANCH:
        yield f"the branch is {checkout.branch}, not {_MAIN_BRANCH}"

    if checkout.heads is None:
        yield f"{upstream} can't be resolved"
    elif checkout.heads[0] != checkout.heads[1]:
        yield f"HEAD isn't {upstream}"

    if checkout.tagged:
        yield f"{tag} is already tagged"

    yield from _gen_version_problems(project, checkout)

    release = _get_changelog_release(checkout.changelog_source, version)

    try:
        _ = date.fromisoformat(release.date if release else "")
    except ValueError:
        yield f"{project.changelog} has no dated heading for {tag}"


class _TagAction(Enum):
    """Dist tagging actions."""

    SIGN = "sign"
    RUN = "run"
    WAIT = "wait"
    COMPARE = "compare"


class _TagStep(NamedTuple):
    """
    A dist tagging step.

    Attributes:
        action: What the step does.
        args: The command a ``SIGN`` or ``RUN`` step runs (empty for the others).
    """

    action: _TagAction
    args: tuple[str, ...] = ()


def _get_upload_args(tag: str, *signatures: str) -> tuple[str, ...]:
    """
    Gets the command that uploads the signatures to the GitHub release.

    Args:
        tag: The release tag.
        signatures: The signature paths.

    Returns:
        The command.

    Examples:
        >>> _get_upload_args("v1.0.0", "dist/a.whl.asc")
        ('gh', 'release', 'upload', 'v1.0.0', 'dist/a.whl.asc')
    """
    return ("gh", "release", "upload", tag, *signatures)


def _gen_tag_steps(
    project: Project,
    tag: str,
    *dists: StrPath,
    signatures: Iterable[str] | None = None,
) -> Iterator[_TagStep]:
    """
    Plans the steps for tagging a release's built dists.

    Args:
        project: The project.
        tag: The release tag.
        dists: The built dists.

    Keyword Args:
        signatures: The dists' signature paths.

    Yields:
        Ordered tag steps.

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> [step.action.value for step in _gen_tag_steps(project, "v1.0.0")]
        ['run', 'run', 'wait', 'compare', 'run']
    """
    for dist in map(str, dists):
        yield _TagStep(_TagAction.SIGN, ("gpg", "--detach-sign", "-a", dist))

    message = f"{project.name} {tag}"
    yield _TagStep(_TagAction.RUN, ("git", "tag", "-s", tag, "-m", message))

    # CI builds once, then publishes that build to PyPI and the GitHub release
    yield _TagStep(_TagAction.RUN, ("git", "push", _REMOTE, tag))
    yield _TagStep(_TagAction.WAIT)

    # Only apply signatures if the local dists match CI's
    yield _TagStep(_TagAction.COMPARE)
    sigs: Iterable[str] = () if signatures is None else signatures
    yield _TagStep(_TagAction.RUN, _get_upload_args(tag, *sigs))


def _gen_quoted_args(*args: str) -> Iterable[str]:
    """Quote command args for display."""
    placeholders = {_DIST_PLACEHOLDER, _SIGNATURE_PLACEHOLDER}

    for arg in args:
        yield arg if arg in placeholders else shlex.quote(arg)


def _describe_tag_step(step: _TagStep, tag: str) -> str:
    """
    Describes a tag step the way a dry run echoes it.

    Args:
        step: The tag step.
        tag: The release tag.

    Returns:
        The description.

    Examples:
        >>> step = _TagStep(_TagAction.RUN, ("git", "push", "origin", "v1"))
        >>> _describe_tag_step(step, "v1")
        'run: git push origin v1'
    """
    joined = " ".join(_gen_quoted_args(*step.args))

    match step.action:
        case _TagAction.SIGN:
            description = f"sign each with: {joined}"
        case _TagAction.RUN:
            description = f"run: {joined}"
        case _TagAction.WAIT:
            minutes = _WAIT_SECONDS // _SECONDS_PER_MINUTE
            description = f"wait up to {minutes} minutes for the GitHub release {tag}"
        case _:  # _TagAction.COMPARE
            checks = "compare their sha256, and verify the signatures"
            description = f"download the release's dists, {checks}"

    return description


def _gen_tag_step_descriptions(project: Project, tag: str) -> Iterator[str]:
    """
    Describes the steps needed to tag a release.

    Args:
        project: The project.
        tag: The release tag.

    Yields:
        Tag step descriptions.

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> for description in _gen_tag_step_descriptions(project, "v1.0.0"):
        ...     print(description)
        build the wheel and sdist into dist/
        sign each with: gpg --detach-sign -a dist/<dist>
        run: git tag -s v1.0.0 -m 'pkg v1.0.0'
        run: git push origin v1.0.0
        wait up to 15 minutes for the GitHub release v1.0.0
        download the release's dists, compare their sha256, and verify the signatures
        run: gh release upload v1.0.0 dist/*.asc
    """
    yield f"build the wheel and sdist into {DIST_FOLDER}/"
    args = (project, tag, _DIST_PLACEHOLDER)
    steps = _gen_tag_steps(*args, signatures=[_SIGNATURE_PLACEHOLDER])
    yield from map(_describe_tag_step, steps, repeat(tag))


class _ReleaseStatus(StrEnum):
    """
    The GitHub CI release status.

    Each value completes "the GitHub release <tag> ...".

    Attributes:
        MISSING: CI hasn't created the release.
        DRAFT: The release exists but isn't published.
        INCOMPLETE: The release is published without every dist.
        READY: The release is published with every dist.
    """

    MISSING = "isn't created yet"
    DRAFT = "is still a draft"
    INCOMPLETE = "is missing dists"
    READY = "is ready"


class _GhAsset(msgspec.Struct, frozen=True):
    """
    The part of a ``gh release view`` asset the release wait reads.

    Attributes:
        name: The asset's file name.
    """

    name: str


class _GhRelease(msgspec.Struct, frozen=True, rename={"is_draft": "isDraft"}):
    """
    The part of ``gh release view --json`` output the release wait reads.

    Attributes:
        is_draft: Whether the release is a draft (gh's ``isDraft``).
        assets: The release's attached files.
    """

    is_draft: bool
    assets: list[_GhAsset]


def _parse_gh_release(source: str) -> _GhRelease:
    """
    Parses ``gh release view --json isDraft,assets`` output.

    Args:
        source: gh's JSON output.

    Returns:
        The release.

    Raises:
        ClickException: When the output isn't shaped like a gh release.

    Examples:
        >>> _parse_gh_release('{"isDraft": false, "assets": [{"name": "a.whl"}]}')
        _GhRelease(is_draft=False, assets=[_GhAsset(name='a.whl')])
    """
    return decode(source, _GhRelease, context="gh sent a malformed release view")


def _get_release_status(release: _GhRelease | None, *names: str) -> _ReleaseStatus:
    """
    Gets ``release``'s publish status for ``names``.

    Args:
        release: The release.
        names: Dist file names the release must have.

    Returns:
        The release's status.

    Examples:
        >>> release = _GhRelease(is_draft=False, assets=[_GhAsset("a.whl")])
        >>> _get_release_status(release, "a.whl").name
        'READY'
        >>> _get_release_status(release, "a.whl", "a.tar.gz").name
        'INCOMPLETE'
    """
    if release is None:
        status = _ReleaseStatus.MISSING
    elif release.is_draft:
        status = _ReleaseStatus.DRAFT
    elif not set(names).issubset(asset.name for asset in release.assets):
        status = _ReleaseStatus.INCOMPLETE
    else:
        status = _ReleaseStatus.READY

    return status


def _get_gh_release(tag: str, cwd: Path) -> _GhRelease | None:
    """
    Gets the GitHub ``tag`` release.

    Args:
        tag: The release's tag.
        cwd: The repository to call ``gh`` from.

    Returns:
        The release if present.

    Raises:
        ClickException: When ``gh`` fails for any reason but a missing release (e.g., it
            isn't logged in, or can't reach GitHub), or its output isn't shaped like a
            release.
    """
    args = ("gh", "release", "view", tag, "--json", "isDraft,assets")
    release: _GhRelease | None = None

    try:
        source = capture(*args, cwd=cwd)
    except CalledProcessError as error:
        stderr = get_output(error, stderr=True).strip()

        if _GH_NOT_FOUND not in stderr:
            msg = f"Can't check the GitHub release {tag}: {stderr or error}"
            raise click.ClickException(msg) from error
    else:
        release = _parse_gh_release(source)

    return release


def _wait_for_release(
    tag: str, *names: str, cwd: Path, report: Callable[[str], None]
) -> _ReleaseStatus:
    """
    Waits for CI to publish the GitHub release with ``names`` attached.

    Args:
        tag: The release tag.
        names: The dist file names the release must have.

    Keyword Args:
        cwd: The folder to run gh in.
        report: Shows a progress line.

    Returns:
        The release's status when it became ready or the wait timed out.
    """
    deadline = monotonic() + _WAIT_SECONDS

    # On each poll CI creates, publishes, and fills the release
    while (
        status := _get_release_status(_get_gh_release(tag, cwd), *names)
    ) is not _ReleaseStatus.READY:
        if monotonic() >= deadline:
            break

        report(f"Waiting: the GitHub release {tag} {status}...")
        sleep(_POLL_SECONDS)

    return status


def _hash_by_name(*paths: Path) -> dict[str, str]:
    """Gets each file's sha256 hex digest, by file name."""
    return {path.name: hashlib.sha256(read_bytes(path)).hexdigest() for path in paths}


def _get_download_args(tag: str, *names: str, folder: StrPath) -> tuple[str, ...]:
    """
    Gets the command that downloads the GitHub release's dists.

    Args:
        tag: The release tag.
        names: The dists' file names.

    Keyword Args:
        folder: The folder to download them into.

    Returns:
        The command.

    Examples:
        >>> _get_download_args("v1.0.0", "a.whl", folder="tmp")
        ('gh', 'release', 'download', 'v1.0.0', '--dir', 'tmp', '--pattern', 'a.whl')
    """
    patterns = chain.from_iterable(("--pattern", name) for name in names)
    return ("gh", "release", "download", tag, "--dir", str(folder), *patterns)


def _download_dists(tag: str, *names: str, folder: Path, cwd: Path) -> Iterator[Path]:
    """Downloads the release's ``names`` into ``folder``."""
    _check_run(*_get_download_args(tag, *names, folder=folder), cwd=cwd)
    return filter(Path.is_file, map(folder.joinpath, names))


def _cmp_hashes(local: Mapping[str, str], remote: Mapping[str, str]) -> Iterator[str]:
    """
    Compares the local dists' sha256 hashes with the release's.

    Args:
        local: Each local dist file name mapped to its sha256 hash.
        remote: Each remote dist file name mapped to its sha256 hash.

    Yields:
        Mismatch descriptions, in ``local`` order.

    Examples:
        >>> next(_cmp_hashes({"a.whl": "1", "a.tar.gz": "2"}, {"a.whl": "1"}))
        'a.tar.gz: not in the release.'
    """
    for name, local_hash in local.items():
        if (remote_hash := remote.get(name)) is None:
            yield f"{name}: not in the release."
        elif local_hash != remote_hash:
            yield f"{name}: hash mismatch. local={local_hash} vs release={remote_hash}."


def _verify_signatures(
    signatures: Mapping[str, str], *dists: Path, cwd: Path
) -> Iterator[str]:
    """Verifies ``dists`` and generates failures if any."""
    for dist in dists:
        if run("gpg", "--verify", signatures[dist.name], str(dist), cwd=cwd):
            yield f"{dist.name}: the local signature doesn't match the release's."


def _run_tag_plan(
    tag: str,
    *dists: Path,
    project: Project,
    report: Callable[[str], None],
) -> None:
    """Runs the post build steps: sign, tag, push, wait, compare, upload."""
    root, names = project.root, [dist.name for dist in dists]
    signatures = [f"{dist}.asc" for dist in dists]
    signed = dict(zip(names, signatures, strict=True))
    local = _hash_by_name(*dists)  # hash before signing to detect dists modifications

    # copy before verifying to prevent signature modifications
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        copies = [str(folder / Path(signature).name) for signature in signatures]

        for step in _gen_tag_steps(project, tag, *dists, signatures=copies):
            if step.action in {_TagAction.SIGN, _TagAction.RUN}:
                _check_run(*step.args, cwd=root)
            elif step.action is _TagAction.WAIT:
                status = _wait_for_release(tag, *names, cwd=root, report=report)

                if status is not _ReleaseStatus.READY:
                    # sha256sum -c checks the downloaded dists against the signed hashes
                    fetch_folder = Path(tempfile.gettempdir(), tag)
                    download = _get_download_args(tag, *names, folder=fetch_folder)
                    fetched = {name: str(fetch_folder / name) for name in names}
                    sums = (f"{local[name]}  {path}" for name, path in fetched.items())
                    printf = shlex.join(("printf", r"%s\n", *sums))
                    check = f"{printf} | sha256sum -c"
                    verifies = (
                        ("gpg", "--verify", signed[name], path)
                        for name, path in fetched.items()
                    )
                    upload = _get_upload_args(tag, *signatures)
                    rest = map(shlex.join, [*verifies, upload])
                    cmds = " &&\n".join([shlex.join(download), check, *rest])
                    wait = f"Timed out waiting for the GitHub release {tag}"
                    msg = f"{wait}, which {status}. Once it exists, run:\n{cmds}"
                    raise click.ClickException(msg)
            else:
                _remotes = _download_dists(tag, *names, folder=folder, cwd=root)
                remotes = list(_remotes)
                remote = _hash_by_name(*remotes)

                if not (problems := list(_cmp_hashes(local, remote))):
                    for signature in signatures:
                        _ = copy_path(Path(signature), folder)

                    verified = dict(zip(names, copies, strict=True))
                    problems = list(_verify_signatures(verified, *remotes, cwd=root))

                if mismatches := "\n".join(problems):
                    differ = f"The {tag} release's dists differ from the signed ones"
                    msg = f"{differ} (no signatures uploaded):\n{mismatches}"
                    raise click.ClickException(msg)


def _tag_release(
    project: Project, *, dry_run: bool, report: Callable[[str], None]
) -> None:
    """
    Builds, signs, tags, and pushes the release; then signs the GitHub release.

    Uploads signatures only once the release's dists match the local ones.

    Args:
        project: The project.

    Keyword Args:
        dry_run: Whether to only run the checks and report the steps.
        report: Shows a progress line.

    Raises:
        ClickException: When a check or step fails, the wait times out, or the
            release's dists differ from the local ones.
    """
    tag = f"v{project.version}"
    problems = _gen_tag_problems(project, _load_checkout(project))

    if problem_description := "\n- ".join(problems):
        msg = f"Can't release {tag}:\n- {problem_description}"
        raise click.ClickException(msg)

    if dry_run:
        for description in _gen_tag_step_descriptions(project, tag):
            report(f"Would {description}")
    else:
        dists = build_checked_dists(project, project.root / DIST_FOLDER)
        _run_tag_plan(tag, *dists, project=project, report=report)
        published = f"Published the signed GitHub release {tag}"
        report(f"{published}. Check PyPI with manage missing.")


def _gen_github_tags(cwd: Path, *, releases: bool = False) -> Iterator[str]:
    """Lists the repo's GitHub tags, or its GitHub release tags."""
    param, field = ("releases", "tag_name") if releases else ("tags", "name")

    # gh fills in {owner} and {repo} from the checkout's remote
    url = f"repos/{{owner}}/{{repo}}/{param}?per_page=100"
    args = ("gh", "api", "--paginate", "--jq")
    yield from _check_capture(*args, f".[].{field}", url, cwd=cwd).split()


@click.command(name="bump")
@click.argument("target", metavar="[m|n|p|VERSION]", required=False)
@click.option("-d", "--dry-run", is_flag=True, help="Echo each step only.")
def _bump_command(*, target: str | None, dry_run: bool) -> None:
    """
    Bumps the major (m), minor (n), or patch (p) version; or sets it to VERSION.

    Edits pyproject.toml, the configured version files, the changelog, and uv.lock for
    you to commit. With no argument, echoes the current version and changes nothing.
    """
    project = load_project()

    if target is None:
        click.echo(f"Current version: {project.version}")
        version = None
    elif bump_type := _BUMP_TYPES.get(target):
        version = _bump_version(project.version, bump_type)
    else:
        version = _parse_version(target)

    if version is not None:
        _bump(project, version, dry_run=dry_run, today=get_today(), report=click.echo)


@click.command(name="release")
@click.option(
    "-d", "--dry-run", is_flag=True, help="Run the checks and echo each step only."
)
def _release_command(*, dry_run: bool) -> None:
    """
    Tags, signs, and pushes the current version's release.

    Needs a clean, pushed master whose changelog dates the version.
    """
    _tag_release(load_project(), dry_run=dry_run, report=click.echo)


@click.command(name="release-notes")
@click.argument("version", required=False)
def _release_notes_command(*, version: str | None) -> None:
    """Echoes a version's changelog section as Markdown (default: the current)."""
    project = load_project()
    wanted = _parse_version(version) if version else project.version
    source = read_path(project.changelog_path)

    if (release := _get_changelog_release(source, wanted)) is None:
        msg = f"{project.changelog} has no section for v{wanted}"
        raise click.ClickException(msg)

    click.echo(_to_markdown(release.body))


@click.command(name="missing")
def _missing_command() -> None:
    """Lists the repo's release tags missing a GitHub release or PyPI upload."""
    project = load_project()
    tags = _gen_github_tags(project.root)
    release_tags = _gen_github_tags(project.root, releases=True)
    missing_tags = partial(_gen_missing_tags, *tags)
    versions = (f"v{release}" for release in fetch_pypi_releases(project.name))

    for target, target_tags in [("github", release_tags), ("pypi", versions)]:
        click.echo(f"{target}:")

        for tag in missing_tags(published=target_tags):
            click.echo(f"  {tag}")


BUMP_COMMAND = _bump_command
RELEASE_COMMAND = _release_command
RELEASE_NOTES_COMMAND = _release_notes_command
MISSING_COMMAND = _missing_command
