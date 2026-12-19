"""Tests the docstring checks."""

from __future__ import annotations

from ast import AsyncFunctionDef, FunctionDef, parse
from typing import TYPE_CHECKING

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from manage._docstyle import (
    _gen_docstring_issues,
    _gen_malformed_raises,
    _gen_misplaced_params,
    _gen_review_notes,
    _gen_section_names,
    _gen_starred_entries,
    _gen_unordered_params,
    lint_docstrings,
)
from tests import PACKAGE

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from manage._project import Project

_INDENTS = ["", "    ", "        "]
_HEADERS = ["Args:", "Keyword Args:", "Returns:", "Raises:", "Yields:", "Examples:"]

_BODY_SAMPLES = [
    "a: A.",
    "b: B.",
    "*a: A.",
    "**b (int): B.",
    "ValueError: If bad.",
    "KeyError if missing.",
    ">>> f(1)",
    "TODO",
    "Returns a.",
    "c: C.",
]

_FREE_TEXTS = st.text(max_size=12)
_HEADER_LINES = st.sampled_from(_HEADERS)
_BODY_LINES = st.sampled_from(_BODY_SAMPLES)
_LINE_TEXTS = _FREE_TEXTS | _HEADER_LINES | _BODY_LINES
_LINE_INDENTS = st.sampled_from(_INDENTS)
_DOC_LINES = st.tuples(_LINE_INDENTS, _LINE_TEXTS).map("".join)
_DOCSTRINGS = st.lists(_DOC_LINES, max_size=8).map("\n".join)
DEFAULT_ISSUES = 6
WALKED_ISSUES = 4

SWAPPED_SOURCE = (
    "def f(a, /, b, *, c):\n '''S.\n\n Args:\n  a: A.\n  c: C.\n\n"
    " Keyword Args:\n  b: B.\n '''\n"
)

CORRECT_SOURCE = (
    "async def f(*args, b=1, **kwargs):\n '''S.\n\n Args:\n  args: A.\n\n"
    " Keyword Args:\n  b: B.\n  key: A bag entry.\n '''\n"
)

WRONG_SECTION = "documents a parameter in the wrong section"

BAD_FUNCTION = '''
def f(a=1):
    """
    Returns a.

    Args:
        a: A.
    """
'''

SWAPPED_FINDINGS = [
    "c under Args: (move to Keyword Args:)",
    "b under Keyword Args: (move to Args:)",
]

BAG_SOURCE = "def f(a, **kwargs):\n '''S.\n\n Args:\n  a: A.\n  kwargs: K.\n '''\n"
YIELDS_DOC = "    '''\n    F.\n\n    Yields:\n        X.\n    '''\n"
RETURNS_DOC = "    '''\n    F.\n\n    Returns:\n        X.\n    '''\n"
GENERATOR_BODY = "    yield 1\n"
FUNCTION_BODY = "    return 1\n"
NESTED_GENERATOR_BODY = "    def g():\n        yield 1\n\n    return g()\n"
UNDOCUMENTED_F = "f.py:1: f: is public but has no docstring"
UNDOCUMENTED_METHOD = "class C:\n    '''C.'''\n    def m(self):\n        pass\n"
NESTED_HELPER = "def f():\n    '''F.'''\n\n    def g():\n        pass\n"

OVERLOAD_STUB = (
    "@overload\ndef f(a: int) -> int: ...\ndef f(a):\n    '''F.'''\n    return a\n"
)

PROPERTY_SETTER = (
    "class C:\n    '''C.'''\n    @property\n    def x(self):\n        '''X.'''\n"
    "    @x.setter\n    def x(self, value):\n        pass\n"
)

GENERATOR_RETURNS = (
    "f.py:1: f: documents a generator's output under Returns: (use Yields:)"
)

FUNCTION_YIELDS = (
    "f.py:1: f: documents a non-generator's output under Yields: (use Returns:)"
)


def _get_function(source: str) -> FunctionDef | AsyncFunctionDef:
    node = parse(source).body[0]
    assert isinstance(node, FunctionDef | AsyncFunctionDef)
    return node


def test_gen_malformed_raises_skips_continuations_and_other_sections() -> None:
    """Checks only each entry's first line, and only inside ``Raises:``."""
    doc = (
        "S.\n\nArgs:\n    a if bad.\n\nRaises:\n    ValueError: If bad,\n"
        "        or worse.\n\n    KeyError if missing.\n\nNotes:\n    x if y.\n"
    )
    assert list(_gen_malformed_raises(doc)) == ["KeyError if missing."]


def test_gen_section_names_stops_at_the_next_section() -> None:
    """Ends a section at the first line indented no deeper than its header."""
    doc = "Args:\n    a: A.\n\n    not an entry\nReturns:\n    b: B.\n"
    assert list(_gen_section_names(doc, "Args")) == ["a"]
    assert list(_gen_section_names(doc, "Keyword Args")) == []


def test_gen_starred_entries_checks_both_sections() -> None:
    """Flags a starred bag under ``Keyword Args:`` but passes bare names."""
    doc = "Args:\n    args: A.\n\nKeyword Args:\n    **kwargs: K.\n"
    assert list(_gen_starred_entries(doc)) == ["**kwargs"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (SWAPPED_SOURCE, SWAPPED_FINDINGS),
        (BAG_SOURCE, ["kwargs under Args: (move to Keyword Args:)"]),
        (CORRECT_SOURCE, []),
        ("def f(a=1):\n pass\n", []),
    ],
    ids=["keyword-only-and-required", "bag", "correct", "no-docstring"],
)
def test_gen_misplaced_params(source: str, expected: list[str]) -> None:
    """Sorts each parameter by its kind and default, whatever the function."""
    assert list(_gen_misplaced_params(_get_function(source))) == expected


def test_gen_unordered_params_ignores_names_that_are_no_parameter() -> None:
    """Compares only parameters, variadics included, in each section."""
    source = (
        "def f(b, a, *rest, c=1, **kwargs):\n '''S.\n\n Args:\n  a: A.\n  b: B.\n"
        "  rest: R.\n\n Keyword Args:\n  kwargs: K.\n  key: K.\n  c: C.\n '''\n"
    )
    expected = ["Args: a before b", "Keyword Args: kwargs before c"]
    assert list(_gen_unordered_params(_get_function(source))) == expected


@pytest.mark.parametrize(
    "line",
    ["TODO: later", ">>> x = '???'", "... '???'", "Use ``???`` to ask."],
    ids=["bare-todo", "doctest-source", "doctest-continuation", "quoted"],
)
def test_gen_review_notes(line: str) -> None:
    """Flags a bare ``TODO`` lead but passes ``???`` in doctest source or quotes."""
    expected = [line] if line.startswith("TODO") else []
    assert list(_gen_review_notes(f"S.\n\n{line}\n")) == expected


def test_gen_docstring_issues_checks_every_docstring() -> None:
    """Checks module, class, method, and async docstrings, in line order."""
    text = (
        '"""\nM.\n\n\nMore.\n"""\n\n\nclass C:\n    """\n    C.\n\n    Raises:\n'
        '        Oops.\n    """\n\n    async def m(self, *args):\n        """\n'
        "        Yields x.\n\n        Args:\n            *args: A.\n"
        '        """\n'
    )
    assert list(_gen_docstring_issues(text, "m.py")) == [
        "m.py:1: <module>: has a run of blank lines after 'M.'",
        "m.py:9: C: Raises: entry doesn't start with 'SomeError:': 'Oops.'",
        "m.py:17: m: stars a variadic parameter entry (use the bare name): '*args'",
        "m.py:17: m: summary leads with the output: 'Yields x.'",
    ]


def test_gen_docstring_issues_reports_notes_and_order() -> None:
    """Reports a review note and parameters out of signature order."""
    text = "def f(a, b):\n    '''\n    F.\n\n    TODO: x\n\n    Args:\n"
    text += "        b: B.\n        a: A.\n    '''\n"
    assert list(_gen_docstring_issues(text, "f.py")) == [
        "f.py:1: f: leaves a TODO or ??? review note: 'TODO: x'",
        "f.py:1: f: lists parameters out of signature order: Args: b before a",
    ]


@pytest.mark.parametrize(
    ("doc", "body", "expected"),
    [
        (YIELDS_DOC, GENERATOR_BODY, []),
        (RETURNS_DOC, FUNCTION_BODY, []),
        (RETURNS_DOC, GENERATOR_BODY, [GENERATOR_RETURNS]),
        (YIELDS_DOC, FUNCTION_BODY, [FUNCTION_YIELDS]),
        (YIELDS_DOC, NESTED_GENERATOR_BODY, [FUNCTION_YIELDS]),
    ],
)
def test_gen_docstring_issues_matches_the_output_section_to_the_function(
    doc: str, body: str, expected: list[str]
) -> None:
    """Wants ``Yields:`` for a generator and ``Returns:`` for any other function."""
    text = f"def f():\n{doc}{body}"
    assert list(_gen_docstring_issues(text, "f.py")) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("def f():\n    pass\n", [UNDOCUMENTED_F]),
        ("class C:\n    pass\n", ["f.py:1: C: is public but has no docstring"]),
        (UNDOCUMENTED_METHOD, ["f.py:3: m: is public but has no docstring"]),
        ("def _f():\n    pass\n", []),
        (NESTED_HELPER, []),
        ("class _C:\n    def m(self):\n        pass\n", []),
        (OVERLOAD_STUB, []),
        (PROPERTY_SETTER, []),
    ],
)
def test_gen_docstring_issues_wants_public_docstrings(
    source: str, expected: list[str]
) -> None:
    """Flags undocumented public top-level names and methods, but no stub or helper."""
    assert list(_gen_docstring_issues(source, "f.py")) == expected


def test_gen_docstring_issues_reports_unparsable_source() -> None:
    """Reports (instead of raises) source that doesn't parse as one issue."""
    issues = list(_gen_docstring_issues("def f(:\n", "bad.py"))
    assert issues == ["bad.py:1: doesn't parse: invalid syntax"]


def test_gen_docstring_issues_passes_a_bare_module() -> None:
    """Ignores source without docstrings."""
    assert (
        list(_gen_docstring_issues("x = 1\n\n\n\ndef _f():\n    pass\n", "x.py")) == []
    )


def test_lint_docstrings_checks_the_default_roots(
    tmp_path: Path,
    make_project: Callable[..., Project],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checks existing package, runner, tests, and conftest; and skips the rest."""
    for folder in (PACKAGE, "tests"):
        (tmp_path / folder).mkdir()
        _ = (tmp_path / folder / "a.py").write_text(BAD_FUNCTION)

    _ = (tmp_path / "conftest.py").write_text(BAD_FUNCTION)
    _ = (tmp_path / "other.py").write_text(BAD_FUNCTION)

    def fake_capture(*_: str, cwd: Path) -> str:
        assert cwd in {tmp_path / PACKAGE, tmp_path / "tests"}
        return "a.py\0"

    monkeypatch.setattr("manage._run.capture", fake_capture)
    lines = lint_docstrings(make_project(tmp_path))
    assert len(lines) == DEFAULT_ISSUES
    assert [line.split(":", 1)[0] for line in lines[::2]] == [
        "my_pkg/a.py",
        "tests/a.py",
        "conftest.py",
    ]
    assert lines[1].endswith(f"{WRONG_SECTION}: a under Args: (move to Keyword Args:)")


def test_lint_docstrings_checks_nothing_without_default_roots(
    tmp_path: Path,
    make_project: Callable[..., Project],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checks no stray file when none of the default roots exists."""
    _ = (tmp_path / "other.py").write_text(BAD_FUNCTION)

    def fake_capture(*_: str, cwd: Path) -> str:
        assert cwd == tmp_path
        return "other.py\0"

    monkeypatch.setattr("manage._run.capture", fake_capture)
    assert lint_docstrings(make_project(tmp_path)) == []


def test_lint_docstrings_walks_the_listed_python_files(
    tmp_path: Path,
    make_project: Callable[..., Project],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checks only the Python files that git lists."""
    for name in ("tracked.py", "new.py", "ignored.py", "notes.txt"):
        _ = (tmp_path / name).write_text(BAD_FUNCTION)

    def fake_capture(*_: str, cwd: Path) -> str:
        assert cwd == tmp_path
        return "tracked.py\0new.py\0notes.txt\0"

    monkeypatch.setattr("manage._run.capture", fake_capture)
    lines = lint_docstrings(make_project(tmp_path), tmp_path)
    assert len(lines) == WALKED_ISSUES
    paths = {line.split(":", 1)[0] for line in lines}
    assert paths == {"tracked.py", "new.py"}


def test_lint_docstrings_checks_only_python_files(
    tmp_path: Path, make_project: Callable[..., Project]
) -> None:
    """Skips a given non Python file, and passes a clean one."""
    notes, clean = tmp_path / "notes.txt", tmp_path / "clean.py"
    _ = notes.write_text(BAD_FUNCTION)
    _ = clean.write_text('"""Clean."""\n')
    assert lint_docstrings(make_project(tmp_path), notes, clean) == []


@given(_DOCSTRINGS)
@example("Returns a.\n\nArgs:\n    a: A.\n    b: B.\n")
@example("S.\n\nRaises:\n    KeyError if missing.\n\n\n\nTODO")
def test_gen_docstring_issues_takes_any_docstring(doc: str) -> None:
    """Checks that fixed function docstrings yield only path-prefixed issues."""
    source = f"def f(a, b=1):\n    {doc!r}\n"
    issues = list(_gen_docstring_issues(source, "f.py"))
    assert all(isinstance(issue, str) and issue.startswith("f.py:") for issue in issues)
