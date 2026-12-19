"""The deprecated setup.py helpers stay importable from the top-level package."""

import subprocess
import sys

import pytest

import pkutils
from pkutils import _legacy

# the setup.py helpers pkutils 3.0.2 exported
HELPERS = (
    "LICENSES",
    "STATUSES",
    "Dictlike",
    "Version",
    "get_dl_url",
    "get_license",
    "get_status",
    "get_url",
    "get_user",
    "parse_module",
    "parse_requirements",
    "read",
)


def test_import_is_silent():
    """Importing pkutils alone must not warn, even with warnings as errors."""
    cmd = [sys.executable, "-W", "error", "-c", "import pkutils"]
    subprocess.run(cmd, check=True)


@pytest.mark.parametrize("name", HELPERS)
def test_attribute_access_warns(name):
    with pytest.warns(DeprecationWarning, match=f"pkutils.{name} is deprecated"):
        value = getattr(pkutils, name)

    assert value is getattr(_legacy, name)


def test_from_import_warns():
    with pytest.warns(DeprecationWarning, match="parse_requirements"):
        from pkutils import parse_requirements

    assert parse_requirements is _legacy.parse_requirements


def test_star_import_resolves_every_helper():
    namespace = {}

    with pytest.warns(DeprecationWarning):
        exec("from pkutils import *", namespace)

    assert set(HELPERS) <= set(namespace)


def test_unknown_attribute():
    with pytest.raises(AttributeError, match="no attribute 'missing'"):
        pkutils.missing  # noqa: B018


def test_dir_lists_helpers():
    assert set(HELPERS) <= set(dir(pkutils))
