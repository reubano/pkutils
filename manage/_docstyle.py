"""Checks docstring summaries and parameter sections against the house rules."""

import re
from ast import (
    AST,
    AsyncFunctionDef,
    ClassDef,
    FunctionDef,
    Lambda,
    Module,
    Name,
    Yield,
    YieldFrom,
    get_docstring,
    iter_child_nodes,
)
from ast import parse as parse_source
from ast import walk as walk_tree
from collections.abc import Iterator
from functools import partial
from itertools import chain, pairwise
from operator import attrgetter
from pathlib import Path

from ._project import Project, gen_lint_paths, lint_files
from ._run import StrPath

_RAISES_ENTRY = re.compile(r"[\w.]+:(\s|$)")
_ENTRY = re.compile(r"\*{0,2}(?P<name>\w+)( \(.*\))?:(\s|$)")
_REVIEW_NOTE = re.compile(r"(#\s*)?TODO\b|(?!>>>|\.\.\.).*(?<!``)\?\?\?(?!``)")
_DOCUMENTED = (Module, ClassDef, FunctionDef, AsyncFunctionDef)
_FUNCTION_DEFS = (FunctionDef, AsyncFunctionDef)
_BANNED_LEADS = ("Return", "Yield")
_STUB_DECORATORS = frozenset({"overload", "setter", "deleter"})
_DEFAULT_ROOTS = ("manage", "tests", "conftest.py")
PY_PATTERNS = ("*.py",)


def _get_indent(line: str) -> int:
    """Gets a line's leading whitespace width."""
    return len(line) - len(line.lstrip())


def _summary_leads_with_output(summary: str) -> bool:
    """
    Detects a docstring summary that opens with ``Returns``/``Yields``.

    The output belongs in the ``Returns:``/``Yields:`` section. The summary says what
    the function is for.

    Args:
        summary: The docstring's first line.

    Returns:
        Whether the first word is a banned output verb.

    Examples:
        >>> _summary_leads_with_output("Returns the url.")
        True
        >>> _summary_leads_with_output("Gets the url.")
        False
    """
    first = summary.strip().split(" ", 1)[0].rstrip(".:,")
    return first.startswith(_BANNED_LEADS)


def _gen_section_entries(doc: str, section: str) -> Iterator[str]:
    """Finds ``section`` docstring entries while skipping continuation lines."""
    start: int | None = None
    entry: int | None = None

    for raw in doc.splitlines():
        indent = _get_indent(raw)

        if (line := raw.strip()) == f"{section}:":
            start, entry = indent, None
        elif start is None or not line:
            continue
        elif indent <= start:
            start = None
        elif entry is None or indent <= entry:
            entry = indent
            yield line


def _gen_section_matches(doc: str, section: str) -> Iterator[re.Match[str]]:
    """Matches ``section`` docstring entries while skipping continuation lines."""
    for line in _gen_section_entries(doc, section):
        if match := _ENTRY.match(line):
            yield match


def _gen_malformed_raises(doc: str) -> Iterator[str]:
    r"""
    Finds ``Raises:`` entries that don't start with an exception name and a colon.

    Args:
        doc: A cleaned docstring.

    Yields:
        Entry lines that don't say ``SomeError: description``.

    Examples:
        >>> doc = "Raises:\n    ValueError: If bad.\n    KeyError if missing.\n"
        >>> list(_gen_malformed_raises(doc))
        ['KeyError if missing.']
    """
    for line in _gen_section_entries(doc, "Raises"):
        if not _RAISES_ENTRY.match(line):
            yield line


def _gen_section_names(doc: str, section: str) -> Iterator[str]:
    r"""
    Finds the parameter names a docstring section documents.

    Args:
        doc: A cleaned docstring.
        section: The section header without its colon, e.g. ``"Keyword Args"``.

    Yields:
        Entry names without any ``*``/``**`` prefix or type label.

    Examples:
        >>> doc = "Args:\n    a: One.\n        More.\n    *rest (int): Two.\n"
        >>> list(_gen_section_names(doc, "Args"))
        ['a', 'rest']
    """
    for match in _gen_section_matches(doc, section):
        yield match["name"]


def _gen_starred_entries(doc: str) -> Iterator[str]:
    r"""
    Finds ``Args:`` and ``Keyword Args:`` entries that star a variadic parameter.

    A variadic parameter's entry is its bare name (``args:``, ``kwargs:``).

    Args:
        doc: A cleaned docstring.

    Yields:
        Starred entry names as written, e.g. ``*args``.

    Examples:
        >>> doc = "Args:\n    a: One.\n    *rest: Two.\n"
        >>> list(_gen_starred_entries(doc))
        ['*rest']
    """
    gen_matches = partial(_gen_section_matches, doc)

    for match in chain.from_iterable(map(gen_matches, ("Args", "Keyword Args"))):
        if match[0].startswith("*"):
            yield match.string[: match.end("name")]


def _gen_misplaced_params(node: FunctionDef | AsyncFunctionDef) -> Iterator[str]:
    r"""
    Finds parameters documented in the wrong location, i.e., ``Args:``.

    A keyword-only parameter, a positional one with a default, and a ``**kwargs`` bag
    belong under ``Keyword Args:``. A positional parameter without a default belongs
    under ``Args:``.

    Args:
        node: Function containing the signature and docstring to compare.

    Yields:
        A ``name under Section: (move to Section:)`` note per misplaced parameter.

    Examples:
        >>> from ast import parse
        >>>
        >>> source = "def f(a, b=1):\n '''S.\n\n Args:\n  a: A.\n  b: B.\n '''\n"
        >>> list(_gen_misplaced_params(parse(source).body[0]))
        ['b under Args: (move to Keyword Args:)']
    """
    get_arg = attrgetter("arg")
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    split = len(positional) - len(args.defaults)
    bag = [] if args.kwarg is None else [args.kwarg]
    keyword = set(map(get_arg, chain(positional[split:], args.kwonlyargs, bag)))
    required = set(map(get_arg, positional[:split]))
    doc = get_docstring(node) or ""

    for name in filter(keyword.__contains__, _gen_section_names(doc, "Args")):
        yield f"{name} under Args: (move to Keyword Args:)"

    for name in filter(required.__contains__, _gen_section_names(doc, "Keyword Args")):
        yield f"{name} under Keyword Args: (move to Args:)"


def _gen_unordered_params(node: FunctionDef | AsyncFunctionDef) -> Iterator[str]:
    r"""
    Finds ``Args:`` and ``Keyword Args:`` entries listed out of signature order.

    Ignores entries that name no parameter, such as the ``**kwargs`` bag keys.

    Args:
        node: Function containing the signature and docstring to compare.

    Yields:
        A ``Section: earlier before later`` note per out-of-order pair.

    Examples:
        >>> from ast import parse
        >>>
        >>> source = "def f(a, *, b=1, c=2):\n '''S.\n\n Keyword Args:\n"
        >>> source += "  c: C.\n  b: B.\n '''\n"
        >>> list(_gen_unordered_params(parse(source).body[0]))
        ['Keyword Args: c before b']
    """
    args = node.args
    variadic = [param for param in (args.vararg, args.kwarg) if param is not None]
    params = chain(args.posonlyargs, args.args, args.kwonlyargs, variadic)
    position = {param.arg: index for index, param in enumerate(params)}
    doc = get_docstring(node) or ""

    for section in ("Args", "Keyword Args"):
        listed = filter(position.__contains__, _gen_section_names(doc, section))

        for earlier, later in pairwise(listed):
            if position[later] < position[earlier]:
                yield f"{section}: {earlier} before {later}"


def _gen_review_notes(doc: str) -> Iterator[str]:
    r"""
    Finds review notes left in docstring text.

    A line that starts with a ``TODO`` marker, bare or after ``#``, or that contains
    an unquoted ``???`` is an open question for a reviewer, not documentation. A
    ``TODO`` mid-line is prose and passes.

    Args:
        doc: A cleaned docstring.

    Yields:
        Each line carrying a review note.

    Examples:
        >>> doc = "S.\n\n# TODO: clarify\nA positional??? record.\nA mid-line TODO."
        >>> notes = list(_gen_review_notes(doc))
        >>> notes[0]
        '# TODO: clarify'
        >>> len(notes)
        2
    """
    lines = map(str.strip, doc.splitlines())
    yield from filter(_REVIEW_NOTE.match, lines)


def _is_generator(node: FunctionDef | AsyncFunctionDef) -> bool:
    """Checks whether ``node`` yields itself (not in a nested function or class)."""
    nodes: list[AST] = list(node.body)
    found = False

    while nodes and not found:
        child = nodes.pop()
        found = isinstance(child, (Yield, YieldFrom))

        if not isinstance(child, (FunctionDef, AsyncFunctionDef, ClassDef, Lambda)):
            nodes.extend(iter_child_nodes(child))

    return found


def _gen_output_issues(node: FunctionDef | AsyncFunctionDef, doc: str) -> Iterator[str]:
    """Wants a generator's output under ``Yields:``, any other's under ``Returns:``."""
    headers = {line.rstrip() for line in doc.splitlines()}
    is_generator = _is_generator(node)
    wrong, right = ("Returns:", "Yields:") if is_generator else ("Yields:", "Returns:")

    if wrong in headers:
        kind = "a generator" if is_generator else "a non-generator"
        yield f"documents {kind}'s output under {wrong} (use {right})"


def _gen_function_issues(node: FunctionDef | AsyncFunctionDef) -> Iterator[str]:
    """Checks a function docstring's summary and parameter sections."""
    doc = get_docstring(node) or ""
    summary = doc.strip().split("\n", 1)[0].strip()

    if _summary_leads_with_output(summary):
        yield f"summary leads with the output: {summary!r}"

    yield from _gen_output_issues(node, doc)

    for note in _gen_misplaced_params(node):
        yield f"documents a parameter in the wrong section: {note}"

    for note in _gen_unordered_params(node):
        yield f"lists parameters out of signature order: {note}"


def _gen_text_issues(doc: str) -> Iterator[str]:
    """Checks a docstring's layout, raises entries, review notes, and entry names."""
    before, *after = doc.split("\n\n\n", 1)

    if after:
        excerpt = before.rsplit("\n", 1)[-1]
        yield f"has a run of blank lines after {excerpt!r}"

    for entry in _gen_malformed_raises(doc):
        yield f"Raises: entry doesn't start with 'SomeError:': {entry!r}"

    for note in _gen_review_notes(doc):
        yield f"leaves a TODO or ??? review note: {note!r}"

    for entry in _gen_starred_entries(doc):
        yield f"stars a variadic parameter entry (use the bare name): {entry!r}"


def _is_stub(node: FunctionDef | AsyncFunctionDef | ClassDef) -> bool:
    """Checks whether ``node`` is an ``@overload`` or a property setter or deleter."""
    names = (
        decorator.id if isinstance(decorator, Name) else getattr(decorator, "attr", "")
        for decorator in node.decorator_list
    )
    return not _STUB_DECORATORS.isdisjoint(names)


def _gen_public_defs(
    tree: Module,
) -> Iterator[FunctionDef | AsyncFunctionDef | ClassDef]:
    """Generates the public top-level functions and classes, and public methods."""
    defined = (*_FUNCTION_DEFS, ClassDef)
    nodes = (node for node in tree.body if isinstance(node, defined))

    for node in nodes:
        if not node.name.startswith("_"):
            yield node

            if isinstance(node, ClassDef):
                methods = (m for m in node.body if isinstance(m, _FUNCTION_DEFS))
                yield from (m for m in methods if not m.name.startswith("_"))


def _get_lineno(node: AST) -> int:
    """Gets the line a node starts on (1 for a module)."""
    return getattr(node, "lineno", 1)


def _gen_docstring_issues(source: str, path: StrPath) -> Iterator[str]:
    r"""
    Checks the Python ``path``'s modules, classes, and function docstrings.

    - A summary can't lead with ``Returns``/``Yields``
    - ``Args:`` lists the positional parameters without a default and ``Keyword Args:``
      the rest (both in signature order with variadics by their bare name)
    - A generator documents its output under ``Yields:`` and any other function under
      ``Returns:``
    - ``Raises:`` entries start with the exception
    - Docstrings can't contain a run of blank lines or review notes
    - Every public top-level function or class, and its public methods, has one
      (``@overload`` stubs and property setters excepted)

    Args:
        source: The Python source.
        path: The path to report issues under.

    Yields:
        Issue (``path:line: name: problem``), in line order.

    Examples:
        >>> text = "def f(a, b=1):\n    '''\n    Returns a.\n\n    Args:\n"
        >>> text += "        a: A.\n        b: B.\n    '''\n"
        >>> for issue in _gen_docstring_issues(text, "f.py"):
        ...     print(issue)
        f.py:1: f: summary leads with the output: 'Returns a.'
        f.py:1: f: ...ameter in the wrong section: b under Args: (move to Keyword Args:)
    """
    try:
        tree = parse_source(source, path)
    except SyntaxError as error:
        yield f"{path}:{error.lineno}: doesn't parse: {error.msg}"
    else:
        nodes = (node for node in walk_tree(tree) if isinstance(node, _DOCUMENTED))
        public = {id(node) for node in _gen_public_defs(tree) if not _is_stub(node)}

        for node in sorted(nodes, key=_get_lineno):
            name = "<module>" if isinstance(node, Module) else node.name
            doc = get_docstring(node)
            issues = _gen_text_issues(doc or "")

            if id(node) in public and doc is None:
                issues = chain(["is public but has no docstring"], issues)

            if isinstance(node, (FunctionDef, AsyncFunctionDef)):
                issues = chain(issues, _gen_function_issues(node))

            for issue in issues:
                yield f"{path}:{_get_lineno(node)}: {name}: {issue}"


def lint_docstrings(
    project: Project, *where: Path, root: Path | None = None
) -> list[str]:
    """
    Gets Python file docstring issues.

    Args:
        project: The project whose package, runner, tests, and conftest to check.
        where: Paths to the files or folders to check instead.

    Keyword Args:
        root: The folder relative ``where`` entries are in, and the one issues name
            files relative to (default: the project root).

    Returns:
        The issues, file by file.
    """
    _root = project.root if root is None else root
    candidates = chain([project.package], _DEFAULT_ROOTS)
    defaults = [path for path in candidates if (_root / path).exists()]
    roots = where or defaults
    paths = gen_lint_paths(PY_PATTERNS, *roots, root=_root) if roots else ()
    return lint_files(_gen_docstring_issues, *paths, root=_root)
