"""Tests for the public and private naming check."""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

import pytest

from manage._lint_names import (
    _gen_exception_issues,
    _gen_naming_issues,
    _gen_used_names,
    lint_names,
)
from manage._project import Project
from manage._run import capture
from tests import DIST_NAME, GIT, PACKAGE, PYPROJECT_FILE, VERSION

if TYPE_CHECKING:
    from pathlib import Path

USES = """\
from ._a import f
from manage._b import g
from . import _c
import manage._d as d
from other import h
import os
_c.x
d.y
os.path
from manage import _e
import manage._f
from ._g import *
_e.z
manage._f.w
os.getcwd()[0].z
"""

BAD_EXCEPTION = "try:\n    f()\nexcept OSError as err:\n    pass\n"
PRIVATE_USE = {"_a": "def _f(): ...", "_b": "from ._a import _f"}
DUNDER_USE = {"_a": "__all__ = []", "_b": "from ._a import __all__"}
EXPORTED = {"__init__": "__all__ = [*base, 'f']\nx = 1", "_a": "def f(): ..."}
ANNOTATED = {"_a": "X: int = 1"}
SELF_USE = {"_a": "def f(): ...\nf()"}
NO_SIBLING = {"_a": "from ._zzz import f"}
TARGETS = {"_a": "a = b = 1\nc.d = 2"}
PKG_IMPORT_USE = {"_a": "def f(): ...", "_b": "from manage import _a\n_a.f"}
DOTTED_USE = {"_a": "def f(): ...", "_b": "import manage._a\nmanage._a.f"}
DOTTED_PRIVATE_USE = {"_a": "def _p(): ...", "_b": "import manage._a\nmanage._a._p"}
STAR_USE = {"_a": "def f(): ...", "_b": "from ._a import *"}
ABSOLUTE_STAR_USE = {"_a": "def f(): ...", "_b": "from manage._a import *"}
OTHER_STAR = {"_a": "def f(): ...\nfrom os import *"}

PRIVATE_ISSUE = ("_b", 1, "uses _a's private _f")
DOTTED_PRIVATE_ISSUE = ("_b", 2, "uses _a's private _p")
ANNOTATED_ISSUE = ("_a", 1, "X is public, but only _a uses it")
SELF_ISSUE = ("_a", 1, "f is public, but only _a uses it")
TARGET_ISSUES = [
    ("_a", 1, "a is public, but only _a uses it"),
    ("_a", 1, "b is public, but only _a uses it"),
]


def test_gen_used_names_reads_imports_and_module_lookups() -> None:
    """Counts relative, absolute, and whole-module uses; but no other package's."""
    used = sorted(_gen_used_names(ast.parse(USES), "manage"))
    assert used == [
        ("_a", "f", 1),
        ("_b", "g", 2),
        ("_c", "x", 7),
        ("_d", "y", 8),
        ("_e", "z", 13),
        ("_f", "w", 14),
    ]


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (PRIVATE_USE, [PRIVATE_ISSUE]),
        (DUNDER_USE, []),
        (EXPORTED, []),
        (ANNOTATED, [ANNOTATED_ISSUE]),
        (SELF_USE, [SELF_ISSUE]),
        (NO_SIBLING, []),
        (TARGETS, TARGET_ISSUES),
        (PKG_IMPORT_USE, []),
        (DOTTED_USE, []),
        (DOTTED_PRIVATE_USE, [DOTTED_PRIVATE_ISSUE]),
        (STAR_USE, []),
        (ABSOLUTE_STAR_USE, []),
        (OTHER_STAR, [SELF_ISSUE]),
    ],
    ids=[
        "private",
        "dunder",
        "exported",
        "annotated",
        "self",
        "no-sibling",
        "targets",
        "package-import",
        "dotted",
        "dotted-private",
        "star",
        "absolute-star",
        "other-star",
    ],
)
def test_gen_naming_issues(
    sources: dict[str, str], expected: list[tuple[str, int, str]]
) -> None:
    """Flags private uses and public names no sibling uses or ``__all__`` lists."""
    trees = {module: ast.parse(source) for module, source in sources.items()}
    assert list(_gen_naming_issues(trees, "manage")) == expected


@pytest.mark.parametrize(
    "clause",
    ["OSError as error", "OSError as failure", "OSError as cause", "OSError"],
)
def test_gen_exception_issues_allows_standard_names(clause: str) -> None:
    """Accepts each standard name, and a clause without one."""
    source = f"try:\n    f()\nexcept {clause}:\n    pass\n"
    assert not list(_gen_exception_issues(source, "a.py"))


def test_lint_names_reports_paths_from_the_project_root(tmp_path: Path) -> None:
    """Checks the package and skips the dev-task runner when it's missing."""
    package = tmp_path / PACKAGE
    package.mkdir()
    _ = (package / "__init__.py").write_text("from ._a import used\n")
    _ = (package / "_a.py").write_text("def used(): ...\n\n\ndef unused(): ...\n")
    _ = (tmp_path / "script.py").write_text(BAD_EXCEPTION)
    _ = capture(GIT, "init", "--quiet", cwd=tmp_path)
    project = Project(tmp_path, tmp_path / PYPROJECT_FILE, DIST_NAME, PACKAGE, VERSION)
    assert lint_names(project) == [
        "my_pkg/_a.py:4: unused is public, but only _a uses it",
        "script.py:3: names an exception err, not error, failure, or cause",
    ]
