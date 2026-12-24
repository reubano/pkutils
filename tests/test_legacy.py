"""Pins the frozen setup.py helpers current behavior."""

from __future__ import annotations

import copy
import operator
import os
import pickle
import re
import sys
from functools import partial
from importlib.metadata import version
from itertools import repeat
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast, get_type_hints

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from packaging.requirements import Requirement

from pkutils._legacy import (
    STATUSES,
    Dictlike,
    Version,
    _get_attrs,
    get_dl_url,
    get_license,
    get_status,
    get_url,
    get_user,
    parse_module,
    parse_requirements,
    read,
)
from tests import VERSION
from tests.strategies import EMPTY_TEXT, FLAGS, TEXTS

if TYPE_CHECKING:
    from collections.abc import Callable

_EGG_VERSION_START = re.compile(r"[vV]\d")

_EGG_NAME_SEGMENTS = st.from_regex(
    r"[A-Za-z]([A-Za-z0-9._]*[A-Za-z0-9])?", fullmatch=True
)

# a final segment like v1 would read as the egg's version
_EGG_LAST_SEGMENTS = _EGG_NAME_SEGMENTS.filter(
    lambda segment: not _EGG_VERSION_START.match(segment)
)

_EGG_FIRST_SEGMENTS = st.lists(_EGG_NAME_SEGMENTS, max_size=2)

_EGG_NAMES = st.tuples(_EGG_FIRST_SEGMENTS, _EGG_LAST_SEGMENTS).map(
    lambda parts: "-".join([*parts[0], parts[1]])
)

_EGG_VERSION_PARTS = st.integers(0, 999)

_EGG_VERSIONS = st.lists(_EGG_VERSION_PARTS, min_size=1, max_size=3).map(
    lambda parts: ".".join(map(str, parts))
)

# a URL fragment's keys other than egg, and their values
_FRAGMENT_KEYS = st.from_regex(r"[a-z]+", fullmatch=True).filter(
    lambda key: key != "egg"
)

_FRAGMENT_VALUES = st.from_regex(r"[A-Za-z0-9._/-]*", fullmatch=True)
_FRAGMENT_PARTS = st.builds("{}={}".format, _FRAGMENT_KEYS, _FRAGMENT_VALUES)
_FRAGMENT_PART_LISTS = st.lists(_FRAGMENT_PARTS, max_size=2)
_EDITABLE_PREFIXES = st.sampled_from(["", "-e "])
_VERSION_FORMS = st.sampled_from([str, str.encode])
_VERSION_FORM_PAIRS = st.tuples(_VERSION_FORMS, _VERSION_FORMS)
_COPY_HOOKS = ("__copy__", "__deepcopy__")
_SELF_REFERENCE = "Itself"
_IDENTIFIER_SEGMENTS = st.from_regex(r"[A-Za-z][A-Za-z0-9-]*", fullmatch=True)
_IDENTIFIERS = st.lists(_IDENTIFIER_SEGMENTS, min_size=1, max_size=3).map(".".join)
_BUILDS = st.one_of(EMPTY_TEXT, _IDENTIFIERS.map("+{}".format))
_BUILD_PAIRS = st.tuples(_BUILDS, _BUILDS)
_PLAIN_KEYS = st.from_regex(r"[a-z_][a-z0-9_]*", fullmatch=True)
_DUNDER_KEYS = st.from_regex(r"__[a-z]+__", fullmatch=True)

# attribute names that resolve through __getattr__ (not data, get, or object's own)
_ATTRIBUTE_KEYS = st.one_of(_PLAIN_KEYS, _DUNDER_KEYS).filter(
    lambda key: key != "data" and not hasattr(Dictlike, key)
)

_COPY_HOOK_KEYS = st.sampled_from(_COPY_HOOKS)
_DICTLIKE_KEYS = st.one_of(_ATTRIBUTE_KEYS, _COPY_HOOK_KEYS)
_DICTLIKE_DATA = st.dictionaries(_DICTLIKE_KEYS, TEXTS)
_RELEASE_PARTS = st.integers(0, 99)
_RELEASES = st.tuples(_RELEASE_PARTS, _RELEASE_PARTS, _RELEASE_PARTS)
_PRE_RELEASES = st.one_of(EMPTY_TEXT, _IDENTIFIERS.map("-{}".format))
_OTHER_VERSIONS = st.tuples(_RELEASES, _VERSION_FORMS)
ENCODING = "utf-8"
TWO = 2

LICENSE_NAMES = (
    "GPL",
    "GPLv2",
    "GPLv2+",
    "GPLv3",
    "GPLv3+",
    "LGPL",
    "LGPLv2",
    "LGPLv2+",
    "LGPLv3",
    "LGPLv3+",
    "MIT",
    "BSD",
    "Apache",
    "ASL",
    "AGPL",
    "AGPLv3",
    "AGPLv3+",
    "MPL",
    "MPLv1",
    "MPLv1.1",
    "MPLv1.0",
    "MPLv2",
    "MPLv2.0",
)

CUSTOM_BREAKS = (VERSION, "2.0.0", "3.0.0", "4.0.0")
PROTOCOLS = range(pickle.HIGHEST_PROTOCOL + 1)


def _pickle_round_trip(protocol: int, obj: Dictlike[str]) -> Dictlike[str]:
    """Pickles and unpickles ``obj``."""
    return cast("Dictlike[str]", pickle.loads(pickle.dumps(obj, protocol)))  # noqa: S301


ROUND_TRIPS: list[Callable[[Dictlike[str]], Dictlike[str]]] = [
    copy.copy,
    copy.deepcopy,
    *map(partial, repeat(_pickle_round_trip), PROTOCOLS),
]

ROUND_TRIP_IDS = ["copy", "deepcopy", *map("pickle{}".format, PROTOCOLS)]
TYPED_HELPERS = [read, get_status, parse_module, parse_requirements]
SEMVER_2 = version("semver").startswith("2.")
GIT_DIRECT_REF = "demo @ git+https://example.org/repo.git@abc123#egg=demo"
EXTRAS_DIRECT_REF = "demo[fast] @ https://example.org/demo.zip#egg=demo"
SUBDIRECTORY_DIRECT_REF = "demo @ git+https://host/org/repo#egg=demo&subdirectory=x"
PY_MARKER = ' ; python_version < "3.11"'
TIGHT_MARKER = '; python_version < "3.11"'
COMMENTED_EGG = '-e git+https://h/r#egg=demo-1.0  # CI; python_version < "3.11"'
GLUED_FRAGMENT_EGG = "-e git+https://h/r#egg=demo-1.0&subdirectory=src;v2"
APOSTROPHE_COMMENT_EGG = "-e git+https://h/r#egg=demo-1.0  # don't ; use"
MARKER_COMMENT_EGG = f"git+https://h/r#egg=demo-1.0{PY_MARKER} # don't ; use"
QUOTED_HASH_MARKER = ' ; platform_version == "Linux #1 SMP"'
QUOTED_SEMICOLON_MARKER = ';platform_version=="Linux ;1 SMP"'
QUOTED_HASH_EGG = f"git+https://host/repo#egg=demo-1.0{QUOTED_HASH_MARKER}"
QUOTED_SEMICOLON_EGG = f"git+https://host/repo#egg=demo-1.0{QUOTED_SEMICOLON_MARKER}"
SPACED_AFTER_FRAGMENT_EGG = f"git+https://h/r#egg=demo-1.0&subdirectory=x{PY_MARKER}"
COMMENTED_OUT_EGG = "# -e git+https://example.org/repo#egg=other"
EGG_URL_IN_COMMENT = "requests>=2  # was git+https://example.org/repo#egg=other"
EGG_IN_MARKER = 'requests>=2 ; platform_version == "foo#egg=other&x"'
TIGHT_EGG_IN_MARKER = 'requests>=2;platform_version=="a/b#egg=other-1.0"'
EGG_PIN_IN_COMMENT = "requests>=2 # see #egg=other-1.0"
FIND_LINKS_EGG = "--find-links https://x/#egg=foo"


class ShoutingDictlike(Dictlike[str]):
    """A Dictlike subclass (module level, so pickle can find it)."""

    @property
    def shout(self) -> str:
        """Gets the ``value`` key in upper case."""
        return str(self.value).upper()


# pickle lookups that a parsed key of the same name must not shadow
PICKLE_KEYS = [
    "__setstate__",
    pytest.param(
        "__getstate__",
        marks=pytest.mark.skipif(
            sys.version_info >= (3, 11), reason="object has __getstate__ from 3.11"
        ),
    ),
]


@pytest.fixture
def req_tree(tmp_path: Path) -> Path:
    """
    Builds a requirements file that includes one from its parent folder.

    Args:
        tmp_path: The pytest temp folder.

    Returns:
        The including file's path, ``sub/inc.txt``.
    """
    base = "a>=1\n\n-e git+https://host/repo#egg=foo-1.2\ngit+https://h/r#egg=bar\n"
    _ = (tmp_path / "base.txt").write_text(base, encoding=ENCODING)
    path = tmp_path / "sub" / "inc.txt"
    path.parent.mkdir()
    _ = path.write_text("-r ../base.txt\nb\n", encoding=ENCODING)
    return path


@pytest.mark.parametrize(
    ("relpath", "title"),
    [
        ("pkg/__init__.py", "__init__"),
        ("pkg/mod.py", "mod"),
        ("a.tar.py", "a.tar"),
        (".hidden", ".hidden"),
        (".hidden.py", ".hidden"),
    ],
)
def test_parse_module_title(tmp_path: Path, relpath: str, title: str) -> None:
    """The title is the file's stem; only a bare ``__init__.py`` differs."""
    path = tmp_path / relpath
    path.parent.mkdir(exist_ok=True)
    _ = path.write_text("__version__ = '1'\n", encoding=ENCODING)
    module = parse_module(str(path))
    assert module["__title__"] == title
    assert module["__version__"] == "1"


def test_parse_module_bare_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bare ``__init__.py`` str gets an empty title (it has no folder part)."""
    monkeypatch.chdir(tmp_path)
    _ = (tmp_path / "__init__.py").write_text("", encoding=ENCODING)
    assert parse_module("__init__.py")["__title__"] == ""


def test_parse_module_init_pathlike_and_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bare ``__init__.py`` as a PathLike or bytes takes the stem branch."""
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "__init__.py"
    _ = path.write_text("", encoding=ENCODING)
    assert parse_module(path.relative_to(tmp_path))["__title__"] == "__init__"

    # bytes are outside the typed API but pinned anyway (they yield a bytes title)
    assert parse_module(b"__init__.py")["__title__"] == b"__init__"  # pyright: ignore[reportArgumentType]


def test_parse_module_encoding(tmp_path: Path) -> None:
    """The module is decoded with ``encoding``."""
    path = tmp_path / "mod.py"
    _ = path.write_text("__author__ = 'Jos\xe9'\n", encoding="latin-1")
    assert parse_module(str(path), "latin-1")["__author__"] == "Jos\xe9"

    with pytest.raises(UnicodeDecodeError):
        _ = parse_module(str(path))


def test_parse_module_two_equals(tmp_path: Path) -> None:
    """A dunder line with two ``=`` signs can't become an attribute."""
    path = tmp_path / "mod.py"
    _ = path.write_text("__a__ = 'x=y'\n", encoding=ENCODING)

    with pytest.raises(ValueError, match="length 3; 2 is required"):
        _ = parse_module(str(path))


def test_get_attrs_variable_length() -> None:
    """Each ``=`` splits the line again; lines not starting ``__`` are skipped."""
    lines = ["__a__ = 'x=y'\n", "b = 1\n", '__c__ = "z"\n']
    assert list(_get_attrs(lines)) == [("__a__", "x", "y"), ("__c__", "z")]


def test_parse_requirements_include(req_tree: Path) -> None:
    """``-r`` resolves next to the including file; blank lines yield ``""``."""
    expected = ["a>=1", "", "foo==1.2", "bar", "b"]
    assert list(parse_requirements(str(req_tree))) == expected


def test_parse_requirements_dep(req_tree: Path) -> None:
    """With ``dep`` (also positional), only ``#egg=`` lines come out, minus ``-e``."""
    expected = ["git+https://host/repo#egg=foo-1.2", "git+https://h/r#egg=bar"]
    dep = True
    assert list(parse_requirements(str(req_tree), dep)) == expected
    assert list(parse_requirements(str(req_tree), dep=dep)) == expected


def test_parse_requirements_bare_filename(
    req_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``-r`` in a bare filename resolves against the working folder."""
    monkeypatch.chdir(req_tree.parent)
    assert list(parse_requirements("inc.txt"))[-1] == "b"

    monkeypatch.chdir(req_tree.parent.parent)
    _ = (req_tree.parent.parent / "top.txt").write_text(
        "-r base.txt\n", encoding=ENCODING
    )
    assert next(parse_requirements("top.txt")) == "a>=1"


def test_parse_requirements_pathlike(req_tree: Path) -> None:
    """A PathLike filename works, includes and all."""
    assert list(parse_requirements(req_tree))[-1] == "b"


def test_parse_requirements_bytes(req_tree: Path) -> None:
    """A bytes filename works until it meets ``-r``, then fails on iteration."""
    base = bytes(req_tree.parent.parent / "base.txt")
    requirements = parse_requirements(bytes(req_tree))  # pyright: ignore[reportArgumentType]

    # bytes are outside the typed API but pinned anyway (``-r`` fails on them)
    assert next(parse_requirements(base)) == "a>=1"  # pyright: ignore[reportArgumentType]

    with pytest.raises(TypeError, match="Can't mix strings and bytes"):
        _ = list(requirements)


def test_parse_requirements_encoding_not_forwarded(tmp_path: Path) -> None:
    """``encoding`` reads the given file only; included files use UTF-8."""
    _ = (tmp_path / "base.txt").write_text("caf\xe9\n", encoding="latin-1")
    path = tmp_path / "inc.txt"
    _ = path.write_text("caf\xe9\n-r base.txt\n", encoding="latin-1")
    requirements = parse_requirements(str(path), encoding="latin-1")
    assert next(requirements) == "caf\xe9"

    with pytest.raises(UnicodeDecodeError):
        _ = next(requirements)


def test_read_encoding(tmp_path: Path) -> None:
    """``read`` decodes with ``encoding``; the default is UTF-8."""
    path = tmp_path / "l1.txt"
    _ = path.write_text("caf\xe9\n", encoding="latin-1")
    assert read(str(path), encoding="latin-1") == "caf\xe9\n"

    with pytest.raises(UnicodeDecodeError):
        _ = read(str(path))


def test_read_bytes_path(tmp_path: Path) -> None:
    """``read`` accepts a bytes path."""
    path = tmp_path / "x.txt"
    _ = path.write_text("text\n", encoding=ENCODING)
    assert read(bytes(path)) == "text\n"


def test_read_file_descriptor_closes_it(tmp_path: Path) -> None:
    """``read`` accepts a file descriptor and closes it."""
    path = tmp_path / "x.txt"
    _ = path.write_text("text\n", encoding=ENCODING)
    fd = os.open(path, os.O_RDONLY)
    assert read(fd) == "text\n"

    with pytest.raises(OSError, match="Bad file descriptor"):
        _ = os.fstat(fd)


def test_get_url_custom_base() -> None:
    """``get_url`` joins base, user, and project."""
    url = get_url("proj", "me", base="https://gitlab.com")
    assert url == "https://gitlab.com/me/proj"


def test_get_dl_url_custom() -> None:
    """``get_dl_url`` honors a custom base and extension."""
    url = get_dl_url("proj", "me", "1.2.3", base="https://h.io", ext="zip")
    assert url == "https://h.io/me/proj/archive/v1.2.3.zip"


def test_get_license_public() -> None:
    """``public`` maps to the public domain classifier."""
    assert get_license("public") == "License :: Public Domain"


def test_get_license_unknown() -> None:
    """An unknown license raises KeyError naming every known one."""
    with pytest.raises(KeyError) as info:
        _ = get_license("WTFPL")

    assert info.value.args == (f"WTFPL not in {LICENSE_NAMES}",)


def test_version_hash_and_equality() -> None:
    """Versions hash like their string and compare by semver."""
    v1 = Version(VERSION)
    assert hash(v1) == hash(VERSION)
    assert v1 == Version(VERSION)
    assert v1 != Version("1.0.1")
    assert len({v1, Version(VERSION)}) == 1

    # build metadata doesn't change precedence, so it can't change the hash
    a, b = Version("1.0.0+a"), Version("1.0.0+b")
    assert a == b
    assert hash(a) == hash(b)
    assert len({a, b}) == 1


def test_version_follows_its_value() -> None:
    """Reads a reassigned ``value``, or one restored without ``__init__``."""
    version = Version(VERSION)
    version.value = b"2.0.0"
    restored = Version.__new__(Version)
    vars(restored).update(value=b"2.0.0")
    assert str(version) == str(restored) == "2.0.0"
    assert version == restored


@pytest.mark.parametrize(
    ("first", "second"),
    [("1.0.0-1", "1.0.0-01"), ("1.0.0-A", "1.0.0-a"), ("1.0.0-rc.1", "1.0.0-rc.01")],
)
def test_version_hash_pre_releases(first: str, second: str) -> None:
    """Pre-releases that semver 2 compares equal hash equally."""
    assert hash(Version(first)) == hash(Version(second))


@pytest.mark.skipif(not SEMVER_2, reason="only semver 2 accepts a trailing newline")
def test_version_hash_trailing_newline() -> None:
    """A trailing newline, which semver 2 compares away, doesn't change the hash."""
    assert len({Version(VERSION), Version("1.0.0\n")}) == 1


def test_version_ordering() -> None:
    """``total_ordering`` fills in the remaining comparisons."""
    low, high = Version("0.9.0"), Version("0.10.0")
    assert low < high
    assert low <= high
    assert low <= Version("0.9.0")
    assert high > low
    assert high >= low
    assert not low > high
    assert not low >= high


@pytest.mark.parametrize("other", [VERSION, b"1.0.0", None])
def test_version_equals_only_versions(other: object) -> None:
    """A version never equals something that isn't a version."""
    assert Version(VERSION) != other
    assert other != Version(VERSION)


@pytest.mark.parametrize(
    "compare", [operator.lt, operator.le, operator.gt, operator.ge]
)
def test_version_orders_only_versions(
    compare: Callable[[object, object], bool],
) -> None:
    """Ordering a version against a string raises ``TypeError``."""
    with pytest.raises(TypeError, match="not supported"):
        _ = compare(Version(VERSION), "2.0.0")


@pytest.mark.parametrize(
    ("version", "index"),
    [("0.5.0", 1), ("0.10.0", 2), (VERSION, 3), ("2.0.0", 4)],
)
def test_get_status_default_breaks(version: str, index: int) -> None:
    """Each default break starts the next status."""
    assert get_status(version) == STATUSES[index]


@pytest.mark.parametrize(
    ("version", "index"),
    [("0.1.0", 0), (VERSION, 1), ("2.5.0", 2), ("3.0.0", 3), ("9.0.0", 4)],
)
def test_get_status_custom_breaks(version: str, index: int) -> None:
    """Custom breaks replace the defaults."""
    assert get_status(version, CUSTOM_BREAKS) == STATUSES[index]


def test_get_user_dotted() -> None:
    """Only the part before the first dot is kept."""
    assert get_user("first.last@example.com") == "first"


def test_dictlike_missing() -> None:
    """A missing item raises KeyError; ``.get`` takes a default."""
    kw = Dictlike({"one": "1"})

    with pytest.raises(KeyError, match="two"):
        _ = kw["two"]

    assert kw.get("two", TWO) == TWO


def _parse_egg(line: str, *, dep: bool = False) -> str:
    """Parses one requirements line in a temporary file, with or without ``dep``."""
    with TemporaryDirectory() as tmp:
        path = Path(tmp, "requirements.txt")
        _ = path.write_text(f"{line}\n", encoding=ENCODING)
        return next(parse_requirements(str(path), dep=dep))


@pytest.mark.parametrize(
    ("egg", "expected"),
    [
        ("foo-1.2", "foo==1.2"),
        ("my-package", "my-package"),
        ("my-package-1.2", "my-package==1.2"),
        ("foo-v1.2.3", "foo==v1.2.3"),
        ("my-pkg-v1.2.3", "my-pkg==v1.2.3"),
        ("foo-V2", "foo==V2"),
        ("bar", "bar"),
        ("tools-3d", "tools-3d"),
        ("tools-v2tools", "tools-v2tools"),
        ("foo-v1.2", "foo==v1.2"),
        ("pkg-1.2.dev0", "pkg==1.2.dev0"),
        ("py-3", "py==3"),
    ],
)
def test_parse_requirements_egg_names(egg: str, expected: str) -> None:
    """A trailing segment that starts like a version is the egg's version."""
    assert _parse_egg(f"-e git+https://host/repo#egg={egg}") == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (GIT_DIRECT_REF, GIT_DIRECT_REF),
        (EXTRAS_DIRECT_REF, EXTRAS_DIRECT_REF),
        ("demo @ https://example.org/demo-1.0.zip#egg=demo-1.0", "demo==1.0"),
        ("-e git+ssh://git@github.com/org/repo.git#egg=bar", "bar"),
        ("git+https://user@host/repo#egg=bar", "bar"),
        (SUBDIRECTORY_DIRECT_REF, SUBDIRECTORY_DIRECT_REF),
        ("demo @ git+https://host/org/repo#egg=demo-1.0&subdirectory=x", "demo==1.0"),
        # an environment marker carries over, spaced or not
        (f"git+https://h/r#egg=demo-1.0{PY_MARKER}", f"demo==1.0{PY_MARKER}"),
        (
            f"-e git+https://h/r#egg=demo[x]-1.0{TIGHT_MARKER}",
            f"demo[x]==1.0{TIGHT_MARKER}",
        ),
        (f"-e git+https://h/r#egg=demo{PY_MARKER}", f"demo{PY_MARKER}"),
        (f"{GIT_DIRECT_REF}{PY_MARKER}", f"{GIT_DIRECT_REF}{PY_MARKER}"),
        # a comment, or text glued to a later fragment key, isn't a marker
        (COMMENTED_EGG, "demo==1.0"),
        (APOSTROPHE_COMMENT_EGG, "demo==1.0"),
        (MARKER_COMMENT_EGG, f"demo==1.0{PY_MARKER}"),
        (GLUED_FRAGMENT_EGG, "demo==1.0"),
        (SPACED_AFTER_FRAGMENT_EGG, f"demo==1.0{PY_MARKER}"),
        # a quoted # or ; is part of the marker
        (QUOTED_HASH_EGG, f"demo==1.0{QUOTED_HASH_MARKER}"),
        (QUOTED_SEMICOLON_EGG, f"demo==1.0{QUOTED_SEMICOLON_MARKER}"),
        # an egg counts only in the requirement's own URL, which can hold a ;
        (COMMENTED_OUT_EGG, COMMENTED_OUT_EGG),
        (EGG_URL_IN_COMMENT, EGG_URL_IN_COMMENT),
        (EGG_IN_MARKER, EGG_IN_MARKER),
        (EGG_PIN_IN_COMMENT, EGG_PIN_IN_COMMENT),
        ("git+https://h/r;v=1#egg=demo-1.0", "demo==1.0"),
        ("demo @ file:/srv/x;y#egg=demo-1.0", "demo==1.0"),
        (TIGHT_EGG_IN_MARKER, TIGHT_EGG_IN_MARKER),
        # an editable target is a URL or path, even one that looks like a name
        ("-e file:/srv/local;fork#egg=demo-1.0", "demo==1.0"),
        ("-e git+file:/srv/pkg;rev#egg=demo-1.0", "demo==1.0"),
        ("-e /srv/local;fork#egg=demo-1.0", "demo==1.0"),
        ("-e ./local;fork#egg=demo-1.0", "demo==1.0"),
        ("-e local;fork#egg=demo-1.0", "demo==1.0"),
        ("local;fork#egg=demo-1.0", "local;fork#egg=demo-1.0"),
    ],
)
def test_parse_requirements_egg_lines(line: str, expected: str) -> None:
    """Pins an egg's version, keeps an unpinned direct reference, and keeps markers."""
    assert _parse_egg(line) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (FIND_LINKS_EGG, FIND_LINKS_EGG),
        (COMMENTED_OUT_EGG, "# git+https://example.org/repo#egg=other"),
        (EGG_URL_IN_COMMENT, EGG_URL_IN_COMMENT),
    ],
)
def test_parse_requirements_dep_egg_lines(line: str, expected: str) -> None:
    """With ``dep``, an egg anywhere in the line makes it a dependency link."""
    assert _parse_egg(line, dep=True) == expected


@given(
    _EGG_NAMES,
    _EGG_VERSIONS,
    _FRAGMENT_PART_LISTS,
    _FRAGMENT_PART_LISTS,
    _EDITABLE_PREFIXES,
)
@example("my-package", "1.0", [], [], "-e ")
@example("bar", "1", ["subdirectory=x"], [], "")
@example("zope.interface", "5.0", [], ["subdirectory=x"], "-e ")
@example("pkg", "1.2.dev0", ["a=1"], ["b=2"], "")
def test_parse_requirements_egg_property(
    name: str, version: str, before: list[str], after: list[str], prefix: str
) -> None:
    """
    An ``#egg=`` name and version give a valid requirement, pinned or bare.

    Other fragment keys before or after the egg don't change it, and with ``dep`` the
    line comes out as its link.
    """
    url = "git+https://host/repo#"
    pinned_link = url + "&".join([*before, f"egg={name}-{version}", *after])
    bare_link = url + "&".join([*before, f"egg={name}", *after])
    pinned = _parse_egg(prefix + pinned_link)
    bare = _parse_egg(prefix + bare_link)
    assert pinned == f"{name}=={version}"
    assert bare == name
    assert Requirement(pinned).name == Requirement(bare).name == name
    assert _parse_egg(prefix + pinned_link, dep=True) == pinned_link


@given(_RELEASES, _PRE_RELEASES, _BUILD_PAIRS, _VERSION_FORM_PAIRS, _OTHER_VERSIONS)
@example((1, 0, 0), "", ("+a", "+b"), (str, str), ((2, 0, 0), str))
@example((1, 0, 0), "", ("", ""), (str.encode, str), ((2, 0, 0), str.encode))
@example((2, 0, 0), "", ("", ""), (str, str.encode), ((1, 0, 0), str.encode))
def test_version_hash_property(
    release: tuple[int, int, int],
    pre: str,
    builds: tuple[str, str],
    forms: tuple[Callable[[str], str | bytes], Callable[[str], str | bytes]],
    other: tuple[tuple[int, int, int], Callable[[str], str | bytes]],
) -> None:
    """
    Versions differing only in build metadata, or as text or bytes, are equal.

    They hash equally, and order against a third version as their text forms do.
    """
    core = ".".join(map(str, release)) + pre
    (build_a, build_b), (form_a, form_b), (other_release, other_form) = (
        builds,
        forms,
        other,
    )
    text_a, text_b = core + build_a, core + build_b
    other_text = ".".join(map(str, other_release))
    a, b = Version(form_a(text_a)), Version(form_b(text_b))
    third = Version(other_form(other_text))
    text, third_by_text = Version(text_a), Version(other_text)
    text_order = (text < third_by_text, third_by_text < text)
    assert a == b
    assert hash(a) == hash(b)
    assert (a < third, third < a) == (b < third, third < b) == text_order


@pytest.mark.parametrize("round_trip", ROUND_TRIPS, ids=ROUND_TRIP_IDS)
def test_dictlike_copy_and_pickle(
    round_trip: Callable[[Dictlike[str]], Dictlike[str]],
) -> None:
    """Copies and pickle round trips keep the data and attribute lookups."""
    kw = round_trip(Dictlike({"one": "1", "__version__": VERSION}))
    assert kw.data == {"one": "1", "__version__": VERSION}
    assert (kw.one, kw.__version__, kw.get("one"), kw["one"]) == (
        "1",
        VERSION,
        "1",
        "1",
    )
    assert kw.missing is None


@pytest.mark.parametrize("round_trip", ROUND_TRIPS, ids=ROUND_TRIP_IDS)
def test_dictlike_round_trip_keeps_assigned_attributes(
    round_trip: Callable[[Dictlike[str]], Dictlike[str]],
) -> None:
    """Copies and pickle round trips keep attributes set after parsing."""
    kw = Dictlike({"__version__": "1"})
    vars(kw).update(__version__="2", custom="new")
    copied = round_trip(kw)
    assert (copied.__version__, copied.custom) == ("2", "new")


@pytest.mark.parametrize("round_trip", ROUND_TRIPS, ids=ROUND_TRIP_IDS)
def test_dictlike_round_trip_keeps_the_subclass(
    round_trip: Callable[[Dictlike[str]], Dictlike[str]],
) -> None:
    """Copies and pickle round trips keep a subclass and its properties."""
    copied = round_trip(ShoutingDictlike({"value": "demo"}))
    assert type(copied) is ShoutingDictlike
    assert copied.shout == "DEMO"


@pytest.mark.parametrize("key", PICKLE_KEYS)
def test_dictlike_parsed_pickle_keys(key: str) -> None:
    """A parsed key named like a pickle hook reads back by attribute."""
    assert getattr(Dictlike({key: "meta"}), key) == "meta"


@pytest.mark.skipif(sys.version_info < (3, 10), reason="needs PEP 604 at runtime")
@pytest.mark.parametrize("helper", TYPED_HELPERS)
def test_type_hints_resolve(helper: Callable[..., object]) -> None:
    """The helpers' annotations resolve at runtime."""
    assert get_type_hints(helper)


def test_dictlike_bare_instance() -> None:
    """An instance without data (as copy and pickle create) raises, never recurses."""
    kw = cast("Dictlike[str]", Dictlike.__new__(Dictlike))

    with pytest.raises(AttributeError, match="data"):
        _ = kw.one


@pytest.mark.parametrize("round_trip", ROUND_TRIPS, ids=ROUND_TRIP_IDS)
@given(data=_DICTLIKE_DATA, self_ref=FLAGS)
@example(data={"__version__": VERSION, "one": "1"}, self_ref=False)
@example(data={"__setstate__": "meta"}, self_ref=False)
@example(data=dict.fromkeys(_COPY_HOOKS, "meta"), self_ref=True)
def test_dictlike_round_trip_property(
    round_trip: Callable[[Dictlike[str]], Dictlike[str]],
    data: dict[str, str],
    *,
    self_ref: bool,
) -> None:
    """
    Round trips keep ``.data``, its reads, and an attribute that refers back.

    Every key reads back dict-style (``kw[key]`` or ``kw.get(key)``), and as an
    attribute unless it names a copy hook. An attribute that refers to its object
    points at the new object after deepcopy or pickle, and at the original after
    ``copy.copy``.
    """
    kw = Dictlike(dict(data))

    if self_ref:
        vars(kw)[_SELF_REFERENCE] = kw

    copied = round_trip(kw)
    referent = kw if round_trip is copy.copy else copied
    assert copied.data == data
    assert all(copied[key] == copied.get(key) == data[key] for key in data)
    assert all(getattr(copied, key) == data[key] for key in data.keys() - _COPY_HOOKS)
    assert not self_ref or vars(copied)[_SELF_REFERENCE] is referent


def test_dictlike_keeps_value_types() -> None:
    """Carries value types to item and ``get`` reads."""
    kw = Dictlike({"one": 1})
    total: int = kw["one"] + kw.get("one", 0)
    assert total == TWO
