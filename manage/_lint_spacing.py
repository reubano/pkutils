"""Checks (and adds) the blank lines around code blocks."""

import ast
import re
from collections.abc import Iterator
from itertools import chain, pairwise

from ._docstyle import PY_PATTERNS
from ._files import read_path, write_files
from ._project import (
    CheckResult,
    Project,
    gen_lint_paths,
    lint_files,
    parse_module,
)
from ._run import StrPath

_BLOCKS = (ast.With, ast.AsyncWith, ast.While, ast.For, ast.AsyncFor, ast.If)
_COMMENT = "#"
_LINE_BREAK_CHARS = "\r\n"
_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def _is_docstring(statement: ast.stmt) -> bool:
    """Checks whether ``statement`` is a bare string."""
    value = statement.value if isinstance(statement, ast.Expr) else None
    return isinstance(value, ast.Constant) and isinstance(value.value, str)


def _needs_gap(before: ast.stmt, after: ast.stmt) -> bool:
    """Checks whether a blank line belongs between two consecutive statements."""
    has_block = isinstance(before, _BLOCKS) or isinstance(after, _BLOCKS)
    is_sibling = before.col_offset == after.col_offset
    return has_block and is_sibling and not _is_docstring(before)


def _split_lines(source: str) -> list[str]:
    r"""
    Splits ``source`` into lines as Python's parser counts them.

    ``str.splitlines`` also splits at characters the parser doesn't (e.g., ``\f``).

    Args:
        source: The Python source.

    Returns:
        The lines with their line ending.

    Examples:
        >>> _split_lines("a = 1\r\nb = 2\rc = '\f'\n")
        ['a = 1\r\n', 'b = 2\r', "c = '\x0c'\n"]
    """
    return _LINE_RE.findall(source)


def _find_gaps(source: str, path: StrPath) -> list[int]:
    r"""
    Finds where a ``with``, ``while``, ``for``, or ``if`` block needs a blank line.

    A block needs none where it starts or ends its body, or follows a docstring.

    Args:
        source: The Python source.
        path: The path an error names.

    Returns:
        The 1-based line numbers that need a blank line above, in order.

    Raises:
        ClickException: When ``source`` doesn't parse.

    Examples:
        >>> _find_gaps("a = 1\nif a:\n    b = 2\n\nc = 3\n", "a.py")
        [2]
    """
    tree = parse_module(source, path)
    lines = _split_lines(source)
    gaps: list[int] = []

    for node in ast.walk(tree):
        children = ast.iter_child_nodes(node)
        statements = (child for child in children if isinstance(child, ast.stmt))

        for before, after in pairwise(statements):
            end = before.end_lineno or before.lineno
            between = lines[end : after.lineno - 1]
            is_joined = all(line.lstrip().startswith(_COMMENT) for line in between)

            if is_joined and _needs_gap(before, after):
                gaps.append(end + 1)

    return sorted(gaps)


def _gen_gaps(source: str, *gaps: int) -> Iterator[str]:
    r"""
    Generates the source's lines with a blank line above each of the ``gaps``.

    A blank line ends the same way as the line above it (e.g., ``\r\n``).

    Args:
        source: The source.
        gaps: 1-based line numbers to insert blank lines above (see ``_find_gaps``).

    Yields:
        ``source`` with inserted blank lines.

    Examples:
        >>> "".join(_gen_gaps("a = 1\nif a:\n    b = 2\n", 2))
        'a = 1\n\nif a:\n    b = 2\n'
    """
    for i, (above, line) in enumerate(pairwise(chain([""], _split_lines(source))), 1):
        if i in gaps:
            yield above[len(above.rstrip(_LINE_BREAK_CHARS)) :]

        yield line


def _gen_spacing_issues(source: str, path: StrPath) -> Iterator[str]:
    r"""
    Flags ``source`` blocks that lack a blank line (either before or after).

    Args:
        source: The Python source.
        path: The path to report issues under.

    Yields:
        Issues (``path:line: message``), in line order.

    Examples:
        >>> next(_gen_spacing_issues("a = 1\nif a:\n    b = 2\n", "a.py"))
        'a.py:2: needs a blank line above (run `manage prettify`)'
    """
    for lineno in _find_gaps(source, path):
        yield f"{path}:{lineno}: needs a blank line above (run `manage prettify`)"


def lint_spacing(project: Project, *where: StrPath) -> CheckResult:
    """
    Checks that blank lines surround each Python file block.

    Args:
        project: The project whose Python files to check.
        where: Paths to the files or folders to check instead.

    Returns:
        The issues, and ``failed`` when there are any.
    """
    paths = gen_lint_paths(PY_PATTERNS, *where, root=project.root)
    issues = lint_files(_gen_spacing_issues, *paths, root=project.root)
    return CheckResult(tuple(issues), bool(issues))


def fix_spacing(project: Project, *where: StrPath) -> CheckResult:
    """
    Adds the blank lines ``lint_spacing`` asks for.

    Args:
        project: The project whose Python files to fix.
        where: Paths to the files or folders to fix instead.

    Returns:
        A line for each file changed.
    """
    lines: list[str] = []

    for path in gen_lint_paths(PY_PATTERNS, *where, root=project.root):
        full = project.root / path
        in_root = full.is_relative_to(project.root)
        name = full.relative_to(project.root) if in_root else path
        source = read_path(full, translate_newlines=False)

        if gaps := _find_gaps(source, name):
            joined = "".join(_gen_gaps(source, *gaps))
            write_files({full: joined}, translate_newlines=False)
            lines.append(f"{name}: added {len(gaps)} blank line(s)")

    return CheckResult(tuple(lines))
