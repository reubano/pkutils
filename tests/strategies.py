"""Shared Hypothesis strategies."""

from __future__ import annotations

from hypothesis import strategies as st

_FILE_STEMS = st.from_regex(r"(?:[a-z]{1,3}/){0,2}[a-z_]{1,4}", fullmatch=True)

_FILE_SUFFIXES = st.sampled_from(
    ["", ".py", ".pyi", ".PY", ".rst", ".yml", ".yaml", ".txt", ".py.txt"]
)

FLAGS = st.booleans()
LINE_BREAKS = st.sampled_from(["\n", "\r\n"])
FILE_NAMES = st.builds("{}{}".format, _FILE_STEMS, _FILE_SUFFIXES)
FILE_LISTS = st.lists(FILE_NAMES)
DATES = st.dates()
EMPTY_TEXT = st.just("")
TEXTS = st.text()
