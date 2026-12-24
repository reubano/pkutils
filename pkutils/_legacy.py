"""
Provides methods that simplify python module packaging.

Frozen: these helpers exist so that setup.py files written for earlier pkutils
releases keep building. They get no new features; access them as
``pkutils.<name>``, which raises a DeprecationWarning.

Examples:
    parse requirements file::

        >>> requirements = parse_requirements('tests/data/requirements.txt')
        >>> next(requirements)
        'semver>=2.2.1'

Attributes:
    LICENSES: available python license classifiers.
"""

from __future__ import annotations

import os
import re
import typing
from bisect import bisect
from collections.abc import Iterable, Iterator  # noqa: TC003 - get_type_hints needs them
from copy import deepcopy
from functools import total_ordering
from os import path as p
from typing import Generic, TypeVar, overload

import semver

_T = TypeVar("_T")
_V = TypeVar("_V")
_D = TypeVar("_D")  # a Dictlike or subclass instance

# PEP 440's canonical version pattern (Appendix B) in parts, read with re.VERBOSE
_SEPARATOR = r"[-_\.]"
_NUMBER = r"[0-9]+"
_EPOCH = rf"(?:(?P<epoch>{_NUMBER})!)?"
_RELEASE = rf"(?P<release>{_NUMBER}(?:\.{_NUMBER})*)"

_PRE_RELEASE = rf"""
    (?P<pre>
        {_SEPARATOR}?
        (?P<pre_l>(a|b|c|rc|alpha|beta|pre|preview))
        {_SEPARATOR}?
        (?P<pre_n>{_NUMBER})?
    )?
"""

_POST_RELEASE = rf"""
    (?P<post>
        (?:-(?P<post_n1>{_NUMBER}))
        |
        (?:
            {_SEPARATOR}?
            (?P<post_l>post|rev|r)
            {_SEPARATOR}?
            (?P<post_n2>{_NUMBER})?
        )
    )?
"""

_DEV_RELEASE = rf"""
    (?P<dev>
        {_SEPARATOR}?
        (?P<dev_l>dev)
        {_SEPARATOR}?
        (?P<dev_n>{_NUMBER})?
    )?
"""

_LOCAL = rf"(?:\+(?P<local>[a-z0-9]+(?:{_SEPARATOR}[a-z0-9]+)*))?"

_VERSION_PATTERN = re.compile(
    rf"v?(?:{_EPOCH}{_RELEASE}{_PRE_RELEASE}{_POST_RELEASE}{_DEV_RELEASE}){_LOCAL}",
    re.VERBOSE | re.IGNORECASE,
)

_EGG = r"#(?:[^&\s#]*&)*egg=(?P<egg>[^&\s#;]*)"
_EDITABLE_OPTION = r"(?:-e|--editable)[\s=]\s*"
_DIRECT_REFERENCE_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*\s*(?:\[[^\]]*\])?\s*@\s*"
_EDITABLE_TARGET = r"\S+?"
_URL_OR_PATH = r"[^\s;#:/]*[:/]\S*?"
_BARE_NAME = r"[^\s;#]+"
_EDITABLE = rf"{_EDITABLE_OPTION}(?:{_DIRECT_REFERENCE_NAME})?{_EDITABLE_TARGET}"
_NON_EDITABLE = rf"(?:{_DIRECT_REFERENCE_NAME})?(?:{_URL_OR_PATH}|{_BARE_NAME})"
_EGG_FRAGMENT = re.compile(_EGG)
_REQUIREMENT_EGG = re.compile(rf"(?:{_EDITABLE}|{_NON_EDITABLE}){_EGG}")
_DIRECT_REFERENCE = re.compile(rf"{_DIRECT_REFERENCE_NAME}\S")
_QUOTED_STRING = r""""[^"]*"|'[^']*'"""
_SPACELESS_QUOTED_STRING = r""""[^\s"]*"|'[^\s']*'"""
_UNCLOSED_QUOTE = r""""(?![^"]*")|'(?![^']*')"""
_COMMENT_START = r"\s+#"
_LATER_FRAGMENT_KEYS = r"[^;\s]\S*"
_SPACELESS_SEMICOLON_TEXT = (
    rf""";(?:[^\s"']|{_SPACELESS_QUOTED_STRING}|{_UNCLOSED_QUOTE})*"""
)
_TEXT_GLUED_TO_EGG = rf"(?:{_LATER_FRAGMENT_KEYS}|{_SPACELESS_SEMICOLON_TEXT})(?=\s)"
_ENV_MARKER_UNTIL_COMMENT = rf"\s*;(?:{_QUOTED_STRING}|(?!{_COMMENT_START}).)*"
_EGG_ENV_MARKER = re.compile(
    rf"(?:{_TEXT_GLUED_TO_EGG})?(?P<marker>{_ENV_MARKER_UNTIL_COMMENT})"
)

_INCLUDE_PREFIX = "-r"
_ENCODING = "utf-8"

LICENSES: dict[str, str] = {
    "GPL": "GNU General Public License (GPL)",
    "GPLv2": "GNU General Public License v2 (GPLv2)",
    "GPLv2+": "GNU General Public License v2 or later (GPLv2+)",
    "GPLv3": "GNU General Public License v3 (GPLv3)",
    "GPLv3+": "GNU General Public License v3 or later (GPLv3+)",
    "LGPL": "GNU Library or Lesser General Public License (LGPL)",
    "LGPLv2": "GNU Lesser General Public License v2 (LGPLv2)",
    "LGPLv2+": "GNU Lesser General Public License v2 or later (LGPLv2+)",
    "LGPLv3": "GNU Lesser General Public License v3 (LGPLv3)",
    "LGPLv3+": "GNU Lesser General Public License v3 or later (LGPLv3+)",
    "MIT": "MIT License",
    "BSD": "BSD License",
    "Apache": "Apache Software License",
    "ASL": "Apache Software License",
    "AGPL": "GNU Affero General Public License v3",
    "AGPLv3": "GNU Affero General Public License v3",
    "AGPLv3+": "GNU Affero General Public License v3 or later (AGPLv3+)",
    "MPL": "Mozilla Public License 1.1 (MPL 2.0)",
    "MPLv1": "Mozilla Public License 1.1 (MPL 1.1)",
    "MPLv1.1": "Mozilla Public License 1.1 (MPL 1.1)",
    "MPLv1.0": "Mozilla Public License 1.0 (MPL)",
    "MPLv2": "Mozilla Public License 2.0 (MPL 2.0)",
    "MPLv2.0": "Mozilla Public License 2.0 (MPL 2.0)",
}

STATUSES: list[str] = [
    "Development Status :: 2 - Pre-Alpha",
    "Development Status :: 3 - Alpha",
    "Development Status :: 4 - Beta",
    "Development Status :: 5 - Production/Stable",
    "Development Status :: 6 - Mature",
]


def _restore_dictlike(obj: object, attrs: dict[str, object]) -> None:
    """Sets a copied or unpickled Dictlike's attributes."""
    vars(obj).update(attrs)


def _rebuild_dictlike(cls: type[_D], attrs: dict[str, object] | None = None) -> _D:
    """Rebuilds a copied or unpickled Dictlike of ``cls``, with ``attrs`` if given."""
    obj = cls.__new__(cls)
    _restore_dictlike(obj, attrs or {})
    return obj


class Dictlike(Generic[_V]):
    """
    Creates an object whose attributes are accessible in a dict like manner.

    Args:
        data: The attributes to set.

    Examples:
        >>> kw = Dictlike({'one': '1', 'two': '2'})
        >>> kw.one, kw['two'], kw.get('one')
        ('1', '2', '1')
        >>> kw.three
        >>> kw.get('three')
    """

    def __init__(self, data: dict[str, _V]) -> None:
        self.data: dict[str, _V] = data

    def __getitem__(self, name: str) -> _V:
        return self.data[name]

    def __getattr__(self, name: str) -> _V | None:
        if name == "data":
            # only reached before data is set (copy and pickle make bare instances)
            raise AttributeError(name)

        return self.data.get(name)

    def __copy__(self) -> Dictlike[_V]:
        return _rebuild_dictlike(type(self), vars(self).copy())

    def __deepcopy__(self, memo: dict[int, object]) -> Dictlike[_V]:
        clone = _rebuild_dictlike(type(self))
        memo[id(self)] = clone
        _restore_dictlike(clone, deepcopy(vars(self), memo))
        return clone

    def __reduce__(self) -> tuple[object, ...]:
        # pickling (Python 3.8+) leaves parsed keys like __setstate__ to attribute
        # lookups, and sets the attributes through a state setter, so one can self-refer
        attrs = vars(self).copy()
        return (_rebuild_dictlike, (type(self),), attrs, None, None, _restore_dictlike)

    @overload
    def get(self, name: str) -> _V | None: ...

    @overload
    def get(self, name: str, default: _T) -> _V | _T: ...

    def get(self, name: str, default: object = None) -> object:
        """
        Gets an attribute's value.

        Args:
            name: The attribute name.

        Keyword Args:
            default: The value when ``name`` isn't set.

        Returns:
            The value.
        """
        return self.data.get(name, default)


@total_ordering
class Version:
    """
    A semver version.

    Args:
        value: A semver valid version.

    Examples:
        >>> v1 = Version('0.3.0')
        >>> v2 = Version('0.10.0')
        >>> v1, v2
        (<Version 0.3.0>, <Version 0.10.0>)
        >>> str(v1), str(v2)
        ('0.3.0', '0.10.0')
        >>> max(str(v1), str(v2))
        '0.3.0'
        >>> max(v1, v2)
        <Version 0.10.0>
    """

    def __init__(self, value: str | bytes) -> None:
        self.value: str | bytes = value

    @property
    def _decoded(self) -> str:
        # computed on each read, so it follows a reassigned value and old pickles
        return (
            self.value if isinstance(self.value, str) else self.value.decode(_ENCODING)
        )

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Version):
            equal = semver.compare(self._decoded, other._decoded) == 0
        else:
            equal = NotImplemented

        return equal

    def __lt__(self, other: object) -> bool:
        if isinstance(other, Version):
            less = semver.compare(self._decoded, other._decoded) == -1
        else:
            less = NotImplemented

        return less

    def __str__(self) -> str:
        return self._decoded

    def __hash__(self) -> int:
        # only hash the release core because equal versions can still differ in their
        # pre-release (semver compares identifiers loosely) or build metadata
        core = re.split("[-+\n]", self._decoded, maxsplit=1)[0]
        return hash(core)

    def __repr__(self) -> str:
        return f"<Version {self.value}>"


def get_status(version: str, breaks: Iterable[str] | None = None) -> str:
    """
    Categorizes a version into a development status.

    Args:
        version: A semver valid version.

    Keyword Args:
        breaks: The version cutoffs.

    Returns:
        The version status.

    Examples:
        >>> get_status('0.3.0')
        'Development Status :: 2 - Pre-Alpha'
        >>> get_status('0.9.0')
        'Development Status :: 3 - Alpha'
    """
    def_breaks = ("0.5.0", "0.10.0", "1.0.0", "2.0.0")
    breakpoints = [Version(b) for b in breaks or def_breaks]
    return STATUSES[bisect(breakpoints, Version(version))]


def get_user(email: str) -> str:
    """
    Gets the user name from an email.

    Args:
        email: An email address.

    Returns:
        The user name.

    Examples:
        >>> get_user('reubano@gmail.com')
        'reubano'
    """
    return email.split("@", maxsplit=1)[0].split(".", maxsplit=1)[0]


def get_license(license: str) -> str:
    """
    Gets the official license name.

    Args:
        license: The common license name.

    Returns:
        The official license name.

    Raises:
        KeyError: If ``license`` is unknown.

    Examples:
        >>> get_license('MIT')
        'License :: OSI Approved :: MIT License'
        >>> get_license('GPL')
        'License :: OSI Approved :: GNU General Public License (GPL)'
    """
    if license == "public":
        official = "License :: Public Domain"
    elif license in LICENSES:
        official = f"License :: OSI Approved :: {LICENSES[license]}"
    else:
        msg = f"{license} not in {tuple(LICENSES)}"
        raise KeyError(msg)

    return official


def get_url(project: str, user: str, base: str = "https://github.com") -> str:
    """
    Gets the repo url.

    Args:
        project: The project name.
        user: The username.

    Keyword Args:
        base: The hosting site.

    Returns:
        The url.

    Examples:
        >>> get_url('pkutils', 'reubano')
        'https://github.com/reubano/pkutils'
    """
    return f"{base}/{user}/{project}"


def get_dl_url(
    project: str,
    user: str,
    version: str,
    base: str = "https://github.com",
    ext: str = "tar.gz",
) -> str:
    """
    Gets the package download url.

    Args:
        project: The project name.
        user: The username.
        version: A semver valid version.

    Keyword Args:
        base: The hosting site.
        ext: The file extension.

    Returns:
        The download url.

    Examples:
        >>> get_dl_url('pkutils', 'reubano', '0.3.0')
        'https://github.com/reubano/pkutils/archive/v0.3.0.tar.gz'
    """
    return f"{base}/{user}/{project}/archive/v{version}.{ext}"


def read(
    filename: str | bytes | os.PathLike[str] | os.PathLike[bytes] | int,
    encoding: str = _ENCODING,
) -> str:
    r"""
    Reads a file.

    Args:
        filename: The file's path (or an open file descriptor, which gets closed).

    Keyword Args:
        encoding: The text encoding.

    Returns:
        The file content.

    Examples:
        >>> read('tests/data/requirements.txt').splitlines()[0]
        'semver>=2.2.1'
    """
    with open(filename, encoding=encoding) as f:
        return f.read()


def _get_attrs(f: Iterable[str]) -> Iterator[tuple[str, ...]]:
    r"""
    Parses text to extract any double underscored variables.

    Args:
        f: A file like object or iterable of lines of text.

    Yields:
        The variable and its value(s).

    Examples:
        >>> lines = ["__version__ = '0.12.4'\n"]
        >>> next(_get_attrs(lines))
        ('__version__', '0.12.4')
    """
    for line in f:
        if line.startswith("__"):
            splits = line.split("=")
            yield tuple(s.strip().strip("'").strip('"') for s in splits)


def parse_module(
    filename: str | os.PathLike[str], encoding: str = _ENCODING
) -> Dictlike[str]:
    r"""
    Parses a module file and exposes its double underscored variables.

    Sets title to the file name without its extension if ``__title__`` is unset. For a
    package's ``__init__.py`` that is ``__init__``, so set ``__title__`` there.

    Args:
        filename: The file's path.

    Keyword Args:
        encoding: The text encoding.

    Returns:
        An object whose attributes are accessible in a dict like manner.

    Examples:
        >>> from pathlib import Path
        >>> from tempfile import TemporaryDirectory
        >>>
        >>> text = "__version__ = '0.12.4'\n__email__ = 'reubano@gmail.com'\n"
        >>>
        >>> with TemporaryDirectory() as tmp:
        ...     path = Path(tmp, 'about.py')
        ...     _ = path.write_text(text, encoding='utf-8')
        ...     module = parse_module(str(path))
        >>>
        >>> module.__title__, module.__version__, module['__email__']
        ('about', '0.12.4', 'reubano@gmail.com')
        >>> module.missing
    """
    attrs: dict[str, str] = {}

    if filename == "__init__.py":
        attrs["__title__"] = p.basename(p.dirname(filename))
    else:
        attrs["__title__"] = p.splitext(p.basename(filename))[0]

    with open(filename, encoding=encoding) as f:
        attrs.update(typing.cast("Iterator[tuple[str, str]]", _get_attrs(f)))  # noqa: TID251

    return Dictlike(attrs)


def parse_requirements(
    filename: str | os.PathLike[str],
    dep: bool = False,
    encoding: str = _ENCODING,
) -> Iterator[str]:
    """
    Iteratively parses requirements files. Handles `-r` and `-e` options.

    Args:
        filename: The file's path.

    Keyword Args:
        dep: Process dependency links.
        encoding: ``filename``'s text encoding. Files are read as UTF-8.

    Yields:
        A requirement.

    Examples:
        >>> next(parse_requirements('tests/data/dev-requirements.txt'))
        'semver>=2.2.1'
    """
    with open(filename, encoding=encoding) as f:
        for line in f:
            candidate = line.strip()
            find_egg = _EGG_FRAGMENT.search if dep else _REQUIREMENT_EGG.match
            egg_match = find_egg(candidate)

            if candidate.startswith(_INCLUDE_PREFIX):
                parent = p.dirname(filename)
                new_filename = p.join(parent, candidate[len(_INCLUDE_PREFIX) :].strip())
                yield from parse_requirements(new_filename, dep)
            elif not dep and egg_match:
                egg = egg_match.group("egg")
                name, _, tail = egg.rpartition("-")
                marker_match = _EGG_ENV_MARKER.match(candidate, egg_match.end())
                marker = marker_match.group("marker") if marker_match else ""

                # a trailing segment is the version when it's a PEP 440 one
                if name and _VERSION_PATTERN.fullmatch(tail):
                    yield f"{name}=={tail}{marker}"
                elif _DIRECT_REFERENCE.match(candidate):
                    # a PEP 508 direct reference keeps its URL, extras, and marker
                    yield candidate
                else:
                    yield f"{egg}{marker}"
            elif dep and egg_match:
                yield candidate.replace("-e ", "")
            elif not dep:
                yield candidate
