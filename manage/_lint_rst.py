"""Checks that the reStructuredText docs render without docutils warnings."""

from collections.abc import Iterable, Iterator
from enum import IntEnum
from io import StringIO
from itertools import chain
from pathlib import Path

from docutils import nodes
from docutils.frontend import get_default_settings
from docutils.parsers.rst import Parser
from docutils.readers.standalone import Reader
from docutils.utils import new_document

from ._project import Project, filter_names, lint_files
from ._run import StrPath, list_files

RST_PATTERNS = ("*.rst",)


class Level(IntEnum):
    """The docutils system message levels, plus one above them that never halts."""

    DEBUG = 0
    INFO = 1
    WARNING = 2
    ERROR = 3
    SEVERE = 4
    NEVER = 5


def gen_render_issues(source: str, filename: StrPath) -> Iterator[str]:
    r"""
    Generates docutil warnings (or worse) from parsing and resolving ``source``.

    Args:
        source: The reStructuredText source.
        filename: The file name to report issues under.

    Yields:
        Issues (``filename:line: message``)

    Examples:
        >>> list(gen_render_issues("Title\n=====\n\nSome *text*.\n", "doc.rst"))
        []
        >>> list(gen_render_issues(".. bogus::\n", "doc.rst"))
        ['doc.rst:1: Unknown directive type "bogus".']
    """
    parser = Parser()
    reader: Reader[str] = Reader()
    settings = get_default_settings(reader, parser)
    settings.report_level = Level.WARNING
    settings.halt_level = Level.NEVER

    # collects the messages docutils would otherwise print to stderr
    settings.warning_stream = StringIO()
    document = new_document(str(filename), settings)
    parser.parse(source, document)

    # transforms resolve references and report unknown targets/substitutions
    document.transformer.populate_from_components((reader, parser))
    document.transformer.apply_transforms()

    # the tree holds parse and transform messages placed in it, not those tied to a
    # problematic node
    placed = document.findall(nodes.system_message)
    unplaced = (msg for msg in document.transform_messages if msg.parent is None)

    for message in chain(placed, unplaced):
        level, line = message.get("level", 0), message.get("line", "?")

        if level >= Level.WARNING:
            summary = message.children[0].astext()
            yield f"{filename}:{line}: {summary}"


def gen_lint_files(
    patterns: Iterable[str], *where: StrPath, root: Path | None = None
) -> Iterator[Path]:
    """
    Expands ``where`` into the file paths git sees that match ``patterns``.

    Folders expand to their tracked and untracked, unignored files.

    Args:
        patterns: The glob patterns of the files to keep (e.g., ``*.rst``).
        where: The files or folders to expand (default: ``root``).

    Keyword Args:
        root: The folder relative ``where`` entries are in, and the one to expand when
            ``where`` is empty (default: the current folder).

    Raises:
        ValueError: When neither ``root`` nor ``where`` is provided.

    Yields:
        Matching file paths.

    Examples:
        >>> paths = gen_lint_files(RST_PATTERNS, Path("a.rst"), Path("b.py"))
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
            names = filter_names(list_files(folder), *patterns)
            yield from map(path.joinpath, names)
        elif any(map(path.match, patterns)):
            yield path


def gen_rst_files(*where: StrPath, root: Path | None = None) -> Iterator[Path]:
    """
    Expands ``where`` into the RST file paths git sees (tracked or untracked).

    Args:
        where: The files or folders to expand (default: ``root``).

    Keyword Args:
        root: The folder relative ``where`` entries are in, and the one to expand when
            ``where`` is empty (default: the current folder).

    Yields:
        Each RST file.

    Examples:
        >>> str(next(gen_rst_files(Path("a.rst"), Path("b.py"))))
        'a.rst'
    """
    yield from gen_lint_files(RST_PATTERNS, *where, root=root)


def lint_rst(project: Project, *where: Path, root: Path | None = None) -> list[str]:
    """
    Gets RST file docutils render issues.

    Args:
        project: The project whose RST files to check.
        where: The files to check (default: every ``*.rst`` git sees).

    Keyword Args:
        root: The folder relative ``where`` entries are in, and the one issues name
            files relative to (default: the project root).

    Returns:
        The issues, file by file.
    """
    _root = project.root if root is None else root
    _paths = where or gen_rst_files(root=_root)
    return lint_files(gen_render_issues, *_paths, root=_root)
