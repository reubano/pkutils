"""Locates the project, reads its pyproject.toml, and holds the shared lint helpers."""

import ast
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
from ._run import StrPath, gen_git_paths

TomlTable: TypeAlias = Mapping[str, object]
_TextLint: TypeAlias = Callable[[str, str], Iterator[str]]

_T = TypeVar("_T")
_S = TypeVar("_S")

# msgspec's " - at `$.a.b[1]`" error suffix, captured without the "$."
_JSON_PATH = re.compile(r" - at `\$\.?([^`]*)`")
_BYTE_ORDER_MARK = "\ufeff"
_CHANGELOG_NAME = "CHANGES.rst"
PYPROJECT_NAME = "pyproject.toml"
LINE_CHAR = r"[^\r\n]"
COMMENT = rf"(?:#{LINE_CHAR}*)?"


class _Table(msgspec.Struct, kw_only=True, rename="kebab"):
    """A pyproject.toml table with kebab-case keys."""


class _ProjectTable(_Table):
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


class _GroupSettings(_Table):
    """
    The part of a ``[tool.uv.dependency-groups]`` entry the manage commands read.

    Attributes:
        requires_python: Python versions the group installs on (``None``: the
            project's).
    """

    requires_python: str | None = None


class _UvSettings(_Table):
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
    dependency_groups: dict[str, _GroupSettings] = msgspec.field(default_factory=dict)


class _ReleaseSettings(_Table):
    """
    The ``[tool.pkutils.release]`` settings.

    Attributes:
        changelog: The changelog's path, relative to the project root.

        version_files: Other files that set the version (``__version__ = "X.Y.Z"``),
            as paths relative to the project root (default: the package's
            ``__init__.py``).
    """

    changelog: str = _CHANGELOG_NAME
    version_files: tuple[str, ...] | None = None


class _PkutilsSettings(_Table):
    """
    The part of ``[tool.pkutils]`` the manage commands read.

    Attributes:
        release: The ``[tool.pkutils.release]`` settings.
    """

    release: _ReleaseSettings = msgspec.field(default_factory=_ReleaseSettings)


class _ToolTable(_Table):
    """
    The part of ``[tool]`` the manage commands read.

    Attributes:
        uv: The ``[tool.uv]`` settings.
        pkutils: The ``[tool.pkutils]`` settings.
    """

    uv: _UvSettings = msgspec.field(default_factory=_UvSettings)
    pkutils: _PkutilsSettings = msgspec.field(default_factory=_PkutilsSettings)


class _BuildSystem(_Table):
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

    project: _ProjectTable
    dependency_groups: dict[str, list[str | dict[str, str]]] = msgspec.field(
        default_factory=dict
    )
    build_system: _BuildSystem = msgspec.field(default_factory=_BuildSystem)
    tool: _ToolTable = msgspec.field(default_factory=_ToolTable)


class _ProjectMeta(_Table):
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

    pkutils: _PkutilsSettings = msgspec.field(default_factory=_PkutilsSettings)


class _PyProjectMeta(_Table):
    """The part of pyproject.toml every command reads."""

    project: _ProjectMeta
    tool: _ToolMeta = msgspec.field(default_factory=_ToolMeta)


class Project(NamedTuple):
    """
    What the manage commands work on (as described by its pyproject.toml).

    Attributes:
        root: The folder holding pyproject.toml.
        pyproject: Path to pyproject.toml.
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
    changelog: str = _CHANGELOG_NAME

    @property
    def version_paths(self) -> tuple[Path, ...]:
        """
        Gets the filepaths besides pyproject.toml that hold ``__version__``.

        Examples:
            >>> project = Project(Path(), Path("pyproject.toml"), "a", "a", "1.0.0")
            >>> project.version_paths[0].as_posix()
            'a/__init__.py'
            >>> src = project._replace(version_files=("src/a/_version.py",))
            >>> src.version_paths[0].as_posix()
            'src/a/_version.py'
        """
        default = (Path(self.package, "__init__.py"),)
        paths = default if self.version_files is None else self.version_files
        return tuple(map(self.root.joinpath, paths))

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


def _describe_error(error: msgspec.DecodeError) -> str:
    """
    Describes a msgspec error with the key path it failed at.

    Args:
        error: The decode or validation error.

    Returns:
        The message, with msgspec's JSON path rewritten as dotted TOML keys.

    Examples:
        >>> error = msgspec.ValidationError("Expected str - at `$.project.deps[1]`")
        >>> _describe_error(error)
        'Expected str at project.deps[1]'
    """
    return _JSON_PATH.sub(r" at \1", str(error))


def decode(
    source: str | bytes, kind: type[_T], *, context: str, toml: bool = False
) -> _T:
    """
    Decodes JSON (or TOML) ``source`` as ``kind``.

    Args:
        source: The JSON or TOML text.
        kind: The type to decode it as.

    Keyword Args:
        context: The start of the error message when ``source`` is malformed
            (e.g., ``x.toml is malformed``).

        toml: Whether to treat ``source`` as TOML instead of JSON.

    Returns:
        The decoded value.

    Raises:
        ClickException: When ``source`` doesn't parse or doesn't fit ``kind``.

    Examples:
        >>> decode('{"a": 1}', dict[str, int], context="a.json is malformed")
        {'a': 1}
    """
    try:
        if toml:
            value = msgspec.toml.decode(source, type=kind)
        else:
            value = msgspec.json.decode(source, type=kind)
    except msgspec.DecodeError as error:
        msg = f"{context}: {_describe_error(error)}"
        raise click.ClickException(msg) from error

    return value


def _parse_pyproject(source: str, *, path: StrPath = PYPROJECT_NAME) -> PyProject:
    r"""
    Parses the pyproject.toml tables the manage commands read.

    Args:
        source: The contents of pyproject.toml.

    Keyword Args:
        path: The path to report errors under.

    Returns:
        The tables.

    Raises:
        ClickException: When ``source`` isn't TOML or a table the manage commands
            read is malformed.

    Examples:
        >>> config = _parse_pyproject('[project]\nname = "x"\nversion = "1.0"\n')
        >>> config.project.version
        '1.0'
        >>> config.tool.uv.dependency_groups
        {}
    """
    return decode(source, PyProject, context=f"{path} is malformed", toml=True)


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
    return _parse_pyproject(text, path=project.pyproject)


def get_table(document: TomlTable, *keys: str) -> TomlTable:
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

    context = f"{pyproject} is malformed"
    config = decode(read_path(pyproject), _PyProjectMeta, context=context, toml=True)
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


def filter_paths(patterns: Iterable[str], *paths: str) -> Iterator[str]:
    """
    Keeps the filepaths that match any of the glob ``patterns``.

    A ``*`` also matches ``/``, as in a git pathspec.

    Args:
        patterns: The glob patterns (e.g., ``*.rst``).
        paths: The filepaths to filter.

    Yields:
        Each matching path, in order.

    Examples:
        >>> list(filter_paths(["*.rst"], "a.rst", "docs/b.rst", "c.py"))
        ['a.rst', 'docs/b.rst']
    """
    globs = tuple(patterns)

    for path in paths:
        if any(map(fnmatchcase, repeat(path), globs)):
            yield path


class CheckResult(NamedTuple):
    """
    What a check found.

    Attributes:
        lines: The issues and warnings to show.
        failed: Whether the check failed.
    """

    lines: tuple[str, ...] = ()
    failed: bool = False


def map_to(func: Callable[[_T], _S], items: Iterable[_T]) -> dict[_T, _S]:
    """
    Maps each item to what ``func`` returns for it.

    Args:
        func: Gets an item's value.
        items: The items, which become the keys.

    Returns:
        Each item mapped to ``func(item)``, in ``items`` order.

    Examples:
        >>> map_to(len, ["a", "bc"])
        {'a': 1, 'bc': 2}
    """
    return {item: func(item) for item in items}


def gen_lint_paths(
    patterns: Iterable[str], *where: StrPath, root: Path | None = None
) -> Iterator[Path]:
    """
    Expands ``where`` into the filepaths git sees that match ``patterns``.

    Folders expand to their tracked and untracked, unignored files.

    Args:
        patterns: The glob patterns of the files to keep (e.g., ``*.rst``).
        where: Paths to the files or folders to expand (default: ``root``).

    Keyword Args:
        root: The folder relative ``where`` entries are in, and the one to expand when
            ``where`` is empty (default: the current folder).

    Raises:
        ValueError: When neither ``root`` nor ``where`` is provided.

    Yields:
        Matching filepaths.

    Examples:
        >>> paths = gen_lint_paths(("*.rst",), Path("a.rst"), Path("b.py"))
        >>> str(next(paths))
        'a.rst'
    """
    if where:
        paths = map(Path, where)
    elif root is None:
        msg = "root or where must be provided"
        raise ValueError(msg)
    else:
        paths = (root,)

    base = Path() if root is None else root

    for path in paths:
        if (folder := base / path).is_dir():
            matches = filter_paths(patterns, *gen_git_paths(folder))
            yield from map(path.joinpath, matches)
        elif any(map(path.match, patterns)):
            yield path


def parse_module(source: str, path: StrPath) -> ast.Module:
    """
    Parses Python source, with or without a leading byte order mark.

    Args:
        source: The Python source.
        path: The path an error names.

    Returns:
        The syntax tree.

    Raises:
        ClickException: When ``source`` doesn't parse.
    """
    try:
        tree = ast.parse(source.removeprefix(_BYTE_ORDER_MARK))
    except SyntaxError as error:
        msg = f"{path}:{error.lineno}: doesn't parse: {error.msg}"
        raise click.ClickException(msg) from error

    return tree


def lint_files(lint: _TextLint, *paths: Path, root: Path | None = None) -> list[str]:
    """
    Gets the issues ``lint`` finds in ``paths``.

    Args:
        lint: Gets a file's issues from its text and the name to report them under.
        paths: The filepaths to check.

    Keyword Args:
        root: The folder relative ``paths`` entries are in, and the one files under it
            are reported relative to (default: the current folder).

    Returns:
        The issues.
    """
    issues: list[str] = []

    for path in paths:
        if root is None:
            full, path_name = path, str(path)
        elif (full := root / path).is_relative_to(root):
            path_name = str(full.relative_to(root))
        else:
            path_name = str(path)

        issues.extend(lint(read_path(full), path_name))

    return issues
