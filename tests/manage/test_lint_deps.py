"""Tests the lock reader, hook pin check and rewrite, and deps lint."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import click
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from packaging.utils import canonicalize_name

from manage import _lint_deps
from manage._lint_deps import (
    build_pinned_config,
    gen_hook_pin_issues,
    gen_hook_pins,
    get_locked_version,
    lint_deps,
    load_locked_versions,
    parse_locked_versions,
)
from manage._project import Project
from tests.strategies import FLAGS

if TYPE_CHECKING:
    from collections.abc import Mapping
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
LOCKED = parse_locked_versions(LOCK.encode())

MARKER_CONFIG = (
    """additional_dependencies: ["ruff==0.17.7; python_version >= '3.11'"]\n"""
)

WRAPPED = """\
      - additional_dependencies: [  # was a==0.1
          ruff==0.17.6,
          # zizmor==1.0
          zizmor==1.33.1, packaging==26.2
        ]  # b==2
        entry: tool==9.9
"""

CONFIG_PINS = [
    (5, "ruff", "0.17.6"),
    (5, "zizmor", "1.33.1"),
    (11, "ruff", "0.17.6"),
    (12, "packaging", "26.2"),
    (14, "missing", "1.0"),
]

WRAPPED_PINS = [
    (2, "ruff", "0.17.6"),
    (4, "zizmor", "1.33.1"),
    (4, "packaging", "26.2"),
]


def _make_project(root: Path, config: str | None = CONFIG) -> Project:
    _ = (root / "uv.lock").write_text(LOCK)

    if config is not None:
        _ = (root / ".pre-commit-config.yaml").write_text(config)

    return Project(root, root / "pyproject.toml", "my-pkg", "my_pkg", "1.0")


def test_parse_locked_versions_groups_by_canonical_name() -> None:
    """Keys by canonical name, keeps every version, and skips unversioned sources."""
    expected = {
        "ruff": ["0.17.7"],
        "zizmor": ["1.33.1"],
        "packaging": ["26.2", "26.4"],
    }
    assert parse_locked_versions(LOCK.encode()) == expected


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
    assert parse_locked_versions(b"version = 1\n") == {}


def test_load_locked_versions_reads_a_missing_lock_as_empty(tmp_path: Path) -> None:
    """Reads no versions from a project that has no lock yet."""
    assert load_locked_versions(tmp_path / "uv.lock") == {}


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("missing", "missing is not in uv.lock"),
        ("my-pkg", "my-pkg is not in uv.lock"),
        ("packaging", r"packaging is locked at several versions \(26.2, 26.4\)"),
    ],
)
def test_get_locked_version_needs_one_version(name: str, message: str) -> None:
    """Raises when the package is absent, unversioned, or locked more than once."""
    with pytest.raises(click.ClickException, match=message):
        _ = get_locked_version(LOCKED, name)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (CONFIG, CONFIG_PINS),
        (WRAPPED, WRAPPED_PINS),
        ("  additional_dependencies: [\n    ruff==0.1]\n", [(2, "ruff", "0.1")]),
        (MARKER_CONFIG, [(1, "ruff", "0.17.7")]),
    ],
    ids=["one-line", "wrapped", "wrapped-close", "marker"],
)
def test_gen_hook_pins_reads_flow_and_block_lists(
    config: str, expected: list[tuple[int, str, str]]
) -> None:
    """Reads pins in flow lists (even wrapped ones) and block lists only."""
    pins = [(pin.lineno, pin.name, pin.version) for pin in gen_hook_pins(config)]
    assert pins == expected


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


def test_build_pinned_config_keeps_a_marker() -> None:
    """Upgrades a pin that has an environment marker."""
    pinned = build_pinned_config(MARKER_CONFIG, {"ruff": ["0.17.8"]})
    assert pinned == MARKER_CONFIG.replace("0.17.7", "0.17.8")


def test_build_pinned_config_raises_for_an_unlocked_pin() -> None:
    """Refuses to guess a version for a tool the lock doesn't hold once."""
    config = "    additional_dependencies: [missing==1.0]\n"
    with pytest.raises(click.ClickException, match=r"missing is not in uv\.lock"):
        _ = build_pinned_config(config, LOCKED)


def test_gen_hook_pin_issues_reports_each_drift() -> None:
    """Reports stale, multiply-locked, and unlocked pins with their lines."""
    issues = gen_hook_pin_issues(LOCKED, "hooks.yaml", *gen_hook_pins(CONFIG))
    assert list(issues) == [
        "hooks.yaml:5: hook pins ruff==0.17.6 but uv.lock has 0.17.7",
        "hooks.yaml:11: hook pins ruff==0.17.6 but uv.lock has 0.17.7",
        f"hooks.yaml:12: hook pins packaging==26.2 but {SEVERAL}",
        "hooks.yaml:14: hook pins missing==1.0 but missing is not in uv.lock",
    ]


def test_gen_hook_pin_issues_agrees_with_the_rewrite() -> None:
    """Accepts a config the rewrite produced."""
    config = "    additional_dependencies: [ruff==0.1, zizmor==0.1]\n"
    pins = gen_hook_pins(build_pinned_config(config, LOCKED))
    assert list(gen_hook_pin_issues(LOCKED, "hooks.yaml", *pins)) == []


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
        (None, {"uv": 2}, True),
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
    monkeypatch.setenv("VIRTUAL_ENV", "/elsewhere")
    result = lint_deps(project)
    assert result.failed is expected
    (lock_args, lock_env, lock_cwd), (deptry_args, _, deptry_cwd) = fake.calls
    assert lock_args == ("uv", "lock", "--check")
    assert lock_env is not None
    assert "VIRTUAL_ENV" not in lock_env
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
    project = Project(tmp_path, tmp_path / "pyproject.toml", "my-pkg", "my_pkg", "1.0")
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


@given(_hook_configs())
@example(
    (
        ["    additional_dependencies: [ruff==", "]\n"],
        ["ruff"],
        ["0.1"],
        {"ruff": ["0.17.7"]},
    )
)
@example(
    (
        ["additional_dependencies:\n  - Ruff==", "\n  - 'ruff==", "'\n"],
        ["Ruff", "ruff"],
        ["0.1", "0.2"],
        {"ruff": ["0.3"]},
    )
)
@example(
    (
        ["    additional_dependencies: [ruff==", "]  # was ruff==0.1\n"],
        ["ruff"],
        ["0.1"],
        {"ruff": ["0.17.7"]},
    )
)
@example(
    (
        ["  - additional_dependencies:\n    - ruff==", "\n  - entry: x==1.0\n"],
        ["ruff"],
        ["0.1"],
        {"ruff": ["0.2"]},
    )
)
@example(
    (
        ['additional_dependencies: ["a #b", ruff==', "]  # c==2\n"],
        ["ruff"],
        ["0.1"],
        {"ruff": ["0.2"]},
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
def test_build_pinned_config_round_trips(
    case: tuple[list[str], list[str], list[str], LockedVersions],
) -> None:
    """Rewritten pins read back as the locked versions."""
    pieces, names, old, locked = case
    new = [locked[canonicalize_name(name)][0] for name in names]
    source = "".join(map("".join, zip(pieces, [*old, ""], strict=True)))
    pinned = build_pinned_config(source, locked)
    assert pinned == "".join(map("".join, zip(pieces, [*new, ""], strict=True)))
    pins = [(pin.name, pin.version) for pin in gen_hook_pins(pinned)]
    assert pins == list(zip(names, new, strict=True))
