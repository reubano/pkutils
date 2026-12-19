"""
Python packaging utilities.

The setup.py helpers of earlier releases (``parse_requirements``, ``read``,
``get_status``, ...) still work but are deprecated: accessing one raises a
DeprecationWarning. Declare project metadata statically in pyproject.toml instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import re
    from bisect import bisect
    from functools import total_ordering
    from io import open  # noqa: A004, UP029 - pkutils.open was io.open
    from os import path as p

    import semver

    from ._legacy import (
        LICENSES,
        STATUSES,
        Dictlike,
        Version,
        get_dl_url,
        get_license,
        get_status,
        get_url,
        get_user,
        parse_module,
        parse_requirements,
        read,
    )

__version__ = "3.0.2"

__author__ = "Reuben Cummings"
__description__ = "Python packaging utility library"
__email__ = "reubano@gmail.com"
__license__ = "MIT"
__copyright__ = "Copyright 2015 Reuben Cummings"

# pkutils._legacy provides 3.0.2's star-import names on first access
__all__ = [
    "LICENSES",
    "STATUSES",
    "Dictlike",
    "Version",
    "bisect",
    "get_dl_url",
    "get_license",
    "get_status",
    "get_url",
    "get_user",
    "open",
    "p",
    "parse_module",
    "parse_requirements",
    "re",
    "read",
    "semver",
    "total_ordering",
]

# each lazily served name: its module, and for the names pkutils only exposed by
# accident (its old module imports), how to import it instead
_SOURCES: dict[str, tuple[str, str | None]] = {
    **dict.fromkeys(__all__, ("pkutils._legacy", None)),
    "_get_attrs": ("pkutils._legacy", None),
    "re": ("pkutils._legacy", "import re"),
    "p": ("pkutils._legacy", "from os import path"),
    "semver": ("pkutils._legacy", "import semver"),
    "open": ("io", "use the open builtin"),
    "bisect": ("pkutils._legacy", "from bisect import bisect"),
    "total_ordering": ("pkutils._legacy", "from functools import total_ordering"),
}


def __getattr__(name: str) -> object:
    """
    Gets a deprecated pkutils 3.0.2 name and warns about the deprecation.

    Args:
        name: The attribute name.

    Returns:
        The ``pkutils._legacy`` helper (or the accidently exposed module/function
            ``name``).

    Raises:
        AttributeError: If ``name`` isn't a pkutils 3.0.2 name.
    """
    if name in _SOURCES:
        # Lazy imports since pkutils must not load the legacy helpers.
        import typing  # noqa: PLC0415
        import warnings  # noqa: PLC0415
        from importlib import import_module  # noqa: PLC0415

        module, instead = _SOURCES[name]

        if instead:
            msg = (
                f"pkutils.{name} was never part of pkutils' API and is removed in "
                f"pkutils 4. {instead} directly."
            )
        else:
            msg = (
                f"pkutils.{name} is deprecated and will get no new features. Declare "
                "project metadata statically in pyproject.toml instead."
            )

        warnings.warn(msg, DeprecationWarning, stacklevel=2)
        return typing.cast("object", getattr(import_module(module), name))  # noqa: TID251

    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    """
    Lists the module attributes, including the lazily served names.

    Returns:
        The sorted attribute names.
    """
    # the typing imports aren't part of the module's surface
    typing_names = {"annotations", "TYPE_CHECKING"}
    return sorted((set(globals()) - typing_names) | set(_SOURCES))
