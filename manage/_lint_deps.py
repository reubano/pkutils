"""
Checks the lock, declared dependencies, and pre-commit hook pins.

``uv lock --check`` holds ``uv.lock`` to ``pyproject.toml``, deptry holds the imports
to the declared dependencies, and the hook pin check holds each pre-commit
``additional_dependencies`` pin to the version ``uv.lock`` resolves. The hooks run
the same tool versions as ``manage lint`` and CI.
"""

import os
import re
import typing
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple, TypeAlias

import click
import msgspec
import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from ._files import read_bytes, read_path
from ._project import CheckResult, Project, decode
from ._run import StrPath, run, strip_venv

# each canonical distribution name mapped to the versions uv.lock resolves it to
LockedVersions: TypeAlias = Mapping[str, list[str]]

_DEPS_KEY = "additional_dependencies"

_PIN = re.compile(
    r"(?P<name>[A-Za-z0-9._-]+)[^;@]*?==\s*(?P<version>(?:=\s*)?[^\s,;)]+)"
)

_PIN_LIKE = re.compile(r"[A-Za-z0-9][^;@:/]*==")
_ANCHORS_AND_TAGS = r"(?:[&!]\S*\s+(?:#.*\n\s*)*)*"
_BLOCK_HEADER = r"(?:[|>].*\n)?"
_QUOTE_AND_BREAKS = r"""(?:['"\s]|\\\n)*"""
_YAML_SCALAR_LEAD = re.compile(f"{_ANCHORS_AND_TAGS}{_BLOCK_HEADER}{_QUOTE_AND_BREAKS}")
HOOK_CONFIG = ".pre-commit-config.yaml"
LOCKFILE = "uv.lock"


class _HookPin(NamedTuple):
    """
    A hook's ``additional_dependencies`` ``name==version`` entry.

    Attributes:
        lineno: The entry's 1-based line number.
        name: The distribution name as written.
        version: The pinned version.
        value: The whole requirement.
    """

    lineno: int
    name: str
    version: str
    value: str


class _DepsEntry(NamedTuple):
    """
    An ``additional_dependencies`` entry.

    Attributes:
        value: The parsed text (what pre-commit installs).
        start: Where ``value`` starts in the config, after an anchor, tag, or comment.
        end: Where ``value`` ends.
        lineno: ``start``'s 1-based line number.
    """

    value: str
    start: int
    end: int
    lineno: int


class _LockedPackage(msgspec.Struct):
    """
    The part of a ``uv.lock`` ``[[package]]`` entry the lock check reads.

    Attributes:
        name: The distribution name.
        version: The locked version (``None`` for a source tree such as the project).
    """

    name: str
    version: str | None = None


class _UvLock(msgspec.Struct):
    """
    The part of ``uv.lock`` the lock check reads.

    Attributes:
        package: The locked packages, in lock order.
    """

    package: list[_LockedPackage] = msgspec.field(default_factory=list)


def _parse_locked_versions(source: bytes, path: StrPath = LOCKFILE) -> LockedVersions:
    r"""
    Decodes every version a ``uv.lock`` resolves, by canonical distribution name.

    Accepts packages locked at several versions, one per Python marker range.

    Args:
        source: The ``uv.lock`` contents.

    Keyword Args:
        path: The lock's path for error messages (default: ``uv.lock``).

    Returns:
        Each canonical name mapped to its locked versions, in lock order.

    Raises:
        ClickException: When the lock's ``[[package]]`` entries are malformed.

    Examples:
        >>> lock = b'[[package]]\nname = "Ruff"\nversion = "0.17.7"\n'
        >>> _parse_locked_versions(lock)['ruff']
        ['0.17.7']
    """
    context = f"{path} has a malformed [[package]] table"
    lock = decode(source, _UvLock, context=context, toml=True)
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
        lockfile: The ``uv.lock`` path.

    Returns:
        Each canonical name mapped to its locked versions (none when there's no lock
        yet).

    Raises:
        ClickException: When the lock's ``[[package]]`` entries are malformed.
    """
    locked: LockedVersions

    if lockfile.is_file():
        source = read_bytes(lockfile)
        locked = _parse_locked_versions(source, path=lockfile)
    else:
        locked = {}

    return locked


def _get_locked_version(locked: LockedVersions, name: str) -> str:
    """
    Gets the one version ``uv.lock`` resolves a distribution to.

    Args:
        locked: Each canonical name's locked versions (see ``_parse_locked_versions``).
        name: Any distribution name uv accepts.

    Returns:
        The locked version.

    Raises:
        ClickException: When the lock has no versioned package of that name, or locks it
            at more than one version.

    Examples:
        >>> _get_locked_version({"ruff": ["0.17.7"]}, "Ruff")
        '0.17.7'
    """
    if not (versions := locked.get(canonicalize_name(name), [])):
        msg = f"{name} is not in {LOCKFILE}"
        raise click.ClickException(msg)

    if len(versions) > 1:
        msg = f"{name} is locked at several versions ({', '.join(versions)})"
        raise click.ClickException(msg)

    return versions[0]


def _gen_deps_items(node: yaml.Node | None) -> Iterator[yaml.ScalarNode]:
    """Finds each ``additional_dependencies`` scalar items in ``node``."""
    if isinstance(node, yaml.MappingNode):
        for key, value in typing.cast("list[tuple[yaml.Node, yaml.Node]]", node.value):  # noqa: TID251
            if typing.cast("object", key.value) == _DEPS_KEY and isinstance(  # noqa: TID251
                value, yaml.SequenceNode
            ):
                items = typing.cast("list[yaml.Node]", value.value)  # noqa: TID251
                yield from (i for i in items if isinstance(i, yaml.ScalarNode))
            else:
                yield from _gen_deps_items(value)
    elif isinstance(node, yaml.SequenceNode):
        for item in typing.cast("list[yaml.Node]", node.value):  # noqa: TID251
            yield from _gen_deps_items(item)


def _gen_deps_entries(source: str) -> Iterator[_DepsEntry]:
    """
    Finds each ``additional_dependencies`` entry, in file order.

    Yields an entry that YAML aliases (``*name``) repeat only once.
    """
    try:
        root = (loader := yaml.SafeLoader(source)).get_single_node()
    except yaml.YAMLError as error:
        msg = f"{HOOK_CONFIG} isn't valid YAML: {error}"
        raise click.ClickException(msg) from error

    items = {item.start_mark.index: item for item in _gen_deps_items(root)}

    for index in sorted(items):
        item = items[index]
        end = item.end_mark.index
        start = next(_YAML_SCALAR_LEAD.finditer(source, index, end)).end()
        lineno = source.count("\n", 0, start) + 1
        value = str(loader.construct_scalar(item))
        yield _DepsEntry(value, start, end, lineno)


def _parse_requirement(value: str) -> Requirement | None:
    """Parses a requirement when ``value`` is one."""
    try:
        requirement = Requirement(value.strip())
    except InvalidRequirement:
        requirement = None

    return requirement


def _match_pin(value: str) -> re.Match[str] | None:
    """
    Matches a requirement's name and exact version.

    Args:
        value: An ``additional_dependencies`` entry's parsed text.

    Returns:
        The match, or ``None`` when ``value`` doesn't pin an exact version.

    Examples:
        >>> _match_pin("ruff==0.1")["version"]
        '0.1'
        >>> _match_pin("prettier@3.0.0")
    """
    return _PIN.match(value.strip()) if _parse_requirement(value) else None


def _is_contradictory(value: str) -> bool:
    """
    Checks whether a pin's other clauses rule out its own version.

    Args:
        value: An ``additional_dependencies`` entry's parsed text.

    Returns:
        Whether no version can satisfy the pin (never, when ``value`` isn't one).

    Examples:
        >>> _is_contradictory("ruff==2,<2")
        True
        >>> _is_contradictory("ruff==2,>1")
        False
    """
    requirement, match = _parse_requirement(value), _match_pin(value)

    return bool(
        requirement
        and match
        and not requirement.specifier.contains(match["version"], prereleases=True)
    )


def _gen_hook_pins(source: str) -> Iterator[_HookPin]:
    r"""
    Reads a pre-commit hook's ``additional_dependencies`` ``name==version`` pins.

    A pin may have extras (e.g., ``a[b]==1``). Its name is the bare distribution name.

    Args:
        source: The pre-commit configuration text.

    Yields:
        Hook pins, in file order.

    Raises:
        ClickException: When ``source`` isn't valid YAML.

    Examples:
        >>> config = "    additional_dependencies: [ruff==0.17.7, zizmor==1.33.1]\n"
        >>> [pin.name for pin in _gen_hook_pins(config)]
        ['ruff', 'zizmor']
        >>> list(_gen_hook_pins("    entry: ruff==0.1\n"))
        []
    """
    for entry in _gen_deps_entries(source):
        if match := _match_pin(entry.value):
            yield _HookPin(entry.lineno, match["name"], match["version"], match.string)


def _get_pin_change(value: str, locked: LockedVersions) -> tuple[str, str]:
    """
    Gets a pin's text through its version, before and after pinning it to the lock.

    Args:
        value: An ``additional_dependencies`` entry's parsed text.
        locked: Each canonical name's locked versions (see ``_parse_locked_versions``).

    Returns:
        The old and new text (both empty when ``value`` isn't a pin).

    Raises:
        ClickException: When the pinned tool isn't locked at exactly one version.

    Examples:
        >>> _get_pin_change("ruff==0.1,!=0.3", {"ruff": ["0.2"]})
        ('ruff==0.1', 'ruff==0.2')
    """
    if match := _match_pin(value):
        version = _get_locked_version(locked, match["name"])
        old = match.string[: match.end("version")]
        new = f"{match.string[: match.start('version')]}{version}"
    else:
        old = new = ""

    return old, new


def _gen_pinned_text(
    source: str, entries: Iterable[_DepsEntry], changes: Iterable[tuple[str, str]]
) -> Iterator[str]:
    """Generates ``source`` in pieces, with each old pin replaced by its new one."""
    end = 0

    for entry, (old, new) in zip(entries, changes, strict=True):
        yield source[end : entry.start]
        yield source[entry.start : entry.end].replace(old, new, 1)
        end = entry.end

    yield source[end:]


def build_pinned_config(source: str, locked: LockedVersions) -> str:
    r"""
    Converts each hook ``name==version`` pin to the version ``uv.lock`` resolves.

    Keeps every other character of ``source`` as is.

    Args:
        source: The pre-commit configuration text.
        locked: Each canonical name's locked versions (see ``_parse_locked_versions``).

    Returns:
        The configuration text with every pin set to its locked version.

    Raises:
        ClickException: When a pinned tool isn't locked at exactly one version,
            ``source`` isn't valid YAML, a stale pin is wrapped or escaped (replacing
            its text can't give the locked version), or a pin's other clauses rule that
            version out.

    Examples:
        >>> config = "    additional_dependencies: [ruff==0.1]\n"
        >>> build_pinned_config(config, {"ruff": ["0.17.7"]})
        '    additional_dependencies: [ruff==0.17.7]\n'
    """
    entries = tuple(_gen_deps_entries(source))
    changes = [_get_pin_change(entry.value, locked) for entry in entries]
    pinned = "".join(_gen_pinned_text(source, entries, changes))
    deps_entries = _gen_deps_entries(pinned)

    # pre-commit installs the parsed values, so check those rather than the text
    for entry, (old, new), after in zip(entries, changes, deps_entries, strict=True):
        if after.value != entry.value.replace(old, new, 1):
            msg = f"{HOOK_CONFIG}:{entry.lineno}: can't change {old} to {new}"
            msg += " (write the pin on one line, without escapes)"
            raise click.ClickException(msg)

        if _is_contradictory(after.value):
            msg = f"{HOOK_CONFIG}:{entry.lineno}: pinning to {LOCKFILE}'s version gives"
            msg += f" {after.value.strip()}, which contradicts itself"
            raise click.ClickException(msg)

    return pinned


def _gen_hook_pin_issues(
    locked: LockedVersions, config: StrPath, *pins: _HookPin
) -> Iterator[str]:
    r"""
    Flags pre-commit hook pins that differ from the version ``uv.lock`` resolves.

    Also flags a pin whose other clauses exclude that version.

    Args:
        locked: Each canonical name's locked versions (see ``_parse_locked_versions``).
        config: The hook config (named in each issue).
        pins: The hook config's pins (see ``_gen_hook_pins``).

    Yields:
        Issues (``path:line: message``).

    Examples:
        >>> pins = _gen_hook_pins("    additional_dependencies: [ruff==0.1]\n")
        >>> list(_gen_hook_pin_issues({"ruff": ["0.2"]}, "hooks.yaml", *pins))
        ['hooks.yaml:1: hook pins ruff==0.1 but uv.lock has 0.2']
    """
    for pin in pins:
        where = f"{config}:{pin.lineno}"

        try:
            version = _get_locked_version(locked, pin.name)
        except click.ClickException as error:
            pinned = f"{pin.name}=={pin.version}"
            yield f"{where}: hook pins {pinned} but {error.message}"
        else:
            if pin.version != version:
                msg = f"hook pins {pin.name}=={pin.version} but {LOCKFILE} has"
                yield f"{where}: {msg} {version}"
            elif _is_contradictory(pin.value):
                yield f"{where}: hook pins {pin.value}, which contradicts itself"


def _gen_invalid_pin_issues(source: str, config: StrPath) -> Iterator[str]:
    r"""
    Flags hook dependencies that look pinned but aren't valid requirements.

    Args:
        source: The pre-commit configuration text.
        config: The hook config (named in each issue).

    Yields:
        Issues (``path:line: message``).

    Examples:
        >>> source = "additional_dependencies: ['ruff==0.1 # old']\n"
        >>> next(_gen_invalid_pin_issues(source, "hooks.yaml"))
        "hooks.yaml:1: hook pins 'ruff==0.1 # old', which isn't a valid requirement"
    """
    for entry in _gen_deps_entries(source):
        text = entry.value.strip()

        if _PIN_LIKE.match(text) and not _parse_requirement(text):
            where = f"{config}:{entry.lineno}"
            yield f"{where}: hook pins {text!r}, which isn't a valid requirement"


def lint_deps(project: Project) -> CheckResult:
    """
    Checks ``project``'s lock, declared dependencies, and hook pins.

    Runs every check even when an earlier one fails.

    Args:
        project: The project to check.

    Returns:
        The hook pin issues; and ``failed`` when there are any, or when a tool fails.
    """
    env = strip_venv(os.environ)
    is_locked = run("uv", "lock", "--check", env=env, cwd=project.root)
    is_declared = run("deptry", ".", cwd=project.root)
    lockfile, config = project.root / LOCKFILE, project.root / HOOK_CONFIG
    source = read_path(config, missing_ok=True)
    pins = tuple(_gen_hook_pins(source))
    locked: LockedVersions = load_locked_versions(lockfile) if pins else {}
    pin_issues = _gen_hook_pin_issues(locked, config, *pins)
    issues = (*pin_issues, *_gen_invalid_pin_issues(source, config))
    return CheckResult(issues, bool(is_locked or is_declared or issues))
