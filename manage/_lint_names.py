"""Checks public names against their use, and the names given to exceptions."""

import ast
from collections import defaultdict
from collections.abc import Iterator, Mapping
from functools import partial
from itertools import chain
from pathlib import Path

from ._docstyle import PY_PATTERNS
from ._files import read_path
from ._project import Project, gen_lint_paths, lint_files, parse_module

_PACKAGES = ("manage",)
_EXCEPTION_NAMES = frozenset({"error", "failure", "cause"})


def _is_dunder(name: str) -> bool:
    """Checks whether ``name`` is a dunder name like ``__all__``."""
    return name.startswith("__") and name.endswith("__")


def _gen_defined(tree: ast.Module) -> Iterator[tuple[str, int]]:
    """Generates the names a module defines at the top level, with their lines."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.name, node.lineno
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    yield target.id, node.lineno
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            yield node.target.id, node.lineno


def _get_sibling(node: ast.ImportFrom, package: str) -> str | None:
    """Gets the sibling module a ``from`` import reads, if any."""
    module = node.module or ""

    if node.level == 1:
        sibling = module or None
    elif module.startswith(f"{package}."):
        sibling = module.removeprefix(f"{package}.")
    else:
        sibling = None

    return sibling


def _gen_module_aliases(tree: ast.Module, package: str) -> Iterator[tuple[str, str]]:
    """
    Generates each sibling module a module imports whole, as ``(alias, module)``.

    An ``import package.module`` without ``as`` gives the dotted ``package.module``.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (
            (node.level == 1 and not node.module)
            or (node.level == 0 and node.module == package)
        ):
            yield from (
                (alias.asname or alias.name, alias.name) for alias in node.names
            )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(f"{package}."):
                    prefixless = alias.name.removeprefix(f"{package}.")
                    yield (alias.asname or alias.name, prefixless)


def _get_dotted(node: ast.expr) -> str | None:
    """Gets a ``name.attr`` chain's dotted text."""
    if isinstance(node, ast.Name):
        dotted = node.id
    elif isinstance(node, ast.Attribute) and (base := _get_dotted(node.value)):
        dotted = f"{base}.{node.attr}"
    else:
        dotted = None

    return dotted


def _gen_used_names(tree: ast.Module, package: str) -> Iterator[tuple[str, str, int]]:
    r"""
    Generates the sibling module names a module uses.

    Counts ``from .module import name`` imports (relative or absolute) and
    ``module.name`` lookups on a sibling module imported whole (``from . import
    module``, ``from package import module``, or ``import package.module``, with or
    without ``as``). Ignores ``*`` imports (see ``_gen_star_siblings``).

    Args:
        tree: The module's syntax tree.
        package: The module's package.

    Yields:
        Uses as ``(sibling module, name, line)``.

    Examples:
        >>> tree = ast.parse("from ._run import run\nfrom . import _files\n_files.x")
        >>> list(_gen_used_names(tree, "manage"))
        [('_run', 'run', 1), ('_files', 'x', 3)]
    """
    aliases = dict(_gen_module_aliases(tree, package))

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if (sibling := _get_sibling(node, package)) is not None:
                for alias in node.names:
                    if alias.name != "*":
                        yield sibling, alias.name, node.lineno
        elif isinstance(node, ast.Attribute) and (
            (owner := _get_dotted(node.value)) is not None and owner in aliases
        ):
            yield aliases[owner], node.attr, node.lineno


def _gen_star_siblings(trees: Mapping[str, ast.Module], package: str) -> Iterator[str]:
    """Generates each sibling module a module imports with ``*``."""
    for module, tree in trees.items():
        imports = (node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom))

        for node in imports:
            if any(alias.name == "*" for alias in node.names):
                sibling = _get_sibling(node, package)

                if sibling is not None and sibling != module:
                    yield sibling


def _gen_exported(tree: ast.Module) -> Iterator[str]:
    """Generates the names a package's ``__init__`` lists in ``__all__``."""
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            is_all = any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets)

            if is_all and isinstance(node.value, (ast.List, ast.Tuple)):
                for e in node.value.elts:
                    if isinstance(e, ast.Constant) and isinstance(e.value, str):
                        yield e.value


def _gen_sibling_uses(
    trees: Mapping[str, ast.Module], package: str
) -> Iterator[tuple[str, str, str, int]]:
    """Generates sibling name uses as ``(module, sibling, name, line)``."""
    for module, tree in trees.items():
        for sibling, name, line in _gen_used_names(tree, package):
            if sibling != module and sibling in trees:
                yield module, sibling, name, line


def _gen_naming_issues(
    trees: Mapping[str, ast.Module], package: str
) -> Iterator[tuple[str, int, str]]:
    r"""
    Checks a package's public and private top-level names against their use.

    A module's top-level name is public only when a sibling module uses it or the
    package's ``__init__`` lists it in ``__all__``. Modules may not use a sibling's
    private name. Ignores tests, ``__init__``'s own names, and a module's public names
    imported with ``*`` by a sibling.

    Args:
        trees: Each module's name (e.g., ``_run``) mapped to its syntax tree.
        package: The package the modules are in.

    Yields:
        Issues as ``(module, line, message)``.

    Examples:
        >>> trees = {"_a": ast.parse("def f(): ...\ndef g(): ..."),
        ...     "_b": ast.parse("from ._a import f")}
        >>> next(_gen_naming_issues(trees, "manage"))
        ('_a', 2, 'g is public, but only _a uses it')
    """
    init = trees.get("__init__")
    used: defaultdict[str, set[str]] = defaultdict(set)
    exported = frozenset(() if init is None else _gen_exported(init))
    starred = frozenset(_gen_star_siblings(trees, package))

    # collect module's uses before checking their names
    for module, sibling, name, line in _gen_sibling_uses(trees, package):
        used[sibling].add(name)

        if name.startswith("_") and not _is_dunder(name):
            yield module, line, f"uses {sibling}'s private {name}"

    for module, tree in trees.items():
        if not (module == "__init__" or module in starred):
            for name, line in _gen_defined(tree):
                public = not name.startswith("_")

                if public and name not in used[module] and name not in exported:
                    yield module, line, f"{name} is public, but only {module} uses it"


def _lint_packages(root: Path, folder: Path) -> Iterator[str]:
    """Checks ``folder``'s packages for naming issues."""
    paths = {path.stem: path for path in sorted(folder.glob("*.py"))}
    trees = {
        stem: parse_module(read_path(path), path.relative_to(root))
        for stem, path in paths.items()
    }

    for module, line, message in _gen_naming_issues(trees, folder.name):
        yield f"{paths[module].relative_to(root)}:{line}: {message}"


def _gen_exception_issues(source: str, path: str) -> Iterator[str]:
    r"""
    Flags ``except`` clauses that give the exception a nonstandard name.

    Args:
        source: The Python source.
        path: The path to report issues under.

    Yields:
        Issues (``path:line: message``).

    Raises:
        ClickException: On the first item, when ``source`` doesn't parse.

    Examples:
        >>> source = "try:\n    f()\nexcept OSError as exc:\n    g(exc)\n"
        >>> next(_gen_exception_issues(source, "a.py"))
        'a.py:3: names an exception exc, not error, failure, or cause'
    """
    for node in ast.walk(parse_module(source, path)):
        if (
            isinstance(node, ast.ExceptHandler)
            and (name := node.name)
            and name not in _EXCEPTION_NAMES
        ):
            message = f"names an exception {name}, not error, failure, or cause"
            yield f"{path}:{node.lineno}: {message}"


def lint_names(project: Project) -> list[str]:
    """
    Gets ``project``'s naming issues.

    Checks public names in the package and dev-task runner, and exception names in
    every Python file git sees.

    Args:
        project: The project to check.

    Returns:
        Public name issues, package by package, then exception name issues.

    Raises:
        ClickException: When a file doesn't parse.
    """
    names = (project.package, *_PACKAGES)
    folders = (project.root / name for name in dict.fromkeys(names))
    linter = partial(_lint_packages, project.root)
    issues = chain.from_iterable(map(linter, filter(Path.is_dir, folders)))
    paths = gen_lint_paths(PY_PATTERNS, root=project.root)
    return [*issues, *lint_files(_gen_exception_issues, *paths, root=project.root)]
