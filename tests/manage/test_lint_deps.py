"""Tests the lock reader, hook pin check and rewrite, and deps lint."""

from __future__ import annotations

import re
from contextlib import suppress
from typing import TYPE_CHECKING

import click
import msgspec
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from manage import _lint_deps
from manage._lint_deps import (
    HOOK_CONFIG,
    _gen_hook_pin_issues,
    _gen_hook_pins,
    _gen_invalid_pin_issues,
    _get_locked_version,
    _parse_locked_versions,
    build_pinned_config,
    lint_deps,
    load_locked_versions,
)
from manage._project import Project
from tests import DIST_NAME, PACKAGE, PYPROJECT_FILE, RUFF, SHORT_VERSION, UV, VENV_VAR
from tests.strategies import FLAGS

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from manage._lint_deps import LockedVersions

_PIN_NAMES = st.from_regex(
    r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,6}[A-Za-z0-9])?", fullmatch=True
)

_PIN_VERSIONS = st.from_regex(
    r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}(?:rc[0-9])?", fullmatch=True
)

_HOOK_COUNTS = st.integers(1, 3)
_KEY_COMMENTS = st.sampled_from(["", "  # keep"])
_ITEM_LEADS = st.sampled_from(["          - ", "        - "])

# flow lists can wrap after their opening bracket, between pins, or before the close
_FLOW_OPENS = st.sampled_from([" [", " [\n          "])
_FLOW_SEPARATORS = st.sampled_from([", ", ",\n          "])
_FLOW_CLOSES = st.sampled_from(["]", "\n        ]"])

LOCK = """\
version = 1

[[package]]
name = "my-pkg"
source = { editable = "." }

[[package]]
name = "Ruff"
version = "0.17.7"

[[package]]
name = "zizmor"
version = "1.33.1"

[[package]]
name = "packaging"
version = "26.2"

[[package]]
name = "packaging"
version = "26.4"
"""

CONFIG = """\
repos:
  - repo: local
    hooks:
      - id: ruff
        additional_dependencies: [ruff==0.17.6, 'zizmor==1.33.1']  # keep
        entry: ruff==0.1.0
      - id: block
        additional_dependencies:
          # a comment

          - ruff==0.17.6
          - "packaging==26.2"
        files: x==1.0
      - additional_dependencies: [missing==1.0]
"""

SEVERAL = "packaging is locked at several versions (26.2, 26.4)"
PIN_ISSUES = 4
PINNED = CONFIG.replace("ruff==0.17.6", "ruff==0.17.7")
LOCKED = _parse_locked_versions(LOCK.encode())

MARKER_CONFIG = (
    """additional_dependencies: ["ruff==0.17.7; python_version >= '3.11'"]\n"""
)

EXTRAS_WRAPPED = (
    'additional_dependencies: [\n  "requests[socks]==2.32.0",\n  ruff==0.1\n]\n'
)

EXTRAS_FLOW = "additional_dependencies: ['requests[socks]==2.32.0', ruff==0.1]\n"
EXTRAS_BLOCK = "additional_dependencies:\n  - requests[socks]==2.32.0\n  - ruff==0.1\n"
EXTRAS_PINS = [(1, "requests", "2.32.0"), (1, RUFF, "0.1")]
EXTRAS_WRAPPED_PINS = [(2, "requests", "2.32.0"), (3, RUFF, "0.1")]

# YAML aliases reach the anchored pin again at the same source position
LIST_ANCHOR = """\
hooks:
  - id: a
    additional_dependencies: &ruff [ruff==0.17.7]
  - id: b
    additional_dependencies: *ruff
"""

HOOK_ANCHOR = """\
hooks:
  - &hook {id: a, additional_dependencies: [ruff==0.17.7]}
  - *hook
"""

# the alias leads back to a pin above the first hook's own
EARLIER_ANCHOR = """\
hooks:
  - id: a
    args: &tools [ruff==0.17.7]
    additional_dependencies: [black==0.17.7]  # keep
  - id: b
    additional_dependencies: *tools
"""

PIN_ANCHOR = """\
hooks:
  - id: a
    additional_dependencies: [&formatter "ruff==0.17.7"]
  - id: b
    additional_dependencies: [*formatter]
"""

PIN_TAG = "additional_dependencies: [!!str ruff==0.17.7]\n"

# the pin is on the line after its tag and anchor
WRAPPED_ANCHOR = """\
additional_dependencies:
  - !!str &formatter  # keep
    ruff==0.17.7
"""

# pre-commit installs the parsed value, however the YAML spells it
FOLDED = "additional_dependencies:\n  - &formatter >-\n    ruff==0.17.7\n"
LITERAL = "additional_dependencies:\n  - |\n    ruff==0.17.7\n  - black==0.17.7\n"
LITERAL_PINS = [(3, RUFF, "0.17.7"), (4, "black", "0.17.7")]
LEADING_SPACE = "additional_dependencies: [' ruff==0.17.7']\n"
LEADING_BREAK = 'additional_dependencies: ["\\\n  ruff==0.17.7"]\n'
MARKER_BREAK = """additional_dependencies: ["ruff==0.17.7\n  ; os_name != 'nt'"]\n"""
SPACED = "additional_dependencies: [ruff == 0.17.7]\n"
EXTRA_CLAUSES = "additional_dependencies: ['ruff>=0.1,==0.17.7,!=0.17.6']\n"

NOT_PINS = """\
additional_dependencies:
  - prettier@3.0.0
  - --with ruff==0.1
  - ruff>=0.1
  - ruff; platform_version == '1'
  - ruff @ https://example.com/ruff.whl?a==1
"""

# a blank line in a quoted scalar is a line break in its value
INVALID_PINS = """\
additional_dependencies:
  - 'ruff==1.

    2'
  - "ruff==1.2 # old"
  - ru ff==1.2
  - ruff>=1,==1.2; nope
"""

INVALID_VALUES = [
    (2, "ruff==1.\n2"),
    (5, "ruff==1.2 # old"),
    (6, "ru ff==1.2"),
    (7, "ruff>=1,==1.2; nope"),
]

# these pins aren't in the text as pre-commit reads them
WRAPPED_DOUBLE = 'additional_dependencies:\n  - &formatter "ruff==1.\\\n    2"\n'
WRAPPED_FLOW = 'additional_dependencies: [\n  "ruff==1.\\\n    2"]\n'
WRAPPED_SINGLE = "additional_dependencies:\n  - 'ruff==\n    1.2'\n"
WRAPPED_PLAIN = "additional_dependencies:\n  - ruff==\n    1.2\n"
WRAPPED_FOLDED = "additional_dependencies:\n  - >-\n    ruff==\n    1.2\n"
ESCAPED_NAME = 'additional_dependencies: ["ru\\x66f==1.2"]\n'
ESCAPED_OPERATOR = 'additional_dependencies: ["ruff\\u003d=1.2"]\n'
ESCAPED_VERSION = 'additional_dependencies: ["ruff==1\\x2e2"]\n'

SPLIT_PINS = {
    "double": (WRAPPED_DOUBLE, 2),
    "flow": (WRAPPED_FLOW, 2),
    "single": (WRAPPED_SINGLE, 2),
    "plain": (WRAPPED_PLAIN, 2),
    "folded": (WRAPPED_FOLDED, 3),
    "escaped-name": (ESCAPED_NAME, 1),
    "escaped-operator": (ESCAPED_OPERATOR, 1),
    "escaped-version": (ESCAPED_VERSION, 1),
}

EARLIER_ANCHOR_PINS = [(3, RUFF, "0.17.7"), (4, "black", "0.17.7")]

WRAPPED = """\
      - additional_dependencies: [  # was a==0.1
          ruff==0.17.6,
          # zizmor==1.0
          zizmor==1.33.1, packaging==26.2
        ]  # b==2
        entry: tool==9.9
"""

CONFIG_PINS = [
    (5, RUFF, "0.17.6"),
    (5, "zizmor", "1.33.1"),
    (11, RUFF, "0.17.6"),
    (12, "packaging", "26.2"),
    (14, "missing", SHORT_VERSION),
]

WRAPPED_PINS = [
    (2, RUFF, "0.17.6"),
    (4, "zizmor", "1.33.1"),
    (4, "packaging", "26.2"),
]


def _make_project(root: Path, config: str | None = CONFIG) -> Project:
    _ = (root / "uv.lock").write_text(LOCK)

    if config is not None:
        _ = (root / ".pre-commit-config.yaml").write_text(config)

    return Project(root, root / PYPROJECT_FILE, DIST_NAME, PACKAGE, SHORT_VERSION)


def test_parse_locked_versions_groups_by_canonical_name() -> None:
    """Keys by canonical name, keeps every version, and skips unversioned sources."""
    expected = {
        RUFF: ["0.17.7"],
        "zizmor": ["1.33.1"],
        "packaging": ["26.2", "26.4"],
    }
    assert _parse_locked_versions(LOCK.encode()) == expected


@pytest.mark.parametrize(
    "lock",
    [
        "package = 1\n",
        "package = [1]\n",
        '[[package]]\nversion = "1.0"\n',
    ],
)
def test_load_locked_versions_rejects_a_malformed_lock(
    tmp_path: Path, lock: str
) -> None:
    """Raises on a non-list, non-table entry, or entry without a name."""
    lockfile = tmp_path / "uv.lock"
    _ = lockfile.write_text(lock)
    match = f"{re.escape(str(lockfile))} has a malformed"

    with pytest.raises(click.ClickException, match=match):
        _ = load_locked_versions(lockfile)


def test_parse_locked_versions_reads_an_empty_lock() -> None:
    """Reads a lock without packages as empty."""
    assert _parse_locked_versions(b"version = 1\n") == {}


def test_load_locked_versions_reads_a_missing_lock_as_empty(tmp_path: Path) -> None:
    """Reads no versions from a project that has no lock yet."""
    assert load_locked_versions(tmp_path / "uv.lock") == {}


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("missing", "missing is not in uv.lock"),
        (DIST_NAME, "my-pkg is not in uv.lock"),
        ("packaging", r"packaging is locked at several versions \(26.2, 26.4\)"),
    ],
)
def test_get_locked_version_needs_one_version(name: str, message: str) -> None:
    """Raises when the package is absent, unversioned, or locked more than once."""
    with pytest.raises(click.ClickException, match=message):
        _ = _get_locked_version(LOCKED, name)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (CONFIG, CONFIG_PINS),
        (WRAPPED, WRAPPED_PINS),
        ("  additional_dependencies: [\n    ruff==0.1]\n", [(2, RUFF, "0.1")]),
        (MARKER_CONFIG, [(1, RUFF, "0.17.7")]),
        (EXTRAS_WRAPPED, EXTRAS_WRAPPED_PINS),
        (EXTRAS_FLOW, EXTRAS_PINS),
        (EXTRAS_BLOCK, EXTRAS_WRAPPED_PINS),
        (LIST_ANCHOR, [(3, RUFF, "0.17.7")]),
        (HOOK_ANCHOR, [(2, RUFF, "0.17.7")]),
        (EARLIER_ANCHOR, EARLIER_ANCHOR_PINS),
        (PIN_ANCHOR, [(3, RUFF, "0.17.7")]),
        (PIN_TAG, [(1, RUFF, "0.17.7")]),
        (WRAPPED_ANCHOR, [(3, RUFF, "0.17.7")]),
        (FOLDED, [(3, RUFF, "0.17.7")]),
        (LITERAL, LITERAL_PINS),
        (LEADING_SPACE, [(1, RUFF, "0.17.7")]),
        (LEADING_BREAK, [(2, RUFF, "0.17.7")]),
        (MARKER_BREAK, [(1, RUFF, "0.17.7")]),
        (SPACED, [(1, RUFF, "0.17.7")]),
        (EXTRA_CLAUSES, [(1, RUFF, "0.17.7")]),
        (NOT_PINS, []),
    ],
    ids=[
        "one-line",
        "wrapped",
        "wrapped-close",
        "marker",
        "extras-wrapped",
        "extras-one-line",
        "extras-block",
        "list-anchor",
        "hook-anchor",
        "earlier-anchor",
        "pin-anchor",
        "pin-tag",
        "wrapped-anchor",
        "folded",
        "literal",
        "leading-space",
        "leading-break",
        "marker-break",
        "spaced",
        "extra-clauses",
        "not-pins",
    ],
)
def test_gen_hook_pins_reads_flow_and_block_lists(
    config: str, expected: list[tuple[int, str, str]]
) -> None:
    """Reads pins in flow lists (even wrapped ones) and block lists only."""
    pins = [(pin.lineno, pin.name, pin.version) for pin in _gen_hook_pins(config)]
    assert pins == expected


@pytest.mark.parametrize(
    ("config", "lineno"), SPLIT_PINS.values(), ids=SPLIT_PINS.keys()
)
def test_gen_hook_pins_reads_the_parsed_value(config: str, lineno: int) -> None:
    """Reads a pin that its YAML wraps or escapes."""
    pins = [(pin.lineno, pin.name, pin.version) for pin in _gen_hook_pins(config)]
    assert pins == [(lineno, RUFF, "1.2")]


def test_gen_hook_pins_rejects_invalid_yaml() -> None:
    """Raises on a config that isn't YAML instead of guessing at its pins."""
    with pytest.raises(click.ClickException, match="isn't valid YAML"):
        _ = list(_gen_hook_pins("additional_dependencies: [ruff==0.1\n"))


def test_build_pinned_config_keeps_other_text() -> None:
    """Rewrites only the stale pins."""
    config = CONFIG.replace("packaging==26.2", "zizmor==1.0").replace(
        "missing==1.0", "Ruff==0.1"
    )
    expected = PINNED.replace("packaging==26.2", "zizmor==1.33.1").replace(
        "missing==1.0", "Ruff==0.17.7"
    )
    pinned = build_pinned_config(config, LOCKED)
    assert pinned == expected
    assert build_pinned_config(pinned, LOCKED) == pinned


@pytest.mark.parametrize(
    "config",
    [
        MARKER_CONFIG,
        LIST_ANCHOR,
        HOOK_ANCHOR,
        EARLIER_ANCHOR,
        PIN_ANCHOR,
        PIN_TAG,
        WRAPPED_ANCHOR,
        FOLDED,
        LITERAL,
        LEADING_SPACE,
        LEADING_BREAK,
        MARKER_BREAK,
        SPACED,
        EXTRA_CLAUSES,
    ],
    ids=[
        "marker",
        "list-anchor",
        "hook-anchor",
        "earlier-anchor",
        "pin-anchor",
        "pin-tag",
        "wrapped-anchor",
        "folded",
        "literal",
        "leading-space",
        "leading-break",
        "marker-break",
        "spaced",
        "extra-clauses",
    ],
)
def test_build_pinned_config_upgrades_a_pin_once(config: str) -> None:
    """Upgrades only the version, once, however the YAML spells or repeats the pin."""
    pinned = build_pinned_config(config, {RUFF: ["0.17.8"], "black": ["0.17.8"]})
    assert pinned == config.replace("0.17.7", "0.17.8")


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ("&a  # ruff==1.2\n    ruff==1.2", "&a  # ruff==1.2\n    ruff==2"),
        (">-  # ruff==1.2\n    ruff==1.2", ">-  # ruff==1.2\n    ruff==2"),
        ("ruff===1.2", "ruff==2"),
        ("ruff==1.*", "ruff==2"),
    ],
    ids=["anchor-comment", "header-comment", "arbitrary-equality", "wildcard"],
)
def test_build_pinned_config_rewrites_only_the_pin(item: str, expected: str) -> None:
    """Keeps a comment that looks like the pin, and makes any exact pin a plain one."""
    head = "additional_dependencies:\n  - "
    pinned = build_pinned_config(f"{head}{item}\n", {RUFF: ["2"]})
    assert pinned == f"{head}{expected}\n"


@pytest.mark.parametrize(
    ("config", "lineno"), SPLIT_PINS.values(), ids=SPLIT_PINS.keys()
)
def test_build_pinned_config_refuses_a_stale_split_pin(
    config: str, lineno: int
) -> None:
    """Names a stale pin it can't rewrite in place, but accepts a current one."""
    match = rf"{re.escape(HOOK_CONFIG)}:{lineno}: .* \(write the pin on one line"

    with pytest.raises(click.ClickException, match=match):
        _ = build_pinned_config(config, {RUFF: ["2"]})

    assert build_pinned_config(config, {RUFF: ["1.2"]}) == config


@pytest.mark.parametrize("clause", ["<2", "!=2", "==1.2", "~=1.0"])
@pytest.mark.parametrize("version", ["1.2", "2"], ids=["stale", "current"])
def test_build_pinned_config_refuses_a_contradictory_pin(
    version: str, clause: str
) -> None:
    """Names a pin whose other clauses rule out the locked version."""
    config = f"additional_dependencies: ['ruff=={version},{clause}']\n"
    match = (
        rf"{re.escape(HOOK_CONFIG)}:1: .* ruff==2,{clause}, which contradicts itself"
    )

    with pytest.raises(click.ClickException, match=match):
        _ = build_pinned_config(config, {RUFF: ["2"]})


def test_build_pinned_config_raises_for_an_unlocked_pin() -> None:
    """Refuses to guess a version for a tool the lock doesn't hold once."""
    config = "    additional_dependencies: [missing==1.0]\n"

    with pytest.raises(click.ClickException, match=r"missing is not in uv\.lock"):
        _ = build_pinned_config(config, LOCKED)


def test_gen_hook_pin_issues_reports_each_drift() -> None:
    """Reports stale, multiply-locked, and unlocked pins with their lines."""
    issues = _gen_hook_pin_issues(LOCKED, "hooks.yaml", *_gen_hook_pins(CONFIG))
    assert list(issues) == [
        "hooks.yaml:5: hook pins ruff==0.17.6 but uv.lock has 0.17.7",
        "hooks.yaml:11: hook pins ruff==0.17.6 but uv.lock has 0.17.7",
        f"hooks.yaml:12: hook pins packaging==26.2 but {SEVERAL}",
        "hooks.yaml:14: hook pins missing==1.0 but missing is not in uv.lock",
    ]


def test_gen_hook_pin_issues_agrees_with_the_rewrite() -> None:
    """Accepts a config the rewrite produced."""
    config = "    additional_dependencies: [ruff==0.1, zizmor==0.1]\n"
    pins = _gen_hook_pins(build_pinned_config(config, LOCKED))
    assert list(_gen_hook_pin_issues(LOCKED, "hooks.yaml", *pins)) == []


def test_gen_hook_pin_issues_reports_a_contradictory_pin() -> None:
    """Flags a pin at the locked version only when its other clauses exclude it."""
    config = "additional_dependencies: ['ruff==2,<2', 'ruff==2,>1', ruff==2rc1]\n"
    pins = _gen_hook_pins(config)
    first, second, last = pins
    issue = "hooks.yaml:1: hook pins ruff==2,<2, which contradicts itself"
    issues = _gen_hook_pin_issues({RUFF: ["2"]}, "hooks.yaml", first, second)
    assert list(issues) == [issue]
    assert list(_gen_hook_pin_issues({RUFF: ["2rc1"]}, "hooks.yaml", last)) == []


def test_gen_invalid_pin_issues_reports_only_broken_pins() -> None:
    """Flags pins pip would reject, but no flag, URL, or Node package."""
    issues = [
        f"hooks.yaml:{lineno}: hook pins {value!r}, which isn't a valid requirement"
        for lineno, value in INVALID_VALUES
    ]
    assert list(_gen_invalid_pin_issues(INVALID_PINS, "hooks.yaml")) == issues
    assert list(_gen_invalid_pin_issues(NOT_PINS, "hooks.yaml")) == []
    assert list(_gen_invalid_pin_issues(CONFIG, "hooks.yaml")) == []


class _FakeRun:
    def __init__(self, codes: Mapping[str, int]) -> None:
        self.codes: Mapping[str, int] = codes
        self.calls: list[tuple[tuple[str, ...], Mapping[str, str] | None, Path | None]]
        self.calls = []

    def __call__(
        self,
        *args: str,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> int:
        self.calls.append((args, env, cwd))
        return self.codes.get(args[0], 0)


@pytest.mark.parametrize(
    ("config", "codes", "expected"),
    [
        (CONFIG, {}, True),
        (None, {}, False),
        (None, {UV: 2}, True),
        (None, {"deptry": 3}, True),
    ],
    ids=["pin-issues", "clean", "lock-fails", "deptry-fails"],
)
def test_lint_deps_runs_every_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: str | None,
    codes: Mapping[str, int],
    expected: bool,  # noqa: FBT001
) -> None:
    """Fails on a failed tool or a pin issue, but runs all checks."""
    project = _make_project(tmp_path, config)
    fake = _FakeRun(codes)
    monkeypatch.setattr(_lint_deps, "run", fake)
    monkeypatch.setenv(VENV_VAR, "/elsewhere")
    result = lint_deps(project)
    assert result.failed is expected
    (lock_args, lock_env, lock_cwd), (deptry_args, _, deptry_cwd) = fake.calls
    assert lock_args == (UV, "lock", "--check")
    assert lock_env is not None
    assert VENV_VAR not in lock_env
    assert deptry_args == ("deptry", ".")
    assert lock_cwd == deptry_cwd == tmp_path
    assert len(result.lines) == (PIN_ISSUES if config else 0)


def test_lint_deps_names_the_config_in_pin_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names each pin issue by the project's hook config path and line."""
    project = _make_project(tmp_path)
    monkeypatch.setattr(_lint_deps, "run", _FakeRun({}))
    config = tmp_path / ".pre-commit-config.yaml"
    issue = "hook pins ruff==0.17.6 but uv.lock has 0.17.7"
    assert lint_deps(project).lines[0] == f"{config}:5: {issue}"


def test_lint_deps_fails_on_an_invalid_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails on a broken pin even when the config has no valid ones."""
    project = _make_project(tmp_path, INVALID_PINS)
    monkeypatch.setattr(_lint_deps, "run", _FakeRun({}))
    result = lint_deps(project)
    assert result.failed
    assert len(result.lines) == len(INVALID_VALUES)


def test_lint_deps_skips_the_lock_without_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never reads the lock for a config without pins, even a malformed one."""
    project = _make_project(tmp_path, "repos: []\n")
    _ = (project.root / "uv.lock").write_text("package = 1\n")
    monkeypatch.setattr(_lint_deps, "run", _FakeRun({}))
    assert lint_deps(project).lines == ()


def test_lint_deps_reports_pins_without_a_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reports each pin as unlocked when the project has no lock yet."""
    config = tmp_path / ".pre-commit-config.yaml"
    _ = config.write_text("    additional_dependencies: [ruff==0.1]\n")
    project = Project(
        tmp_path, tmp_path / PYPROJECT_FILE, DIST_NAME, PACKAGE, SHORT_VERSION
    )
    monkeypatch.setattr(_lint_deps, "run", _FakeRun({}))
    issue = "hook pins ruff==0.1 but ruff is not in uv.lock"
    assert lint_deps(project).lines == (f"{config}:1: {issue}",)


@st.composite
def _hook_configs(
    draw: st.DrawFn,
) -> tuple[list[str], list[str], list[str], LockedVersions]:
    """Selects config text around its pin versions, the pins, and a lock."""
    pieces: list[str] = []
    names: list[str] = []
    text = "repos:\n  - repo: local\n    hooks:\n"

    # Each hook pins in a flow list or a block list (whose items sit at the key's
    # column or deeper), then has a pin-like entry. A hook whose first key is the list
    # can have a pin-like sibling hook right after the list.
    for index in range(draw(_HOOK_COUNTS)):
        quotes = st.sampled_from(["", "'", '"'])
        quoted_pins = st.tuples(_PIN_NAMES, quotes)
        pin_lists = st.lists(quoted_pins, min_size=1, max_size=3)
        pins = draw(pin_lists)
        lookalikes = st.builds("  # was {}=={}".format, _PIN_NAMES, _PIN_VERSIONS)
        comment = draw(_KEY_COMMENTS | lookalikes)
        flow, led = draw(FLAGS), draw(FLAGS)
        item = draw(_ITEM_LEADS)
        opening = draw(_FLOW_OPENS)
        separator = draw(_FLOW_SEPARATORS)
        closing = draw(_FLOW_CLOSES)

        text += "      - " if led else f"      - id: hook{index}\n        "
        text += "additional_dependencies:"
        text += opening if flow else f"{comment}\n"

        for position, (name, quote) in enumerate(pins):
            lead = (separator if position else "") if flow else item
            pieces.append(f"{text}{lead}{quote}{name}==")
            names.append(name)
            text = quote if flow else f"{quote}{comment}\n"

        text += f"{closing}{comment}\n" if flow else ""
        text += "      - entry: x==1.0\n" if led else "        entry: tool==9.9\n"

    old = [draw(_PIN_VERSIONS) for _ in names]
    canonical = dict.fromkeys(map(canonicalize_name, names))
    locked: LockedVersions = {name: [draw(_PIN_VERSIONS)] for name in canonical}
    return [*pieces, text], names, old, locked


def _gen_requirement_pins(*values: str) -> Iterator[tuple[str, str]]:
    """Reads each requirement value's exact version."""
    for value in values:
        with suppress(InvalidRequirement):
            requirement = Requirement(value)

            for specifier in requirement.specifier:
                yield requirement.name, specifier.version


class _Loaded(msgspec.Struct):
    node: dict[str, object] | list[object] | str | None


def _gen_loaded_pins(node: object) -> Iterator[tuple[str, str]]:
    """Finds the pins in a loaded config by their parsed values, without the matcher."""
    loaded = msgspec.convert({"node": node}, _Loaded).node

    if isinstance(loaded, dict):
        for key, value in loaded.items():
            if key == "additional_dependencies":
                yield from _gen_requirement_pins(*msgspec.convert(value, list[str]))
            else:
                yield from _gen_loaded_pins(value)
    elif isinstance(loaded, list):
        for item in loaded:
            yield from _gen_loaded_pins(item)


@given(_hook_configs())
@example(
    (
        ["    additional_dependencies: [ruff==", "]\n"],
        [RUFF],
        ["0.1"],
        {RUFF: ["0.17.7"]},
    )
)
@example(
    (
        ["additional_dependencies:\n  - Ruff==", "\n  - 'ruff==", "'\n"],
        ["Ruff", RUFF],
        ["0.1", "0.2"],
        {RUFF: ["0.3"]},
    )
)
@example(
    (
        ["    additional_dependencies: [ruff==", "]  # was ruff==0.1\n"],
        [RUFF],
        ["0.1"],
        {RUFF: ["0.17.7"]},
    )
)
@example(
    (
        ["  - additional_dependencies:\n    - ruff==", "\n  - entry: x==1.0\n"],
        [RUFF],
        ["0.1"],
        {RUFF: ["0.2"]},
    )
)
@example(
    (
        ['additional_dependencies: ["a #b", ruff==', "]  # c==2\n"],
        [RUFF],
        ["0.1"],
        {RUFF: ["0.2"]},
    )
)
@example(
    (
        ["    additional_dependencies: [a#b==1, a'b==1, xruff==", "]\n"],
        ["xruff"],
        ["0.1"],
        {"xruff": ["0.2"]},
    )
)
@example(
    (
        ['additional_dependencies: [\n  "requests[socks]==', '",\n  ruff==', "\n]\n"],
        ["requests", RUFF],
        ["2.32.0", "0.1"],
        {"requests": ["2.33.0"], RUFF: ["0.2"]},
    )
)
def test_build_pinned_config_round_trips(
    case: tuple[list[str], list[str], list[str], LockedVersions],
) -> None:
    """Rewritten pins load, and are read back, as the locked versions."""
    pieces, names, old, locked = case
    new = [locked[canonicalize_name(name)][0] for name in names]
    source = "".join(map("".join, zip(pieces, [*old, ""], strict=True)))
    pinned = build_pinned_config(source, locked)
    assert pinned == "".join(map("".join, zip(pieces, [*new, ""], strict=True)))
    expected = list(zip(names, new, strict=True))
    pins = _gen_loaded_pins(msgspec.yaml.decode(pinned, type=object))
    assert list(pins) == expected
    assert [(pin.name, pin.version) for pin in _gen_hook_pins(pinned)] == expected
