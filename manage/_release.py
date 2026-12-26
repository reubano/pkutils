"""Bumps the version, tags and signs releases, and lists unpublished releases."""

import hashlib
import os
import re
import shlex
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import date
from enum import Enum, StrEnum
from functools import partial
from itertools import chain, pairwise, repeat
from pathlib import Path
from subprocess import CalledProcessError
from time import monotonic, sleep
from typing import NamedTuple, cast

import click
import msgspec
from packaging.version import InvalidVersion, Version

from ._build import DIST_FOLDER, build_checked_dists
from ._files import FileContents, read_path, write_files
from ._lint_bounds import fetch_releases
from ._project import COMMENT, LINE_CHAR, Project, align, get_today, load_project
from ._run import StrPath, capture, run, strip_venv

# Only accept vX.Y.Z tags of ASCII digits without a leading zero
_PART = "(?:0|[1-9][0-9]*)"
_RELEASE = rf"{_PART}\.{_PART}\.{_PART}"

MAIN_BRANCH = "master"
REMOTE = "origin"
UNRELEASED = "Unreleased"

# how often, and how long, to wait for CI to create the GitHub release
POLL_SECONDS = 15
WAIT_SECONDS = 15 * 60

# what `gh release view` prints to stderr for a tag with no release
GH_NOT_FOUND = "release not found"

# what the dry run shows in place of the dists and signatures it hasn't built
DIST_PLACEHOLDER = f"{DIST_FOLDER}/<dist>"
SIGNATURE_PLACEHOLDER = f"{DIST_FOLDER}/*.asc"
VERSION_RE = re.compile(rf"v?(?P<version>{_RELEASE})")
TAG_RE = re.compile(rf"v{_RELEASE}")

# a release heading and its underline (which may end the text)
HEADING_RE = re.compile(
    rf"^v(?P<version>{_RELEASE}) \((?P<date>[^)\r\n]+)\)\r?\n-+(?:\r?\n|\Z)",
    re.MULTILINE,
)

VERSION_ASSIGNMENT_RE = re.compile(r"^__version__\s*=(?!=)", re.MULTILINE)

SUBHEADING_RE = re.compile(r"^(?P<title>[^\n]+)\n~+$", re.MULTILINE)
LITERAL_RE = re.compile(r"``(?P<code>[^`]+)``")

# an unindented TOML table header (``[name]`` or ``[[name]]``), with any comment, up to
# its line break (``\n`` or ``\r\n``)
TABLE_HEADER_RE = re.compile(
    rf"^\[(?P<name>{LINE_CHAR}*?)\][ \t]*{COMMENT}\r?$", re.MULTILINE
)


class BumpType(StrEnum):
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


BUMP_TYPES: dict[str, BumpType] = {
    "m": BumpType.MAJOR,
    "major": BumpType.MAJOR,
    "n": BumpType.MINOR,
    "minor": BumpType.MINOR,
    "p": BumpType.PATCH,
    "patch": BumpType.PATCH,
}


class Release(NamedTuple):
    """A release section of the changelog."""

    version: str
    date: str
    body: str


def parse_version(text: str) -> str:
    """
    Gets the release version in ``text``, a version or tag.

    Args:
        text: A version like ``3.1.0`` or a tag like ``v3.1.0``.

    Returns:
        The version, without the ``v``.

    Raises:
        ClickException: When ``text`` isn't a three-part release version.

    Examples:
        >>> parse_version("v3.1.0")
        '3.1.0'
    """
    if match := VERSION_RE.fullmatch(text):
        result = match.group("version")
    else:
        msg = f"Invalid release version {text!r} (expected X.Y.Z or vX.Y.Z)"
        raise click.ClickException(msg)

    return result


def _parse_version(version: str) -> Version:
    """Parses a version string."""
    try:
        return Version(version)
    except InvalidVersion as error:
        msg = f"Invalid current version {version!r}"
        raise click.ClickException(msg) from error


def bump_version(version: str, bump_type: BumpType | str) -> str:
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
        >>> bump_version("3.0.2", BumpType.MINOR)
        '3.1.0'
        >>> bump_version("3.0.2", "major")
        '4.0.0'
    """
    parsed = _parse_version(version)

    if parsed.epoch:
        # the release tags are vX.Y.Z, so a bump would drop the epoch and go backwards
        msg = f"Can't bump {version!r}. Versions with an epoch aren't supported."
        raise click.ClickException(msg)

    try:
        part = BumpType(bump_type)
    except ValueError as error:
        values = ", ".join(BumpType)
        msg = f"Invalid bump type {bump_type!r} (expected one of {values})"
        raise click.ClickException(msg) from error

    # the members are in release-tuple order, so a member's position is its index
    members = tuple(BumpType)
    member_cnt = len(members)
    index = members.index(part)
    parts = [*parsed.release, 0, 0][:member_cnt]
    bumped = chain(parts[:index], [parts[index] + 1], [0] * (member_cnt - 1 - index))
    return ".".join(map(str, bumped))


def _get_version_line_re(key: str, version: str) -> re.Pattern[str]:
    """Gets a ``key = "version"`` line regex."""
    quoted = rf"""(?P<quote>["']){re.escape(version)}(?P=quote)"""
    tail = rf"(?P<tail>[ \t]*#{LINE_CHAR}*)?"

    # the line ends before its line break (``\n`` or ``\r\n``), so the patch keeps it
    end = r"[ \t]*(?=\r?$)"
    return re.compile(rf"^(?P<head>{key}\s*=\s*){quoted}{tail}{end}", re.MULTILINE)


def _gen_table_spans(source: str, table: str) -> Iterator[tuple[int, int]]:
    """Finds each TOML table's name and where its own lines start and end."""
    headers = TABLE_HEADER_RE.finditer(source)
    bounds = ((h.group("name").strip(), h.end(), h.start()) for h in headers)
    final_bound = ("", 0, len(source))

    # each table ends where the next header starts, the last one at the end of the file
    for (name, start, _), (*_, end) in pairwise(chain(bounds, [final_bound])):
        if name == table:
            yield start, end


def replace_version_line(
    source: str, key: str, old: str, new: str, filename: StrPath = "text"
) -> str:
    r"""
    Replaces ``old`` with ``new`` in the one ``key = "old"`` line of ``text``.

    Args:
        source: The file contents.
        key: The name assigned the version (e.g., ``version`` or ``__version__``).
        old: The current version.
        new: The new version.

    Keyword Args:
        filename: The file name to report errors under.

    Returns:
        The patched text.

    Raises:
        ClickException: Unless exactly one line assigns ``old`` to ``key``.

    Examples:
        >>> text = 'requires = ["semver>=2.2.1"]\nversion = "3.0.2"\n'
        >>> print(replace_version_line(text, "version", "3.0.2", "3.1.0"), end="")
        requires = ["semver>=2.2.1"]
        version = "3.1.0"
    """
    pattern = _get_version_line_re(key, old)

    def repl(match: re.Match[str]) -> str:
        quote, tail = match.group("quote"), match.group("tail") or ""
        return f"{match.group('head')}{quote}{new}{quote}{tail}"

    patched, count = pattern.subn(repl, source)

    if count != 1:
        msg = f"{filename}: found {count} `{key} = {old!r}` lines, expected 1"
        raise click.ClickException(msg)

    return patched


def _replace_table_version(
    source: str, table: str, old: str, new: str, filename: StrPath
) -> str:
    """Replaces ``old`` with ``new`` in a table's one ``version = "old"`` line."""
    spans = _gen_table_spans(source, table)
    start, end = next(spans, (0, 0))
    where = f"{filename} [{table}]"
    patched = replace_version_line(source[start:end], "version", old, new, where)
    return f"{source[:start]}{patched}{source[end:]}"


def gen_releases(source: str) -> Iterator[Release]:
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
        >>> for release in gen_releases(title + new + old):
        ...     print(release)
        Release(version='1.1.0', date='Unreleased', body='- New.')
        Release(version='1.0.0', date='2026-12-18', body='- Old.')
    """
    matches = list(HEADING_RE.finditer(source))

    # each body ends where the next heading starts, the last one at the end of text
    ends = [match.start() for match in matches[1:]] + [len(source)] * bool(matches)

    for match, end in zip(matches, ends, strict=True):
        body = source[match.end() : end].strip()
        yield Release(match.group("version"), match.group("date"), body)


def get_release(source: str, version: str) -> Release | None:
    r"""
    Gets the changelog section of ``version``.

    Args:
        source: The changelog's reStructuredText.
        version: The release version (without ``v``).

    Returns:
        The release, or None when the changelog has no section for it.

    Examples:
        >>> text = "v1.1.0 (Unreleased)\n-------------------\n\n- New.\n"
        >>> get_release(text, "1.1.0")
        Release(version='1.1.0', date='Unreleased', body='- New.')
        >>> get_release(text, "1.0.0")
    """
    return next((rel for rel in gen_releases(source) if rel.version == version), None)


def match_headings(
    version: str, *matches: re.Match[str]
) -> Iterator[tuple[re.Match[str] | None, re.Match[str] | None]]:
    for match in matches:
        if match.group("version") == version:
            yield match, None
        elif match.group("date").casefold() == UNRELEASED.casefold():
            yield None, match


def add_release_date(source: str, version: str, today: date) -> str:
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
        >>> print(add_release_date(source, "1.1.0", date(2026, 12, 18)), end="")
        v1.1.0 (2026-12-18)
        -------------------
        <BLANKLINE>
        - New.
    """
    newline = "\r\n" if "\r\n" in source else "\n"
    heading = f"v{version} ({today.isoformat()})"
    block = f"{heading}{newline}{'-' * len(heading)}{newline}"
    headings = list(HEADING_RE.finditer(source))
    matches = align(match_headings(version, *headings))

    if (found := next(matches, None)) is not None:
        result = source[: found.start()] + block + source[found.end() :]
    elif headings:
        at = headings[0].start()
        result = f"{source[:at]}{block}{newline}{source[at:]}"
    else:
        result = f"{source.rstrip()}{newline}{newline}{block}"

    return result


def to_markdown(body: str) -> str:
    r"""
    Converts a changelog section body to Markdown.

    Args:
        body: The section's reStructuredText without its heading.

    Returns:
        The text with ``~~~`` subheadings as ``###`` headings and inline literals in
        single backticks.

    Examples:
        >>> print(to_markdown("Added\n~~~~~\n\n- ``py.typed``"))
        ### Added
        <BLANKLINE>
        - `py.typed`
    """
    with_headings = SUBHEADING_RE.sub(r"### \g<title>", body)
    return LITERAL_RE.sub(r"`\g<code>`", with_headings)


def gen_missing_tags(*tags: str, published: Iterable[str]) -> Iterator[str]:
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
        >>> list(gen_missing_tags(*tags, published=["v1.0.0"]))
        ['v0.9.0', 'v0.10.0']
    """
    missing = set(filter(TAG_RE.fullmatch, tags)).difference(published)
    yield from sorted(missing, key=Version)


def check_run(*args: StrPath, cwd: Path, env: dict[str, str] | None = None) -> None:
    """Runs a tool and fails when it does."""
    if returncode := run(*args, env=env, cwd=cwd):
        command = shlex.join(os.fspath(arg) for arg in args)
        msg = f"`{command}` failed with exit code {returncode}"
        raise click.ClickException(msg)


def check_capture(*args: str, cwd: Path) -> str:
    """Gets a tool's stripped output and fails when the tool does."""
    try:
        return capture(*args, cwd=cwd).strip()
    except CalledProcessError as error:
        msg = f"`{shlex.join(args)}` failed with exit code {error.returncode}"
        raise click.ClickException(msg) from error


def _count_version_assignments(source: str) -> int:
    """Counts the lines that assign ``__version__``."""
    return len(VERSION_ASSIGNMENT_RE.findall(source))


def _gen_paths(
    sources: FileContents, *paths: Path, old: str, new: str
) -> Iterator[tuple[Path, str]]:
    """Replaces ``old`` with ``new`` in each version file, which must assign it once."""
    replace = partial(replace_version_line, key="__version__", old=old, new=new)

    for path in paths:
        if (count := _count_version_assignments(sources[path])) > 1:
            msg = f"{path}: found {count} `__version__ =` lines, expected 1"
            raise click.ClickException(msg)
        else:
            yield path, replace(sources[path], filename=path)


def build_bumped(
    project: Project, version: str, today: date, sources: FileContents
) -> FileContents:
    r"""
    Builds the content a bump changes.

    Args:
        project: The project.
        version: The new version.
        today: The release date.
        sources: pyproject.toml, the version files, and the changelog; each mapped to
            their source.

    Returns:
        pyproject.toml, the version files, and the changelog; each mapped to their
        bumped text.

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
        >>> bumped = build_bumped(project, "1.1.0", date(2026, 12, 18), sources)
        >>> for path, text in bumped.items():
        ...     line = next(line for line in text.splitlines() if "1.1.0" in line)
        ...     print(f"{path}: {line}")
        pyproject.toml: version = "1.1.0"
        pkg/__init__.py: __version__ = "1.1.0"
        CHANGES.rst: v1.1.0 (2026-12-18)
    """
    old = project.version

    if Version(version) <= _parse_version(old):
        msg = f"{version} isn't newer than the current version {old}"
        raise click.ClickException(msg)

    pyproject, changelog = project.pyproject, project.changelog_path
    source = sources[pyproject]
    patched = _replace_table_version(source, "project", old, version, pyproject.name)
    original = tomllib.loads(source)
    _project = cast("dict[str, object]", original.get("project", {}))
    expected = {**original, "project": {**_project, "version": version}}

    if tomllib.loads(patched) != expected:
        # a version line inside a multiline string looks like [project]'s
        msg = f"{pyproject.name}: the bump changed more than [project].version"
        raise click.ClickException(msg)

    paths = dict(_gen_paths(sources, *project.version_paths, old=old, new=version))
    release_date = add_release_date(sources[changelog], version, today)
    return {pyproject: patched, **paths, changelog: release_date}


def _read_version_files(project: Project) -> FileContents:
    """Reads the files a bump changes."""
    paths = (project.pyproject, *project.version_paths, project.changelog_path)
    return {path: read_path(path, translate_newlines=False) for path in paths}


def bump(
    project: Project,
    version: str,
    *,
    dry_run: bool,
    today: date,
    report: Callable[[str], None],
) -> None:
    """
    Sets the project's version and changelog heading date, and relocks.

    Args:
        project: The project.
        version: The new version.

    Keyword Args:
        dry_run: Whether to only report the changes.
        today: The release date.
        report: Shows a progress line.

    Raises:
        ClickException: When ``version`` isn't newer than the current version, a file is
            missing, a version line isn't found exactly once, or ``uv lock`` fails
            (after restoring the files).

        OSError: When a file can't be written (after restoring the files).
    """
    # build every file before writing any, so a failure leaves no file half-bumped
    sources = _read_version_files(project)
    bumped = build_bumped(project, version, today, sources)

    if dry_run:
        for path in bumped:
            report(f"Would set {version} in {path.relative_to(project.root)}")

        report("Would run: uv lock")
    else:
        try:
            write_files(bumped, translate_newlines=False)

            # uv lock must use the project's own environment, not whichever is active
            check_run("uv", "lock", env=strip_venv(os.environ), cwd=project.root)
        except (OSError, click.ClickException):
            write_files(sources, translate_newlines=False)
            raise

        report(f"Bumped {project.name} from {project.version} to {version}")
        report("Review and commit these changes, then run `manage release`")


class Checkout(NamedTuple):
    """
    The part of the checkout the tag checks read.

    Attributes:
        status: ``git status --porcelain`` output (empty for a clean tree).
        branch: The current branch.
        heads: The HEAD and upstream commits (``None`` when either can't be resolved).
        tagged: Whether the release tag already exists.
        version_sources: Each version file mapped to its source text.
        changelog_source: The changelog source text.
    """

    status: str
    branch: str
    heads: tuple[str, str] | None
    tagged: bool
    version_sources: FileContents
    changelog_source: str


def load_checkout(project: Project) -> Checkout:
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
    status = check_capture("git", "status", "--porcelain", cwd=root)
    branch = check_capture("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=root)
    main = f"refs/heads/{MAIN_BRANCH}"

    try:
        # the remote's own head, since the local origin/master can be stale
        head = capture("git", "rev-parse", "HEAD", cwd=root).strip()
        listing = capture("git", "ls-remote", REMOTE, main, cwd=root)
    except CalledProcessError:
        heads = None
    else:
        heads = (head, remote[0]) if (remote := listing.split()[:1]) else None

    tagged = check_capture("git", "tag", "--list", f"v{project.version}", cwd=root)

    return Checkout(
        status=status,
        branch=branch,
        heads=heads,
        tagged=bool(tagged),
        version_sources={path: read_path(path) for path in project.version_paths},
        changelog_source=read_path(project.changelog_path),
    )


def gen_tag_problems(project: Project, checkout: Checkout) -> Iterator[str]:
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
        >>> checkout = Checkout("", "dev", ("abc", "abc"), False, init, changes)
        >>> list(gen_tag_problems(project, checkout))
        ['the branch is dev, not master']
    """
    version = project.version
    tag, upstream = f"v{version}", f"{REMOTE}/{MAIN_BRANCH}"

    if checkout.status:
        yield "the working tree has uncommitted changes"

    if checkout.branch != MAIN_BRANCH:
        yield f"the branch is {checkout.branch}, not {MAIN_BRANCH}"

    if checkout.heads is None:
        yield f"{upstream} can't be resolved"
    elif checkout.heads[0] != checkout.heads[1]:
        yield f"HEAD isn't {upstream}"

    if checkout.tagged:
        yield f"{tag} is already tagged"

    version_re = _get_version_line_re("__version__", version)

    for path, source in checkout.version_sources.items():
        name = path.relative_to(project.root).as_posix()

        if (count := _count_version_assignments(source)) > 1:
            yield f"{name} sets __version__ {count} times, expected 1"
        elif not version_re.search(source):
            yield f"{name} doesn't set __version__ to {version!r}"

    release = get_release(checkout.changelog_source, version)

    try:
        _ = date.fromisoformat(release.date if release else "")
    except ValueError:
        yield f"{project.changelog} has no dated heading for {tag}"


class TagAction(Enum):
    """Dist tagging actions."""

    SIGN = "sign"
    RUN = "run"
    WAIT = "wait"
    COMPARE = "compare"


class TagStep(NamedTuple):
    """
    A dist tagging step.

    Attributes:
        action: What the step does.
        args: The command a ``SIGN`` or ``RUN`` step runs (empty for the others).
    """

    action: TagAction
    args: tuple[str, ...] = ()


def get_upload_args(tag: str, *signatures: str) -> tuple[str, ...]:
    """
    Gets the command that uploads the signatures to the GitHub release.

    Args:
        tag: The release tag.
        signatures: The signature files.

    Returns:
        The command.

    Examples:
        >>> get_upload_args("v1.0.0", "dist/a.whl.asc")
        ('gh', 'release', 'upload', 'v1.0.0', 'dist/a.whl.asc')
    """
    return ("gh", "release", "upload", tag, *signatures)


def gen_tag_steps(
    project: Project,
    tag: str,
    *dists: StrPath,
    signatures: Iterable[str] | None = None,
) -> Iterator[TagStep]:
    """
    Plans the steps for tagging a release's built dists.

    Args:
        project: The project.
        tag: The release tag.
        dists: The built dists.

    Keyword Args:
        signatures: The dists' signature files.

    Yields:
        Ordered tag steps.

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> [step.action.value for step in gen_tag_steps(project, "v1.0.0")]
        ['run', 'run', 'wait', 'compare', 'run']
    """
    for dist in map(str, dists):
        yield TagStep(TagAction.SIGN, ("gpg", "--detach-sign", "-a", dist))

    message = f"{project.name} {tag}"
    yield TagStep(TagAction.RUN, ("git", "tag", "-s", tag, "-m", message))

    # CI builds once, then publishes that build to PyPI and the GitHub release
    yield TagStep(TagAction.RUN, ("git", "push", REMOTE, tag))
    yield TagStep(TagAction.WAIT)

    # Only apply signatures if the local dists match CI's
    yield TagStep(TagAction.COMPARE)
    sigs: Iterable[str] = () if signatures is None else signatures
    yield TagStep(TagAction.RUN, get_upload_args(tag, *sigs))


def _gen_quoted_args(*args: str) -> Iterable[str]:
    """Quote command args for display."""
    placeholders = {DIST_PLACEHOLDER, SIGNATURE_PLACEHOLDER}

    for arg in args:
        yield arg if arg in placeholders else shlex.quote(arg)


def describe_tag_step(step: TagStep, tag: str) -> str:
    """
    Describes a tag step the way a dry run echoes it.

    Args:
        step: The tag step.
        tag: The release tag.

    Returns:
        The description.

    Examples:
        >>> step = TagStep(TagAction.RUN, ("git", "push", "origin", "v1"))
        >>> describe_tag_step(step, "v1")
        'run: git push origin v1'
    """
    joined = " ".join(_gen_quoted_args(*step.args))

    match step.action:
        case TagAction.SIGN:
            description = f"sign each with: {joined}"
        case TagAction.RUN:
            description = f"run: {joined}"
        case TagAction.WAIT:
            minutes = WAIT_SECONDS // 60
            description = f"wait up to {minutes} minutes for the GitHub release {tag}"
        case _:  # TagAction.COMPARE
            compare = "compare their sha256 with the local ones"
            description = f"download the release's dists and {compare}"

    return description


def gen_tag_step_descriptions(project: Project, tag: str) -> Iterator[str]:
    """
    Describes the steps needed to tag a release.

    Args:
        project: The project.
        tag: The release tag.

    Yields:
        Tag step descriptions.

    Examples:
        >>> project = Project(Path(), Path("pyproject.toml"), "pkg", "pkg", "1.0.0")
        >>> for description in gen_tag_step_descriptions(project, "v1.0.0"):
        ...     print(description)
        build the wheel and sdist into dist/
        sign each with: gpg --detach-sign -a dist/<dist>
        run: git tag -s v1.0.0 -m 'pkg v1.0.0'
        run: git push origin v1.0.0
        wait up to 15 minutes for the GitHub release v1.0.0
        download the release's dists and compare their sha256 with the local ones
        run: gh release upload v1.0.0 dist/*.asc
    """
    yield f"build the wheel and sdist into {DIST_FOLDER}/"
    args = (project, tag, DIST_PLACEHOLDER)
    steps = gen_tag_steps(*args, signatures=[SIGNATURE_PLACEHOLDER])
    yield from map(describe_tag_step, steps, repeat(tag))


class ReleaseStatus(StrEnum):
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


class GhAsset(msgspec.Struct, frozen=True):
    """
    The part of a ``gh release view`` asset the release wait reads.

    Attributes:
        name: The asset's file name.
    """

    name: str


class GhRelease(msgspec.Struct, frozen=True, rename={"is_draft": "isDraft"}):
    """
    The part of ``gh release view --json`` output the release wait reads.

    Attributes:
        is_draft: Whether the release is a draft (gh's ``isDraft``).
        assets: The release's attached files.
    """

    is_draft: bool
    assets: list[GhAsset]


def parse_gh_release(source: str) -> GhRelease:
    """
    Parses ``gh release view --json isDraft,assets`` output.

    Args:
        source: gh's JSON output.

    Returns:
        The release.

    Raises:
        ClickException: When the output isn't shaped like a gh release.

    Examples:
        >>> parse_gh_release('{"isDraft": false, "assets": [{"name": "a.whl"}]}')
        GhRelease(is_draft=False, assets=[GhAsset(name='a.whl')])
    """
    try:
        return msgspec.json.decode(source, type=GhRelease)
    except msgspec.DecodeError as error:
        msg = f"gh sent a malformed release view: {error}"
        raise click.ClickException(msg) from error


def get_release_status(release: GhRelease | None, *names: str) -> ReleaseStatus:
    """
    Gets ``release``'s publish status for ``names``.

    Args:
        release: The release.
        names: Dist file names the release must have.

    Returns:
        The release's status.

    Examples:
        >>> release = GhRelease(is_draft=False, assets=[GhAsset("a.whl")])
        >>> get_release_status(release, "a.whl").name
        'READY'
        >>> get_release_status(release, "a.whl", "a.tar.gz").name
        'INCOMPLETE'
    """
    if release is None:
        status = ReleaseStatus.MISSING
    elif release.is_draft:
        status = ReleaseStatus.DRAFT
    elif not set(names).issubset(asset.name for asset in release.assets):
        status = ReleaseStatus.INCOMPLETE
    else:
        status = ReleaseStatus.READY

    return status


def get_gh_release(tag: str, cwd: Path) -> GhRelease | None:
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
    release: GhRelease | None = None

    try:
        source = capture(*args, cwd=cwd)
    except CalledProcessError as exc:
        output = cast("object", exc.stderr)
        stderr = output.strip() if isinstance(output, str) else ""

        if GH_NOT_FOUND not in stderr:
            msg = f"Can't check the GitHub release {tag}: {stderr or exc}"
            raise click.ClickException(msg) from exc
    else:
        release = parse_gh_release(source)

    return release


def wait_for_release(
    tag: str, *names: str, cwd: Path, report: Callable[[str], None]
) -> ReleaseStatus:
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
    deadline = monotonic() + WAIT_SECONDS

    # On each poll CI creates, publishes, and fills the release
    while (
        status := get_release_status(get_gh_release(tag, cwd), *names)
    ) is not ReleaseStatus.READY:
        if monotonic() >= deadline:
            break

        report(f"Waiting: the GitHub release {tag} {status}...")
        sleep(POLL_SECONDS)

    return status


def _get_sha256(path: Path) -> str:
    """Gets a file's sha256 hex digest."""
    return hashlib.sha256(read_path(path, binary=True)).hexdigest()


def _download_dists(tag: str, *names: str, folder: Path, cwd: Path) -> Iterator[Path]:
    """Downloads the release's ``names`` into ``folder``."""
    patterns = chain.from_iterable(("--pattern", name) for name in names)
    args = ("gh", "release", "download", tag, "--dir", folder)
    check_run(*args, *patterns, cwd=cwd)
    return filter(Path.is_file, map(folder.joinpath, names))


def gen_mismatches(
    local: Mapping[str, str], remote: Mapping[str, str]
) -> Iterator[str]:
    """
    Compares the local dists' sha256 hashes with the release's.

    Args:
        local: Each local dist file name mapped to its sha256 hash.
        remote: Each remote dist file name mapped to its sha256 hash.

    Yields:
        Mismatch descriptions, in ``local`` order.

    Examples:
        >>> next(gen_mismatches({"a.whl": "1", "a.tar.gz": "2"}, {"a.whl": "1"}))
        'a.tar.gz: not in the release.'
    """
    for name, local_hash in local.items():
        if (remote_hash := remote.get(name)) is None:
            yield f"{name}: not in the release."
        elif local_hash != remote_hash:
            yield f"{name}: hash mismatch. local={local_hash} vs release={remote_hash}."


def _run_tag_plan(
    tag: str,
    *dists: Path,
    project: Project,
    report: Callable[[str], None],
) -> None:
    """Runs the post build steps: sign, tag, push, wait, compare, upload."""
    root, names = project.root, [dist.name for dist in dists]
    signatures = [f"{dist}.asc" for dist in dists]

    # hash what gets signed so dists replaced after signing can't match the release
    local = {dist.name: _get_sha256(dist) for dist in dists}

    for step in gen_tag_steps(project, tag, *dists, signatures=signatures):
        if step.action in {TagAction.SIGN, TagAction.RUN}:
            check_run(*step.args, cwd=root)
        elif step.action is TagAction.WAIT:
            status = wait_for_release(tag, *names, cwd=root, report=report)

            if status is not ReleaseStatus.READY:
                upload_cmd = shlex.join(get_upload_args(tag, *signatures))
                wait = f"Timed out waiting for the GitHub release {tag}, which {status}"
                check = f"check its dists' sha256 match those in {DIST_FOLDER}/"
                msg = f"{wait}. Once it exists, {check}, then run:\n{upload_cmd}"
                raise click.ClickException(msg)
        else:
            with tempfile.TemporaryDirectory() as folder:
                remotes = _download_dists(tag, *names, folder=Path(folder), cwd=root)
                remote = {path.name: _get_sha256(path) for path in remotes}

            if mismatches := "\n".join(gen_mismatches(local, remote)):
                differ = f"The {tag} release's dists differ from the signed ones"
                msg = f"{differ} (no signatures uploaded):\n{mismatches}"
                raise click.ClickException(msg)


def tag_release(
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
    problems = gen_tag_problems(project, load_checkout(project))

    if problem_description := "\n- ".join(problems):
        msg = f"Can't release {tag}:\n- {problem_description}"
        raise click.ClickException(msg)

    if dry_run:
        for description in gen_tag_step_descriptions(project, tag):
            report(f"Would {description}")
    else:
        dists = build_checked_dists(project, project.root / DIST_FOLDER)
        _run_tag_plan(tag, *dists, project=project, report=report)
        report(f"Released {tag}")


def _gen_github_tags(cwd: Path, *, releases: bool = False) -> Iterator[str]:
    """Lists the repo's GitHub tags, or its GitHub release tags."""
    param, field = ("releases", "tag_name") if releases else ("tags", "name")

    # gh fills in {owner} and {repo} from the checkout's remote
    url = f"repos/{{owner}}/{{repo}}/{param}?per_page=100"
    args = ("gh", "api", "--paginate", "--jq")
    yield from check_capture(*args, f".[].{field}", url, cwd=cwd).split()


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
    elif bump_type := BUMP_TYPES.get(target):
        version = bump_version(project.version, bump_type)
    else:
        version = parse_version(target)

    if version is not None:
        bump(project, version, dry_run=dry_run, today=get_today(), report=click.echo)


@click.command(name="release")
@click.option(
    "-d", "--dry-run", is_flag=True, help="Run the checks and echo each step only."
)
def _release_command(*, dry_run: bool) -> None:
    """
    Tags, signs, and pushes the current version's release.

    Needs a clean, pushed master whose changelog dates the version.
    """
    tag_release(load_project(), dry_run=dry_run, report=click.echo)


@click.command(name="release-notes")
@click.argument("version", required=False)
def _release_notes_command(*, version: str | None) -> None:
    """Echoes a version's changelog section as Markdown (default: the current)."""
    project = load_project()
    wanted = parse_version(version) if version else project.version
    source = read_path(project.changelog_path)

    if (release := get_release(source, wanted)) is None:
        msg = f"{project.changelog} has no section for v{wanted}"
        raise click.ClickException(msg)

    click.echo(to_markdown(release.body))


@click.command(name="missing")
def _missing_command() -> None:
    """Lists the repo's release tags missing a GitHub release or PyPI upload."""
    project = load_project()
    tags = _gen_github_tags(project.root)
    release_tags = _gen_github_tags(project.root, releases=True)
    missing_tags = partial(gen_missing_tags, *tags)
    versions = (f"v{release}" for release in fetch_releases(project.name))

    for target, target_tags in [("github", release_tags), ("pypi", versions)]:
        click.echo(f"{target}:")

        for tag in missing_tags(published=target_tags):
            click.echo(f"  {tag}")


BUMP_COMMAND = _bump_command
RELEASE_COMMAND = _release_command
RELEASE_NOTES_COMMAND = _release_notes_command
MISSING_COMMAND = _missing_command
