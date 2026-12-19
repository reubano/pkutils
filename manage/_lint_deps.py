"""
Checks the lock, declared dependencies, and pre-commit hook pins.

``uv lock --check`` holds ``uv.lock`` to ``pyproject.toml``, deptry holds the imports
to the declared dependencies, and the hook pin check holds each pre-commit
``additional_dependencies`` pin to the version ``uv.lock`` resolves. The hooks run
the same tool versions as ``manage lint`` and CI.
"""

import os
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple, TypeAlias

import click
import msgspec
from packaging.utils import canonicalize_name

from ._files import read_path
from ._project import CheckResult, Project, describe_error
from ._run import StrPath, run, strip_venv

# each canonical distribution name mapped to the versions uv.lock resolves it to
LockedVersions: TypeAlias = Mapping[str, list[str]]

_DEPS_KEY = re.compile(r"^(\s*(?:-\s+)?)additional_dependencies\s*:")
_BLOCK_ITEM = re.compile(r"^(\s*)-\s")

# a quoted scalar (skipped whole), or a comment's ``#`` (at line start or after a blank)
_QUOTED_OR_COMMENT = re.compile(r""""(?:[^"\\\n]|\\.)*"|'[^'\n]*'|(?<!\S)#""")

# where a pin starts: after a blank, ``[``, or ``,``; or after a quote that follows one
_PIN_START = r"""(?:(?<=[\s,\[])|(?<=[\s,\[]['"]))"""
_PIN = re.compile(
    rf"{_PIN_START}([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)==([^\s,;\]'\"#]+)"
)

HOOK_CONFIG = ".pre-commit-config.yaml"
LOCKFILE = "uv.lock"


class HookPin(NamedTuple):
    """
    A hook's ``additional_dependencies`` ``name==version`` entry.

    Attributes:
        lineno: The 1-based line number of the entry.
        name: The distribution name as written.
        version: The pinned version.
    """

    lineno: int
    name: str
    version: str


class LockedPackage(msgspec.Struct):
    """
    The part of a ``uv.lock`` ``[[package]]`` entry the lock check reads.

    Attributes:
        name: The distribution name.
        version: The locked version (``None`` for a source tree such as the project).
    """

    name: str
    version: str | None = None


class UvLock(msgspec.Struct):
    """
    The part of ``uv.lock`` the lock check reads.

    Attributes:
        package: The locked packages, in lock order.
    """

    package: list[LockedPackage] = msgspec.field(default_factory=list)


def parse_locked_versions(
    source: bytes, filename: StrPath = LOCKFILE
) -> LockedVersions:
    r"""
    Decodes every version a ``uv.lock`` resolves, by canonical distribution name.

    Accepts packages locked at several versions, one per Python marker range.

    Args:
        source: The ``uv.lock`` contents.

    Keyword Args:
        filename: The lock's name for error messages (default: ``uv.lock``).

    Returns:
        Each canonical name mapped to its locked versions, in lock order.

    Raises:
        ClickException: When the lock's ``[[package]]`` entries are malformed.

    Examples:
        >>> lock = b'[[package]]\nname = "Ruff"\nversion = "0.17.7"\n'
        >>> parse_locked_versions(lock)['ruff']
        ['0.17.7']
    """
    try:
        lock = msgspec.toml.decode(source, type=UvLock)
    except msgspec.DecodeError as error:
        msg = f"{filename} has a malformed [[package]] table: {describe_error(error)}"
        raise click.ClickException(msg) from error

    locked: defaultdict[str, list[str]] = defaultdict(list)

    for package in lock.package:
        # the project itself (and other source trees) may be locked without a version
        if package.version is not None:
            locked[canonicalize_name(package.name)].append(package.version)

    return locked


def load_locked_versions(lockfile: Path) -> LockedVersions:
    """
    Reads every version ``uv.lock`` resolves, by canonical distribution name.

    Args:
        lockfile: The ``uv.lock`` file.

    Returns:
        Each canonical name mapped to its locked versions (none when there's no lock
        yet).

    Raises:
        ClickException: When the lock's ``[[package]]`` entries are malformed.
    """
    locked: LockedVersions

    if lockfile.is_file():
        source = read_path(lockfile, binary=True)
        locked = parse_locked_versions(source, filename=lockfile)
    else:
        locked = {}

    return locked


def get_locked_version(locked: LockedVersions, name: str) -> str:
    """
    Gets the one version ``uv.lock`` resolves a distribution to.

    Args:
        locked: Each canonical name's locked versions (see ``parse_locked_versions``).
        name: Any distribution name uv accepts.

    Returns:
        The locked version.

    Raises:
        ClickException: When the lock has no versioned package of that name, or locks it
            at more than one version.

    Examples:
        >>> get_locked_version({"ruff": ["0.17.7"]}, "Ruff")
        '0.17.7'
    """
    if not (versions := locked.get(canonicalize_name(name), [])):
        msg = f"{name} is not in {LOCKFILE}"
        raise click.ClickException(msg)

    if len(versions) > 1:
        msg = f"{name} is locked at several versions ({', '.join(versions)})"
        raise click.ClickException(msg)

    return versions[0]


def _get_comment_start(line: str) -> int:
    """Finds where a YAML line's comment starts (its length when it has none)."""
    tokens = _QUOTED_OR_COMMENT.finditer(line)
    comments = (token.start() for token in tokens if token.group() == "#")
    return next(comments, len(line))


def _gen_pin_spans(source: str) -> Iterator[tuple[re.Match[str], int, int]]:
    """Finds each ``additional_dependencies`` pin match, line number, and offset."""
    block_indent: int | None = None
    in_flow = False
    lines = source.splitlines(keepends=True)
    offset = 0

    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        item = _BLOCK_ITEM.match(line)
        end = _get_comment_start(line)

        if in_flow:
            # a flow list that spans lines continues up to its closing bracket
            close = line.find("]", 0, end)
            in_flow = close < 0
            start, end = 0, end if in_flow else close
        elif key := _DEPS_KEY.match(line):
            rest = line[key.end() : end].strip()

            # with no value after the colon, the pins follow as a block list of "- pin"
            # lines indented at least as far as the key name
            block_indent = None if rest else len(key.group(1))
            in_flow = rest.startswith("[") and "]" not in rest
            start = key.end()
        elif block_indent is not None and item and len(item.group(1)) >= block_indent:
            start = item.end()
        elif block_indent is not None and (not stripped or stripped.startswith("#")):
            start = len(line)
        else:
            block_indent = None
            start = len(line)

        for match in _PIN.finditer(line, start, end):
            yield match, lineno, offset

        offset += len(line)


def gen_hook_pins(source: str) -> Iterator[HookPin]:
    r"""
    Reads a pre-commit hook's ``additional_dependencies`` ``name==version`` pins.

    Reads both flow lists (e.g., ``[a==1, b==2]``), which may span lines, and block
    lists (e.g., ``- a==1``) as plain text.

    Args:
        source: The pre-commit configuration text.

    Yields:
        Hook pins, in file order.

    Examples:
        >>> config = "    additional_dependencies: [ruff==0.17.7, zizmor==1.33.1]\n"
        >>> [pin.name for pin in gen_hook_pins(config)]
        ['ruff', 'zizmor']
        >>> list(gen_hook_pins("    entry: ruff==0.1\n"))
        []
    """
    for match, lineno, _ in _gen_pin_spans(source):
        yield HookPin(lineno, match.group(1), match.group(2))


def build_pinned_config(source: str, locked: LockedVersions) -> str:
    r"""
    Converts each hook ``name==version`` pin to the version ``uv.lock`` resolves.

    Keeps every other character of ``source`` as is.

    Args:
        source: The pre-commit configuration text.
        locked: Each canonical name's locked versions (see ``parse_locked_versions``).

    Returns:
        The configuration text with every pin set to its locked version.

    Raises:
        ClickException: When a pinned tool isn't locked at exactly one version.

    Examples:
        >>> config = "    additional_dependencies: [ruff==0.1]\n"
        >>> build_pinned_config(config, {"ruff": ["0.17.7"]})
        '    additional_dependencies: [ruff==0.17.7]\n'
    """

    def _gen_versions(source: str) -> Iterator[str]:
        """Generates ``get_version(name)`` versions from ``name==version`` pins."""
        end = 0

        for match, _, offset in _gen_pin_spans(source):
            yield source[end : offset + match.start(2)]
            yield get_locked_version(locked, match.group(1))
            end = offset + match.end(2)

        yield source[end:]

    return "".join(_gen_versions(source))


def gen_hook_pin_issues(
    locked: LockedVersions, config: StrPath, *pins: HookPin
) -> Iterator[str]:
    r"""
    Flags pre-commit hook pins that differ from the version ``uv.lock`` resolves.

    Args:
        locked: Each canonical name's locked versions (see ``parse_locked_versions``).
        config: The hook config (named in each issue).
        pins: The hook config's pins (see ``gen_hook_pins``).

    Yields:
        Issues (``path:line: message``).

    Examples:
        >>> pins = gen_hook_pins("    additional_dependencies: [ruff==0.1]\n")
        >>> list(gen_hook_pin_issues({"ruff": ["0.2"]}, "hooks.yaml", *pins))
        ['hooks.yaml:1: hook pins ruff==0.1 but uv.lock has 0.2']
    """
    for pin in pins:
        where = f"{config}:{pin.lineno}"

        try:
            version = get_locked_version(locked, pin.name)
        except click.ClickException as error:
            pinned = f"{pin.name}=={pin.version}"
            yield f"{where}: hook pins {pinned} but {error.message}"
        else:
            if pin.version != version:
                msg = f"hook pins {pin.name}=={pin.version} but {LOCKFILE} has"
                yield f"{where}: {msg} {version}"


def lint_deps(project: Project) -> CheckResult:
    """
    Checks ``project``'s lock, declared dependencies, and hook pins.

    Runs every check even when an earlier one fails.

    Args:
        project: The project to check.

    Returns:
        The hook pin issues and a failed flag (True when a tool failed or a pin is off).
    """
    env = strip_venv(os.environ)
    is_locked = run("uv", "lock", "--check", env=env, cwd=project.root)
    is_declared = run("deptry", ".", cwd=project.root)
    lockfile, config = project.root / LOCKFILE, project.root / HOOK_CONFIG
    pins = tuple(gen_hook_pins(read_path(config, missing_ok=True)))
    locked: LockedVersions = load_locked_versions(lockfile) if pins else {}
    issues = tuple(gen_hook_pin_issues(locked, config, *pins))
    return CheckResult(issues, bool(is_locked or is_declared or issues))
