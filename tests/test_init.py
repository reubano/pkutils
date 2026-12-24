"""The deprecated setup.py helpers stay importable from the top-level package."""

from __future__ import annotations

import bisect
import functools
import io
import os
import re
import subprocess
import sys
from importlib import metadata
from typing import cast

import pytest
import semver

import pkutils
from pkutils import _legacy

# pkutils 3.0.2's star-import names
V302_STAR = {
    "LICENSES",
    "STATUSES",
    "Dictlike",
    "Version",
    "get_status",
    "get_user",
    "get_license",
    "get_url",
    "get_dl_url",
    "read",
    "parse_module",
    "parse_requirements",
    "re",
    "p",
    "semver",
    "open",
    "bisect",
    "total_ordering",
}

# pkutils._legacy helpers
HELPERS = sorted(V302_STAR - {"re", "p", "semver", "open", "bisect", "total_ordering"})

# maps what pkutils 3.0.2 exposed by accident to their objects
INCIDENTAL = {
    "re": re,
    "p": os.path,
    "semver": semver,
    "open": io.open,
    "bisect": bisect.bisect,
    "total_ordering": functools.total_ordering,
}


def test_import_is_silent() -> None:
    """Importing pkutils alone must not warn, even with warnings as errors."""
    cmd = [sys.executable, "-W", "error", "-c", "import pkutils"]
    _ = subprocess.run(cmd, check=True)  # noqa: S603


@pytest.mark.parametrize(
    ("name", "expected", "match"),
    [
        *[(name, getattr(_legacy, name), "is deprecated") for name in HELPERS],
        ("_get_attrs", _legacy._get_attrs, "is deprecated"),
        *[(name, obj, "was never part of") for name, obj in INCIDENTAL.items()],
    ],
)
def test_attribute_access_warns(name: str, expected: object, match: str) -> None:
    """Each pkutils 3.0.2 name warns on access and is the object it always was."""
    with pytest.warns(DeprecationWarning, match=rf"pkutils\.{name} {match}"):
        value = cast("object", getattr(pkutils, name))

    assert value is expected


def test_from_import_warns() -> None:
    """A from-import warns too."""
    with pytest.warns(DeprecationWarning, match="parse_requirements"):
        # testing the import itself, so it must run inside the block
        from pkutils import parse_requirements  # noqa: PLC0415

    assert parse_requirements is _legacy.parse_requirements


def test_star_import_matches_v302() -> None:
    """A star import binds exactly pkutils 3.0.2's names."""
    namespace: dict[str, object] = {}

    # one warning per name; any DeprecationWarning will do
    with pytest.warns(DeprecationWarning):  # noqa: PT030
        # a star import only runs at module level, hence exec
        exec("from pkutils import *", namespace)  # noqa: S102

    # exec adds __builtins__, and the warnings register in __warningregistry__
    assert set(namespace) - {"__builtins__", "__warningregistry__"} == V302_STAR


def test_unknown_attribute() -> None:
    """An unknown attribute raises AttributeError."""
    with pytest.raises(AttributeError, match="no attribute 'missing'"):
        pkutils.missing  # noqa: B018


def test_dir_is_v302() -> None:
    """``dir`` lists exactly pkutils 3.0.2's public names."""
    assert {name for name in dir(pkutils) if not name.startswith("_")} == V302_STAR


def test_version_matches_metadata() -> None:
    """The package version matches the installed distribution's."""
    assert pkutils.__version__ == metadata.version("pkutils")
