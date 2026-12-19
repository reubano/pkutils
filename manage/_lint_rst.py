"""Checks that the reStructuredText docs render without docutils warnings."""

from collections.abc import Iterator
from enum import IntEnum
from io import StringIO
from itertools import chain
from pathlib import Path

from docutils import nodes
from docutils.frontend import get_default_settings
from docutils.parsers.rst import Parser
from docutils.readers.standalone import Reader
from docutils.utils import new_document

from ._project import Project, gen_lint_paths, lint_files
from ._run import StrPath

RST_PATTERNS = ("*.rst",)


class _Level(IntEnum):
    """The docutils system message levels, plus one above them that never halts."""

    DEBUG = 0
    INFO = 1
    WARNING = 2
    ERROR = 3
    SEVERE = 4
    NEVER = 5


def _gen_render_issues(source: str, path: StrPath) -> Iterator[str]:
    r"""
    Generates docutil warnings (or worse) from parsing and resolving ``source``.

    Args:
        source: The reStructuredText source.
        path: The path to report issues under.

    Yields:
        Issues (``path:line: message``)

    Examples:
        >>> list(_gen_render_issues("Title\n=====\n\nSome *text*.\n", "doc.rst"))
        []
        >>> list(_gen_render_issues(".. bogus::\n", "doc.rst"))
        ['doc.rst:1: Unknown directive type "bogus".']
    """
    parser = Parser()
    reader: Reader[str] = Reader()
    settings = get_default_settings(reader, parser)
    settings.report_level = _Level.WARNING
    settings.halt_level = _Level.NEVER

    # collects the messages docutils would otherwise print to stderr
    settings.warning_stream = StringIO()
    document = new_document(str(path), settings)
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

        if level >= _Level.WARNING:
            summary = message.children[0].astext()
            yield f"{path}:{line}: {summary}"


def gen_rst_paths(*where: StrPath, root: Path | None = None) -> Iterator[Path]:
    """
    Expands ``where`` into the RST filepaths git sees (tracked or untracked).

    Args:
        where: Paths to the files or folders to expand (default: ``root``).

    Keyword Args:
        root: The folder relative ``where`` entries are in, and the one to expand when
            ``where`` is empty (default: the current folder).

    Yields:
        Each RST filepath.

    Examples:
        >>> str(next(gen_rst_paths(Path("a.rst"), Path("b.py"))))
        'a.rst'
    """
    yield from gen_lint_paths(RST_PATTERNS, *where, root=root)


def lint_rst(project: Project, *paths: Path, root: Path | None = None) -> list[str]:
    """
    Gets RST file docutils render issues.

    Args:
        project: The project whose RST files to check.
        paths: The filepaths to check (default: every ``*.rst`` git sees).

    Keyword Args:
        root: The folder relative ``paths`` entries are in, and the one issues name
            files relative to (default: the project root).

    Returns:
        The issues, file by file.
    """
    _root = project.root if root is None else root
    _paths = paths or gen_rst_paths(root=_root)
    return lint_files(_gen_render_issues, *_paths, root=_root)
