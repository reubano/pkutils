"""Cleans build artifacts and builds the distributions."""

import shutil
import tarfile
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from fnmatch import fnmatch
from functools import partial
from itertools import chain, repeat
from pathlib import Path, PurePosixPath

import click
from packaging.utils import canonicalize_name

from ._project import Project, load_project
from ._run import run

_SKIPPED_DIRS = frozenset({".venv", ".git", ".tox"})  # Folders the clean never enters

# Removed only at the root since nested folders may be test data.
_ROOT_DIRS = ("build", "dist", "*.egg-info")
_NESTED_DIRS = ("__pycache__",)
_FILES = ("*.pyc", "*.pyo", "*~", ".coverage", ".coverage.*")
_RUNNER_FOLDER = "manage"
DIST_FOLDER = "dist"


def _matches(*patterns: str, name: str) -> bool:
    """Checks whether ``name`` matches any of the glob ``patterns``."""
    return any(map(fnmatch, repeat(name), patterns))


def _gen_artifact_paths(folder: Path, *patterns: str) -> Iterator[Path]:
    """Finds the artifact paths in ``folder`` without entering any yielded folders."""
    for path in sorted(folder.iterdir()):
        if path.is_symlink() or path.name in _SKIPPED_DIRS:
            continue
        elif path.is_dir() and _matches(*patterns, name=path.name):
            yield path
        elif path.is_dir():
            yield from _gen_artifact_paths(path, *_NESTED_DIRS)
        elif _matches(*_FILES, name=path.name):
            yield path


def _gen_clean_paths(root: Path) -> Iterator[Path]:
    """
    Finds the build artifacts under ``root``, without following symlinks.

    Keeps artifact folders whole (without its contents) so the caller can remove it in
    one go. Counts the ``build``/``dist``/``*.egg-info`` folders only at the root,
    ``__pycache__`` anywhere, and ignores the ``.venv``/``.git``/``.tox`` folders.

    Args:
        root: The project root.

    Yields:
        Sorted artifact folder and filepaths.
    """
    yield from _gen_artifact_paths(root, *_ROOT_DIRS, *_NESTED_DIRS)


def _clean(root: Path) -> int:
    """
    Removes the build artifacts under ``root``.

    Args:
        root: The project root.

    Returns:
        The number of folders and files removed.
    """
    removed = 0

    for path in _gen_clean_paths(root):
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        removed += 1

    return removed


def _is_wheel_member(package: str, stem: str, *parts: str) -> bool:
    """Checks that a wheel member is in the package or its dist-info folder."""
    return parts[0] in {package, f"{stem}.dist-info"}


def _is_sdist_member(stem: str, *parts: str) -> bool:
    """Checks that an sdist member is in its top folder and outside the runner."""
    return parts[0] == stem and parts[1:2] != (_RUNNER_FOLDER,)


def _get_dist_stem(name: str, version: str) -> str:
    """
    Gets the ``<name>-<version>`` prefix of a distribution's folders.

    Args:
        name: The project name.
        version: The project version.

    Returns:
        The normalized name (lowercase, with underscores) and version.

    Examples:
        >>> _get_dist_stem("My.Pkg", "1.0.0")
        'my_pkg-1.0.0'
    """
    return f"{canonicalize_name(name).replace('-', '_')}-{version}"


def _gen_stray_names(
    package: str, stem: str, *names: str, wheel: bool = False
) -> Iterator[str]:
    """
    Finds the members that don't belong in a distribution.

    Wheel members belong in either ``<package>/`` or ``<stem>.dist-info/``. Sdist
    members sit under a ``<stem>`` folder and belong anywhere in it except the
    dev-only ``manage/`` runner.

    Args:
        package: The import package folder.
        stem: The distribution's normalized ``<name>-<version>``.
        names: A wheel or sdist's member names.

    Keyword Args:
        wheel: Whether to check ``names`` as a wheel's members instead of an sdist's.

    Yields:
        Stray member names.

    Examples:
        >>> wheel = ["pkutils/__init__.py", "pkutils-3.1.0.dist-info/METADATA"]
        >>> names = [*wheel, "manage/cli.py"]
        >>> list(_gen_stray_names("pkutils", "pkutils-3.1.0", *names, wheel=True))
        ['manage/cli.py']
        >>> sdist = ["pkutils-3.1.0/PKG-INFO", "pkutils-3.1.0/manage/cli.py"]
        >>> list(_gen_stray_names("pkutils", "pkutils-3.1.0", *sdist))
        ['pkutils-3.1.0/manage/cli.py']
    """
    if wheel:
        func = partial(_is_wheel_member, package, stem)
    else:
        func = partial(_is_sdist_member, stem)

    yield from (name for name in names if not func(*PurePosixPath(name).parts))


def _gen_member_names(path: Path) -> Iterator[str]:
    """Gets a wheel or sdist's member names."""
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as wheel:
            yield from wheel.namelist()
    else:
        with tarfile.open(path) as sdist:
            yield from sdist.getnames()


def _read_member_names(*dists: Path) -> dict[Path, list[str]]:
    """
    Reads wheels and sdists member names.

    Args:
        dists: The wheels and sdists to read.

    Returns:
        Each distribution mapped to its member names.
    """
    return {dist: list(_gen_member_names(dist)) for dist in dists}


def _gen_stray_members(
    package: str, stem: str, members: Mapping[Path, Iterable[str]]
) -> Iterator[str]:
    """
    Flags distribution members that don't belong.

    Args:
        package: The import package's folder name.
        stem: The distributions' normalized ``<name>-<version>``.
        members: Each distribution mapped to its member names.

    Yields:
        Stray members (``dist: name``), by distribution.

    Examples:
        >>> wheel = Path("pkutils-3.1.0-py3-none-any.whl")
        >>> members = {wheel: ["pkutils/__init__.py", "manage/cli.py"]}
        >>> next(_gen_stray_members("pkutils", "pkutils-3.1.0", members))
        'pkutils-3.1.0-py3-none-any.whl: manage/cli.py'
    """
    for dist, names in members.items():
        wheel = dist.suffix == ".whl"

        for name in _gen_stray_names(package, stem, *names, wheel=wheel):
            yield f"{dist.name}: {name}"


def _build_dists(project: Project, folder: Path) -> list[Path]:
    """
    Builds the wheel and sdist into ``folder``.

    Args:
        project: The project to build.
        folder: The folder to write the distributions to (cleared first).

    Returns:
        The sorted built distributions.

    Raises:
        ClickException: When the build fails.
    """
    args = ("uv", "build", "--clear", "--out-dir", folder)

    if returncode := run(*args, cwd=project.root):
        msg = f"uv build failed with exit code {returncode}"
        raise click.ClickException(msg)

    return sorted(chain(folder.glob("*.whl"), folder.glob("*.tar.gz")))


def build_checked_dists(project: Project, folder: Path) -> list[Path]:
    """
    Builds the wheel and sdist into ``folder`` and verifies their contents.

    Args:
        project: The project to build.
        folder: The folder to write the distributions to (cleared first).

    Returns:
        The built distributions, sorted.

    Raises:
        ClickException: When the build fails or a distribution has stray members.
    """
    dists = _build_dists(project, folder)

    stem = _get_dist_stem(project.name, project.version)
    members = _read_member_names(*dists)

    if strays := list(_gen_stray_members(project.package, stem, members)):
        listed = "\n".join(strays)
        msg = f"Distributions contain unexpected files:\n{listed}"
        raise click.ClickException(msg)

    return dists


@click.command(name="clean")
def _clean_command() -> None:
    """Removes Python file and build artifacts."""
    project = load_project()
    removed = _clean(project.root)
    click.echo(f"Removed {removed} build artifact(s) under {project.root}")


@click.command(name="build")
def _build_command() -> None:
    """Builds the sdist and wheel into dist/ and checks their contents."""
    project = load_project()

    for dist in build_checked_dists(project, project.root / DIST_FOLDER):
        click.echo(f"Built {dist.name}")


CLEAN_COMMAND = _clean_command
BUILD_COMMAND = _build_command
