"""Locates the project, reads its pyproject.toml, and holds the shared lint helpers."""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import date, datetime
from fnmatch import fnmatchcase
from itertools import repeat
from pathlib import Path
from typing import NamedTuple, TypeAlias, TypeVar

import click
import msgspec

from ._files import read_path
from ._run import StrPath

TextLint: TypeAlias = Callable[[str, str], Iterator[str]]

_T = TypeVar("_T")
_S = TypeVar("_S")

# msgspec's " - at `$.a.b[1]`" error suffix, captured without the "$."
_JSON_PATH = re.compile(r" - at `\$\.?([^`]*)`")
PYPROJECT_NAME = "pyproject.toml"
LINE_CHAR = r"[^\r\n]"
COMMENT = rf"(?:#{LINE_CHAR}*)?"
CHANGELOG_NAME = "CHANGES.rst"


class _Table(msgspec.Struct, kw_only=True, rename="kebab"):
    """A pyproject.toml table with kebab-case keys."""


class ProjectTable(_Table):
    """
    The part of ``[project]`` the manage commands read.

    Attributes:
        name: The distribution name.
        version: The version.
        requires_python: The supported Python versions.
        dependencies: The runtime requirements.
        optional_dependencies: Each extra's requirements.
    """

    name: str
    version: str
    requires_python: str | None = None
    dependencies: list[str] = msgspec.field(default_factory=list)
    optional_dependencies: dict[str, list[str]] = msgspec.field(default_factory=dict)


class GroupSettings(_Table):
    """
    The part of a ``[tool.uv.dependency-groups]`` entry the manage commands read.

    Attributes:
        requires_python: Python versions the group installs on (``None``: the
            project's).
    """

    requires_python: str | None = None


class UvSettings(_Table):
    """
    The part of ``[tool.uv]`` the manage commands read.

    Attributes:
        exclude_newer (duration, timestamp, or TOML date or datetime): The resolver's
            upload cutoff.

        dependency_groups: Each dependency group's settings.
    """

    # msgspec can't type a union of str with date or datetime, so the cutoff parser
    # narrows this itself
    exclude_newer: object = None
    dependency_groups: dict[str, GroupSettings] = msgspec.field(default_factory=dict)


class ReleaseSettings(_Table):
    """
    The ``[tool.pkutils.release]`` settings.

    Attributes:
        changelog: The changelog's path, relative to the project root.

        version_files: Other files that set the version (``__version__ = "X.Y.Z"``),
            as paths relative to the project root (default: the package's
            ``__init__.py``).
    """

    changelog: str = CHANGELOG_NAME
    version_files: tuple[str, ...] | None = None


class PkutilsSettings(_Table):
    """
    The part of ``[tool.pkutils]`` the manage commands read.

    Attributes:
        release: The ``[tool.pkutils.release]`` settings.
    """

    release: ReleaseSettings = msgspec.field(default_factory=ReleaseSettings)


class ToolTable(_Table):
    """
    The part of ``[tool]`` the manage commands read.

    Attributes:
        uv: The ``[tool.uv]`` settings.
        pkutils: The ``[tool.pkutils]`` settings.
    """

    uv: UvSettings = msgspec.field(default_factory=UvSettings)
    pkutils: PkutilsSettings = msgspec.field(default_factory=PkutilsSettings)


class BuildSystem(_Table):
    """
    The part of ``[build-system]`` the manage commands read.

    Attributes:
        requires: The build requirements.
    """

    requires: list[str] = msgspec.field(default_factory=list)


class PyProject(_Table):
    """
    The part of pyproject.toml the manage commands read.

    Attributes:
        project: The ``[project]`` table.
        dependency_groups: Each dependency group's requirement strings and
            ``{include-group = ...}`` tables.

        build_system: The ``[build-system]`` table.
        tool: The ``[tool]`` tables.
    """

    project: ProjectTable
    dependency_groups: dict[str, list[str | dict[str, str]]] = msgspec.field(
        default_factory=dict
    )
    build_system: BuildSystem = msgspec.field(default_factory=BuildSystem)
    tool: ToolTable = msgspec.field(default_factory=ToolTable)


class ProjectMeta(_Table):
    """
    The part of ``[project]`` every manage command reads.

    Attributes:
        name: The distribution name.
        version: The version.
    """

    name: str
    version: str


class _ToolMeta(_Table):
    """The part of ``[tool]`` every command reads."""

    pkutils: PkutilsSettings = msgspec.field(default_factory=PkutilsSettings)


class _PyProjectMeta(_Table):
    """The part of pyproject.toml every command reads."""

    project: ProjectMeta
    tool: _ToolMeta = msgspec.field(default_factory=_ToolMeta)


class Project(NamedTuple):
    """
    What the manage commands work on (as described by its pyproject.toml).

    Attributes:
        root: The folder holding pyproject.toml.
        pyproject: The pyproject.toml path.
        name: The distribution name.
        package: The import name.
        version: The version.

        version_files: Other files that set the version (``__version__ = "X.Y.Z"``),
            as paths relative to the project root (default: the package's
            ``__init__.py``).

        changelog: The changelog's path, relative to ``root``.
    """

    root: Path
    pyproject: Path
    name: str
    package: str
    version: str
    version_files: tuple[str, ...] | None = None
    changelog: str = CHANGELOG_NAME

    @property
    def version_paths(self) -> tuple[Path, ...]:
        """
        Gets the file paths besides pyproject.toml that hold ``__version__``.

        Examples:
            >>> project = Project(Path(), Path("pyproject.toml"), "a", "a", "1.0.0")
            >>> project.version_paths[0].as_posix()
            'a/__init__.py'
            >>> src = project._replace(version_files=("src/a/_version.py",))
            >>> src.version_paths[0].as_posix()
            'src/a/_version.py'
        """
        default = (Path(self.package, "__init__.py"),)
        names = default if self.version_files is None else self.version_files
        return tuple(map(self.root.joinpath, names))

    @property
    def changelog_path(self) -> Path:
        """
        Gets the changelog's path.

        Examples:
            >>> project = Project(Path(), Path("pyproject.toml"), "a", "a", "1.0.0")
            >>> project.changelog_path.as_posix()
            'CHANGES.rst'
        """
        return self.root / self.changelog


def align(pairs: Iterable[tuple[_T | None, _S | None]]) -> Iterator[_T | _S]:
    """
    Splits the pairs: their first items as they come, then their second items.

    Skips the ``None`` slots. A pair can carry either item or both.

    Args:
        pairs: The pairs to split.

    Yields:
        Each first item, then each second item, both in pair order.

    Examples:
        >>> list(align([("a", None), (None, 1), ("b", 2)]))
        ['a', 'b', 1, 2]
    """
    seconds: list[_S] = []

    for first, second in pairs:
        if first is not None:
            yield first

        if second is not None:
            seconds.append(second)

    yield from seconds


def describe_error(error: msgspec.DecodeError) -> str:
    """
    Describes a msgspec error with the TOML key path it failed at.

    Args:
        error: The decode or validation error.

    Returns:
        The message, with msgspec's JSON path rewritten as dotted TOML keys.

    Examples:
        >>> error = msgspec.ValidationError("Expected str - at `$.project.deps[1]`")
        >>> describe_error(error)
        'Expected str at project.deps[1]'
    """
    return _JSON_PATH.sub(r" at \1", str(error))


def _decode(source: str, kind: type[_T], filename: StrPath) -> _T:
    """
    Decodes TOML ``source`` as ``kind``.

    Raises:
        ClickException: When ``source`` isn't TOML or doesn't fit ``kind``.
    """
    try:
        return msgspec.toml.decode(source, type=kind)
    except msgspec.DecodeError as error:
        msg = f"{filename} is malformed: {describe_error(error)}"
        raise click.ClickException(msg) from error


def parse_pyproject(source: str, *, filename: StrPath = PYPROJECT_NAME) -> PyProject:
    r"""
    Parses the pyproject.toml tables the manage commands read.

    Args:
        source: The contents of pyproject.toml.

    Keyword Args:
        filename: The file name to report errors under.

    Returns:
        The tables.

    Raises:
        ClickException: When ``source`` isn't TOML or a table the manage commands
            read is malformed.

    Examples:
        >>> config = parse_pyproject('[project]\nname = "x"\nversion = "1.0"\n')
        >>> config.project.version
        '1.0'
        >>> config.tool.uv.dependency_groups
        {}
    """
    return _decode(source, PyProject, filename)


def load_config(project: Project) -> PyProject:
    """
    Loads every pyproject.toml table the manage commands read.

    Only the checks that read them call this. A malformed table fails those checks, not
    every command.

    Args:
        project: The project.

    Returns:
        The tables.

    Raises:
        ClickException: When pyproject.toml or a table the manage commands read is
            malformed.
    """
    text = read_path(project.pyproject)
    return parse_pyproject(text, filename=project.pyproject)


def get_table(document: Mapping[str, object], *keys: str) -> dict[str, object]:
    """
    Gets the TOML table found by following ``keys`` into ``document``.

    Args:
        document: The parsed TOML document (or any table in it).
        keys: The nested table names to follow.

    Returns:
        The table, or an empty dict when any key is absent.

    Raises:
        ClickException: When a value along the way isn't a TOML table.

    Examples:
        >>> get_table({"tool": {"uv": {"package": True}}}, "tool", "uv")
        {'package': True}
        >>> get_table({"tool": {}}, "tool", "uv")
        {}
    """
    table = dict(document)

    for depth, key in enumerate(keys, 1):
        try:
            table = msgspec.convert(table.get(key, {}), dict[str, object])
        except msgspec.ValidationError as error:
            dotted = ".".join(keys[:depth])
            msg = f"[{dotted}] must be a table"
            raise click.ClickException(msg) from error

    return table


def get_today() -> date:
    """Gets today's date in the local time zone."""
    return datetime.now().astimezone().date()


def load_project(start: Path | None = None) -> Project:
    """
    Loads the project whose pyproject.toml is nearest at or above ``start``.

    Keyword Args:
        start: The folder to search up from (default: the current directory).

    Returns:
        The project.

    Raises:
        ClickException: When no pyproject.toml is found, it isn't TOML, its
            ``[project]`` table lacks a string ``name`` or ``version``, or its
            ``[tool.pkutils.release]`` table is malformed.
    """
    here = (start or Path.cwd()).resolve()
    found = (folder / PYPROJECT_NAME for folder in (here, *here.parents))

    if (pyproject := next(filter(Path.is_file, found), None)) is None:
        msg = f"No {PYPROJECT_NAME} found at or above {here}"
        raise click.ClickException(msg)

    config = _decode(read_path(pyproject), _PyProjectMeta, pyproject)
    meta, release = config.project, config.tool.pkutils.release

    return Project(
        root=pyproject.parent,
        pyproject=pyproject,
        name=meta.name,
        package=meta.name.replace("-", "_"),
        version=meta.version,
        version_files=release.version_files,
        changelog=release.changelog,
    )


def filter_names(names: Iterable[str], *patterns: str) -> Iterator[str]:
    """
    Keeps the file paths that match any of the glob ``patterns``.

    A ``*`` also matches ``/``, as in a git pathspec.

    Args:
        names: The file paths.
        patterns: The glob patterns (e.g., ``*.rst``).

    Yields:
        Each matching path, in order.

    Examples:
        >>> list(filter_names(["a.rst", "docs/b.rst", "c.py"], "*.rst"))
        ['a.rst', 'docs/b.rst']
    """
    for name in names:
        if any(map(fnmatchcase, repeat(name), patterns)):
            yield name


class CheckResult(NamedTuple):
    """
    What a check found.

    Attributes:
        lines: The issues and warnings to show.
        failed: Whether the check failed.
    """

    lines: tuple[str, ...] = ()
    failed: bool = False


def lint_files(lint: TextLint, *where: Path, root: Path | None = None) -> list[str]:
    """
    Gets the issues ``lint`` finds in ``where``.

    Args:
        lint: Gets a file's issues from its text and the name to report them under.
        where: The files to check.

    Keyword Args:
        root: The folder relative ``where`` entries are in, and the one files under it
            are reported relative to (default: the current folder).

    Returns:
        The issues.
    """
    issues: list[str] = []

    for path in where:
        if root is None:
            full, path_name = path, str(path)
        elif (full := root / path).is_relative_to(root):
            path_name = str(full.relative_to(root))
        else:
            path_name = str(path)

        issues.extend(lint(read_path(full), path_name))

    return issues
