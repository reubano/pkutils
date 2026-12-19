"""Upgrades the locked dependencies, hook pins, and dev environment."""

import os
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

import click

from ._files import FileContents, read_path, write_files
from ._lint_bounds import gen_cap_issues
from ._lint_deps import (
    HOOK_CONFIG,
    LOCKFILE,
    LockedVersions,
    build_pinned_config,
    load_locked_versions,
)
from ._project import Project, get_today, load_config, load_project
from ._run import VENV_VAR, run, strip_venv

_STAMP = ".cache/upgrade-stamp"
_VENV = ".venv"


def _gen_upgrades(before: LockedVersions, after: LockedVersions) -> Iterator[str]:
    """
    Describes each package whose locked versions changed.

    Args:
        before: Each canonical name's locked versions before the upgrade.
        after: The same after the upgrade.

    Yields:
        Changes (``name old -> new``), in name order.

    Examples:
        >>> before = {"ruff": ["0.17.6"], "click": ["8.5.1"]}
        >>> list(_gen_upgrades(before, {"ruff": ["0.17.7"], "click": ["8.5.1"]}))
        ['ruff 0.17.6 -> 0.17.7']
    """
    for name in sorted({*before, *after}):
        old, new = before.get(name, []), after.get(name, [])

        if old != new:
            old_text = ", ".join(old) or "(none)"
            new_text = ", ".join(new) or "(none)"
            yield f"{name} {old_text} -> {new_text}"


def _load_locked(project: Project) -> LockedVersions:
    """Loads the locked versions, or none when there's no lock yet."""
    return load_locked_versions(project.root / LOCKFILE)


def _build_hook_pins(config: Path, source: str, locked: LockedVersions) -> FileContents:
    """Builds the hook config that ``source`` pinned to ``locked``."""
    pinned = build_pinned_config(source, locked)
    return {config: pinned} if pinned != source else {}


def _exit_on_failure(
    returncode: int, *, sync: bool = False, report_error: Callable[[str], None]
) -> None:
    """Stops the command with ``returncode`` when ``uv lock`` or ``uv sync`` failed."""
    if returncode:
        action = "uv sync" if sync else "uv lock"
        report_error(f"{action} failed with exit code {returncode}")
        raise click.exceptions.Exit(returncode)


def _upgrade(
    project: Project,
    *packages: str,
    sync: bool,
    report: Callable[[str], None],
    report_error: Callable[[str], None],
) -> None:
    """
    Relocks, repins the hooks, syncs the dev environment, and warns about caps.

    Args:
        project: The project to upgrade.
        packages: The packages to upgrade (default: all).

    Keyword Args:
        sync: Whether to sync the dev environment to the new lock.
        report: Shows a progress line.
        report_error: Shows why a step failed.

    Raises:
        Exit: When ``uv lock`` or ``uv sync`` fails.
    """
    root = project.root
    before = _load_locked(project)
    upgrades = [f"--upgrade-package={name}" for name in packages] or ["--upgrade"]

    # uv would otherwise warn about (or act on) whichever venv the caller activated
    env = strip_venv(os.environ)
    locked = run("uv", "lock", *upgrades, env=env, cwd=root)
    _exit_on_failure(locked, report_error=report_error)
    after = _load_locked(project)
    changes = _gen_upgrades(before, after)

    for line in list(changes) or ["No locked versions changed"]:
        report(line)

    config = root / HOOK_CONFIG
    text = read_path(config, missing_ok=True)

    if pins := _build_hook_pins(config, text, after):
        write_files(pins)
        report(f"Pinned the {HOOK_CONFIG} hooks to the locked versions")

    if sync:
        # .venv may be a symlink to a shared venv. Syncing it by path through
        # --active keeps the link. A plain `uv sync` would replace it.
        venv = (root / _VENV).resolve()
        env = {**os.environ, VENV_VAR: str(venv)}
        args = ("sync", "--active", "--locked", "--group", "dev")
        synced = run("uv", *args, env=env, cwd=root)
        _exit_on_failure(synced, sync=True, report_error=report_error)

    for issue in gen_cap_issues(load_config(project)):
        report(f"Warning: {issue}")


@click.command(name="upgrade")
@click.option(
    "-P",
    "--package",
    "packages",
    help="Upgrade only this package instead of all (repeatable).",
    multiple=True,
)
@click.option(
    "--sync/--no-sync",
    default=True,
    help="Sync the dev environment to the new lock (default: sync).",
)
@click.option(
    "-d",
    "--daily",
    is_flag=True,
    help="Skip when a full upgrade and sync already succeeded today.",
)
def _upgrade_command(*, packages: tuple[str, ...], sync: bool, daily: bool) -> None:
    """
    Upgrades the locked dependencies and syncs the dev environment.

    With no --package, moves every dependency to the newest version pyproject.toml
    allows. The pre-commit hook pins follow the new lock. Warns about upper bounds on a
    dependency. Only a full upgrade that also syncs counts toward --daily.
    """
    project = load_project()
    stamp = project.root / _STAMP
    today = get_today().isoformat()
    last = read_path(stamp, missing_ok=True).strip()

    if daily and last == today:
        click.echo("Dependencies were already upgraded today; skipping")
    else:
        report_error = partial(click.echo, err=True)
        _upgrade(
            project, *packages, sync=sync, report=click.echo, report_error=report_error
        )

        if sync and not packages:
            write_files({stamp: f"{today}\n"})


UPGRADE_COMMAND = _upgrade_command
