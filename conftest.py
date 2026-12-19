"""
Skips collecting the dev tooling where it can't import.

The `manage` runner (and the tests that import it) needs Python 3.11 and the
`manage` dependency group, but the library's test envs run older Pythons
without that group.
"""

from __future__ import annotations

import sys
from importlib.util import find_spec

TOOLING_READY = sys.version_info >= (3, 11) and find_spec("click") is not None

collect_ignore_glob: list[str] = [] if TOOLING_READY else ["manage/*", "tests/manage"]
