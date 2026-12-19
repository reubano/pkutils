"""Provides the fixtures the manage tests share."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from manage._project import Project
from tests import DIST_NAME, PYPROJECT_FILE, SHORT_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


@pytest.fixture
def make_project() -> Callable[..., Project]:
    """Gets the builder for a project rooted at a folder (it writes no files)."""

    def make(
        root: Path, name: str = DIST_NAME, version: str = SHORT_VERSION
    ) -> Project:
        import_name = name.replace("-", "_")
        return Project(root, root / PYPROJECT_FILE, name, import_name, version)

    return make
