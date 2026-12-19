"""pkutils tests."""

import sys
from datetime import date

import pytest

ALPHA = "alpha"
CHANGES_FILE = "CHANGES.rst"
DIST = "dist"
DIST_NAME = "my-pkg"
GIT = "git"
GIT_FATAL = 128  # git's exit code for a fatal error
INIT_FILE = "my_pkg/__init__.py"
LOCK_COMMAND = "lock"
NEW_VERSION = "1.1.0"
PACKAGE = "my_pkg"
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX files")
PROJECT_HEAD = '[project]\nname = "my-pkg"\nversion = "1.0"\n'
PYPROJECT_FILE = "pyproject.toml"
README_FILE = "README.rst"
RUFF = "ruff"
SHORT_VERSION = "1.0"
TODAY = date(2026, 12, 18)
UV = "uv"
VENV_VAR = "VIRTUAL_ENV"
VERSION = "1.0.0"
