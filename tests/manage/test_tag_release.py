"""Tests tagging, publishing, release notes, and the unpublished-release listing."""

from __future__ import annotations

import re
import tempfile
from hashlib import sha256
from pathlib import Path
from subprocess import CalledProcessError
from typing import TYPE_CHECKING

import click
import msgspec
import pytest
from click.testing import CliRunner
from hypothesis import example, given
from hypothesis import strategies as st
from packaging.version import Version

from manage._project import Project, load_project
from manage._release import (
    MISSING_COMMAND,
    RELEASE_COMMAND,
    RELEASE_NOTES_COMMAND,
    _check_capture,
    _check_run,
    _cmp_hashes,
    _gen_missing_tags,
    _gen_tag_problems,
    _get_release_status,
    _GhAsset,
    _GhRelease,
    _load_checkout,
    _parse_gh_release,
    _ReleaseStatus,
    _tag_release,
    _wait_for_release,
)
from tests import DIST, GIT, GIT_FATAL, INIT_FILE, NEW_VERSION, PYPROJECT_FILE
from tests.manage.release_tools import (
    CHANGES,
    INIT,
    PYPROJECT,
    UNRELEASED,
    FakeTools,
    ignore_line,
    install_tools,
    make_tree,
)
from tests.strategies import FLAGS

if TYPE_CHECKING:
    from collections.abc import Callable

_TAG_PARTS = st.sampled_from([0, 1, 9, 10, 11])

_TAG_VERSIONS = st.tuples(_TAG_PARTS, _TAG_PARTS, _TAG_PARTS).map(
    lambda parts: ".".join(map(str, parts))
)

_ODD_TAGS = st.sampled_from(["v1.0", "v01.0.0", "v1.0.0rc1", "x"])
_TAGS = _TAG_VERSIONS.map("v{}".format) | _TAG_VERSIONS | _ODD_TAGS
_TAG_LISTS = st.lists(_TAGS, max_size=8)
_STRAY_TAGS = st.lists(_TAGS, max_size=3)
_RELEASE_TAG = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
GH = "gh"
RELEASE = "release"
TAG = "v1.0.0"
GPG = "gpg"
POLL_SECONDS = 15
WAIT_MINUTES = 15
SECONDS_PER_MINUTE = 60

STEP_COMPARE = (
    "Would download the release's dists, compare their sha256, "
    "and verify the signatures"
)

# polls at 0, 15, ..., 900 seconds into the 15-minute wait
TIMEOUT_POLLS = 61
WHEEL = "my_pkg-1.0.0-py3-none-any.whl"
SDIST = "my_pkg-1.0.0.tar.gz"

# how `gh release view` fails for a tag with no release yet
NOT_FOUND = CalledProcessError(1, (GH,), stderr="release not found\n")


def _view(*names: str, draft: bool = False) -> str:
    """Gets ``gh release view --json isDraft,assets`` output."""
    return msgspec.json.encode(
        _GhRelease(is_draft=draft, assets=[_GhAsset(name) for name in names])
    ).decode()


# responses for a tree that is ready to tag
READY: dict[tuple[str, ...], str | int] = {
    (GIT, "status"): "",
    (GIT, "rev-parse", "--abbrev-ref"): "master\n",
    (GIT, "rev-parse", "HEAD"): "abc\n",
    (GIT, "ls-remote"): "abc\trefs/heads/master\n",
    (GIT, "tag"): "",
    (GH, RELEASE, "view"): _view(WHEEL, SDIST),
}

MISSING_DISTS_ANSWERS = [NOT_FOUND, _view(WHEEL), _view(WHEEL, SDIST)]


def _fake_build(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_build(project: Project, folder: Path) -> list[Path]:
        assert folder == project.root / DIST
        folder.mkdir()
        dists = [folder / WHEEL, folder / SDIST]

        for dist in dists:
            _ = dist.write_bytes(b"x")

        return dists

    monkeypatch.setattr("manage._release.build_checked_dists", fake_build)


def _fake_download(*contents: tuple[str, bytes]) -> Callable[[tuple[str, ...]], int]:
    def download(args: tuple[str, ...]) -> int:
        folder = Path(args[args.index("--dir") + 1])

        for name, content in contents:
            _ = (folder / name).write_bytes(content)

        return 0

    return download


def _sign(args: tuple[str, ...]) -> int:
    """Signs a dist with a fake signature."""
    signed = Path(args[-1])
    _ = Path(f"{signed}.asc").write_bytes(signed.read_bytes())
    return 0


def _no_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Makes the waits instant through a clock that moves only when sleeping."""
    clock = [0.0]

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr("manage._release.sleep", fake_sleep)
    monkeypatch.setattr("manage._release.monotonic", lambda: clock[0])
    return clock


def test_check_helpers_report_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails with the command and its exit code."""
    install_tools(monkeypatch, FakeTools({(GIT,): GIT_FATAL}, {(GPG,): 2}))

    with pytest.raises(click.ClickException, match="`gpg -a` failed with exit code 2"):
        _check_run(GPG, "-a", cwd=tmp_path)

    with pytest.raises(click.ClickException, match="`git x` failed with exit code 128"):
        _ = _check_capture(GIT, "x", cwd=tmp_path)


def test_gen_tag_problems_passes_a_ready_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accepts a clean, pushed, dated, untagged master."""
    project = make_tree(tmp_path)
    tools = FakeTools(READY)
    install_tools(monkeypatch, tools)
    assert list(_gen_tag_problems(project, _load_checkout(project))) == []
    assert (GIT, "ls-remote", "origin", "refs/heads/master") in tools.calls
    assert (GIT, "tag", "--list", TAG) in tools.calls


def test_gen_tag_problems_lists_every_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reports all problems at once, not just the first."""
    project = make_tree(tmp_path, UNRELEASED)
    _ = (tmp_path / INIT_FILE).write_text('__version__ = "0.9.0"\n')
    outputs: dict[tuple[str, ...], str | int] = {
        (GIT, "status"): " M x.py\n",
        (GIT, "rev-parse", "--abbrev-ref"): "feature\n",
        (GIT, "rev-parse", "HEAD"): "abc\n",
        (GIT, "ls-remote"): GIT_FATAL,
        (GIT, "tag"): "v1.0.0\n",
    }
    install_tools(monkeypatch, FakeTools(outputs))
    assert list(_gen_tag_problems(project, _load_checkout(project))) == [
        "the working tree has uncommitted changes",
        "the branch is feature, not master",
        "origin/master can't be resolved",
        "v1.0.0 is already tagged",
        "my_pkg/__init__.py doesn't set __version__ to '1.0.0'",
        "CHANGES.rst has no dated heading for v1.0.0",
    ]


def test_gen_tag_problems_flags_unpushed_commits_and_missing_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flags a HEAD ahead of origin/master and a version with no section."""
    project = make_tree(tmp_path, CHANGES.replace(TAG, "v0.9.0"))
    outputs = {**READY, (GIT, "ls-remote"): "def\trefs/heads/master\n"}
    install_tools(monkeypatch, FakeTools(outputs))
    assert list(_gen_tag_problems(project, _load_checkout(project))) == [
        "HEAD isn't origin/master",
        "CHANGES.rst has no dated heading for v1.0.0",
    ]


@pytest.mark.parametrize(
    ("listing", "problem"),
    [
        ("def\trefs/heads/master\n", "HEAD isn't origin/master"),
        ("", "origin/master can't be resolved"),
    ],
)
def test_gen_tag_problems_checks_the_remote_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listing: str, problem: str
) -> None:
    """Compares HEAD with the remote's master, not a stale local origin/master."""
    project = make_tree(tmp_path)
    stale = {(GIT, "rev-parse", "HEAD", "origin/master"): "abc\nabc\n"}
    outputs = {**READY, **stale, (GIT, "ls-remote"): listing}
    install_tools(monkeypatch, FakeTools(outputs))
    assert list(_gen_tag_problems(project, _load_checkout(project))) == [problem]


def test_gen_tag_problems_names_the_configured_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names the configured version file and changelog that are behind."""
    paths = '["my_pkg/__init__.py", "src/my_pkg/_version.py"]'
    table = f"[tool.pkutils.release]\nversion-files = {paths}\n"
    changelog = 'changelog = "docs/HISTORY.rst"\n'
    _ = (tmp_path / PYPROJECT_FILE).write_text(f"{PYPROJECT}{table}{changelog}")

    for folder in ("my_pkg", "src/my_pkg", "docs"):
        (tmp_path / folder).mkdir(parents=True)

    _ = (tmp_path / INIT_FILE).write_text(INIT)
    _ = (tmp_path / "src/my_pkg/_version.py").write_text('__version__ = "0.9.0"\n')
    _ = (tmp_path / "docs/HISTORY.rst").write_text(UNRELEASED)
    project = load_project(tmp_path)
    install_tools(monkeypatch, FakeTools(READY))
    assert list(_gen_tag_problems(project, _load_checkout(project))) == [
        "src/my_pkg/_version.py doesn't set __version__ to '1.0.0'",
        "docs/HISTORY.rst has no dated heading for v1.0.0",
    ]


def test_tag_release_refuses_with_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only lists the problems."""
    project = make_tree(tmp_path, UNRELEASED)
    tools = FakeTools(READY)
    install_tools(monkeypatch, tools)

    with pytest.raises(click.ClickException) as error:
        _tag_release(project, dry_run=False, report=ignore_line)

    assert error.value.message == (
        "Can't release v1.0.0:\n- CHANGES.rst has no dated heading for v1.0.0"
    )
    assert all(call[0] == GIT for call in tools.calls)


def test_tag_release_dry_run_reports_the_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs the checks and reports what it would do."""
    project = make_tree(tmp_path)
    tools = FakeTools(READY)
    install_tools(monkeypatch, tools)
    lines: list[str] = []
    _tag_release(project, dry_run=True, report=lines.append)
    assert lines == [
        "Would build the wheel and sdist into dist/",
        "Would sign each with: gpg --detach-sign -a dist/<dist>",
        "Would run: git tag -s v1.0.0 -m 'my-pkg v1.0.0'",
        "Would run: git push origin v1.0.0",
        "Would wait up to 15 minutes for the GitHub release v1.0.0",
        STEP_COMPARE,
        "Would run: gh release upload v1.0.0 dist/*.asc",
    ]
    assert not (tmp_path / DIST).exists()
    assert all(call[0] == GIT for call in tools.calls)


def test_tag_release_signs_tags_pushes_and_uploads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Signs the dists, pushes the signed tag, compares, and signs the release."""
    project = make_tree(tmp_path)
    download = _fake_download((WHEEL, b"x"), (SDIST, b"x"))
    codes = {(GPG, "--detach-sign"): _sign, (GH, RELEASE, "download"): download}
    tools = FakeTools(READY, codes)
    install_tools(monkeypatch, tools)
    _fake_build(monkeypatch)
    _ = _no_wait(monkeypatch)
    lines: list[str] = []
    _tag_release(project, dry_run=False, report=lines.append)
    dist = tmp_path / DIST
    checks = tools.calls[5:]
    check = checks[5]
    folder = Path(check[5])
    assert checks == [
        (GPG, "--detach-sign", "-a", str(dist / WHEEL)),
        (GPG, "--detach-sign", "-a", str(dist / SDIST)),
        (GIT, "tag", "-s", TAG, "-m", "my-pkg v1.0.0"),
        (GIT, "push", "origin", TAG),
        (
            GH,
            RELEASE,
            "view",
            TAG,
            "--json",
            "isDraft,assets",
        ),
        check,
        (GPG, "--verify", f"{folder / WHEEL}.asc", str(folder / WHEEL)),
        (GPG, "--verify", f"{folder / SDIST}.asc", str(folder / SDIST)),
        (
            GH,
            RELEASE,
            "upload",
            TAG,
            f"{folder / WHEEL}.asc",
            f"{folder / SDIST}.asc",
        ),
    ]
    assert check[:6] == (GH, RELEASE, "download", TAG, "--dir", check[5])
    assert check[6:] == ("--pattern", WHEEL, "--pattern", SDIST)
    assert lines == [
        "Published the signed GitHub release v1.0.0. Check PyPI with manage missing."
    ]


def test_tag_release_reports_mismatched_dists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails (instead of uploading signatures) when the release's dists differ."""
    project = make_tree(tmp_path)
    download = _fake_download((WHEEL, b"y"))
    tools = FakeTools(READY, {(GH, RELEASE, "download"): download})
    install_tools(monkeypatch, tools)
    _fake_build(monkeypatch)
    _ = _no_wait(monkeypatch)

    with pytest.raises(click.ClickException) as error:
        _tag_release(project, dry_run=False, report=ignore_line)

    differ = "The v1.0.0 release's dists differ from the signed ones"
    local, remote = sha256(b"x").hexdigest(), sha256(b"y").hexdigest()
    assert error.value.message.splitlines() == [
        f"{differ} (no signatures uploaded):",
        f"{WHEEL}: hash mismatch. local={local} vs release={remote}.",
        f"{SDIST}: not in the release.",
    ]
    assert tools.calls[-1][:3] == (GH, RELEASE, "download")
    assert not [call for call in tools.calls if call[:3] == (GH, RELEASE, "upload")]


def test_tag_release_refuses_dists_replaced_after_signing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compares the release with the dists as signed, not as they are after the wait."""
    project = make_tree(tmp_path)
    dist = tmp_path / DIST

    def replace_dists(_args: tuple[str, ...]) -> int:
        for name in (WHEEL, SDIST):
            _ = (dist / name).write_bytes(b"y")

        return 0

    download = _fake_download((WHEEL, b"y"), (SDIST, b"y"))
    codes = {(GIT, "push"): replace_dists, (GH, RELEASE, "download"): download}
    tools = FakeTools(READY, codes)
    install_tools(monkeypatch, tools)
    _fake_build(monkeypatch)
    _ = _no_wait(monkeypatch)

    with pytest.raises(click.ClickException, match="differ from the signed ones"):
        _tag_release(project, dry_run=False, report=ignore_line)

    assert not [call for call in tools.calls if call[:3] == (GH, RELEASE, "upload")]


def test_tag_release_refuses_a_dist_replaced_during_signing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuses to upload a signature made after its dist was hashed and replaced."""
    project = make_tree(tmp_path)
    dist = tmp_path / DIST

    def sign(args: tuple[str, ...]) -> int:
        # the fake signature holds the bytes it signs
        signed = Path(args[-1])
        _ = Path(f"{signed}.asc").write_bytes(signed.read_bytes())

        if signed.name == WHEEL:
            _ = (dist / SDIST).write_bytes(b"y")

        return 0

    def verify(args: tuple[str, ...]) -> int:
        signature, signed = map(Path, args[-2:])
        return int(signature.read_bytes() != signed.read_bytes())

    codes = {
        (GPG, "--detach-sign"): sign,
        (GPG, "--verify"): verify,
        (GH, RELEASE, "download"): _fake_download((WHEEL, b"x"), (SDIST, b"x")),
    }
    tools = FakeTools(READY, codes)
    install_tools(monkeypatch, tools)
    _fake_build(monkeypatch)
    _ = _no_wait(monkeypatch)

    with pytest.raises(click.ClickException) as error:
        _tag_release(project, dry_run=False, report=ignore_line)

    assert error.value.message.splitlines()[1:] == [
        f"{SDIST}: the local signature doesn't match the release's."
    ]
    assert not [call for call in tools.calls if call[:3] == (GH, RELEASE, "upload")]


def test_tag_release_uploads_the_signatures_it_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uploads the signature bytes it verified, though a signature is replaced later."""
    project = make_tree(tmp_path)
    wheel_signature = tmp_path / DIST / f"{WHEEL}.asc"
    uploads: list[bytes] = []

    def verify(args: tuple[str, ...]) -> int:
        signature, signed = map(Path, args[-2:])

        # replaces the wheel's signature after it's checked
        if signed.name == SDIST:
            _ = wheel_signature.write_bytes(b"unrelated")

        return int(signature.read_bytes() != signed.read_bytes())

    def upload(args: tuple[str, ...]) -> int:
        uploads.extend(Path(path).read_bytes() for path in args[4:])
        return 0

    codes = {
        (GPG, "--detach-sign"): _sign,
        (GPG, "--verify"): verify,
        (GH, RELEASE, "download"): _fake_download((WHEEL, b"x"), (SDIST, b"x")),
        (GH, RELEASE, "upload"): upload,
    }
    install_tools(monkeypatch, FakeTools(READY, codes))
    _fake_build(monkeypatch)
    _ = _no_wait(monkeypatch)
    _tag_release(project, dry_run=False, report=ignore_line)
    assert uploads == [b"x", b"x"]


@pytest.mark.parametrize(
    "second",
    ['__version__ = "0.9.5"\n', '__version__: str = "0.9.5"\n'],
    ids=["plain", "annotated"],
)
def test_gen_tag_problems_flags_conflicting_version_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """Reports a version file that assigns ``__version__`` twice."""
    project = make_tree(tmp_path)
    init = f"{INIT}{second}"
    _ = (tmp_path / INIT_FILE).write_text(init)
    install_tools(monkeypatch, FakeTools(READY))
    assert list(_gen_tag_problems(project, _load_checkout(project))) == [
        "my_pkg/__init__.py sets __version__ 2 times, expected 1"
    ]


def test_tag_release_echoes_the_upload_after_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gives the upload command to run once the release exists."""
    project = make_tree(tmp_path)
    outputs = {**READY, (GH, RELEASE, "view"): NOT_FOUND}
    tools = FakeTools(outputs)
    install_tools(monkeypatch, tools)
    _fake_build(monkeypatch)
    _ = _no_wait(monkeypatch)

    with pytest.raises(click.ClickException) as error:
        _tag_release(project, dry_run=False, report=ignore_line)

    dist, folder = tmp_path / DIST, Path(tempfile.gettempdir(), TAG)
    digest = sha256(b"x").hexdigest()
    assert error.value.message == (
        "Timed out waiting for the GitHub release v1.0.0, which isn't created yet. "
        "Once it exists, run:\n"
        f"gh release download v1.0.0 --dir {folder} --pattern {WHEEL} "
        f"--pattern {SDIST} &&\n"
        f"printf '%s\\n' '{digest}  {folder / WHEEL}' "
        f"'{digest}  {folder / SDIST}' | sha256sum -c &&\n"
        f"gpg --verify {dist / WHEEL}.asc {folder / WHEEL} &&\n"
        f"gpg --verify {dist / SDIST}.asc {folder / SDIST} &&\n"
        f"gh release upload v1.0.0 {dist / WHEEL}.asc {dist / SDIST}.asc"
    )
    assert not [call for call in tools.calls if call[:3] == (GH, RELEASE, "upload")]


@pytest.mark.parametrize(
    ("answers", "waits"),
    [
        ([_view(draft=True), _view(WHEEL, SDIST)], ["is still a draft"]),
        (MISSING_DISTS_ANSWERS, ["isn't created yet", "is missing dists"]),
    ],
    ids=["draft", "missing"],
)
def test_wait_for_release_waits_for_a_published_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[str | CalledProcessError],
    waits: list[str],
) -> None:
    """Polls past drafts, missing releases, and missing assets."""
    remaining = list(answers)

    def fake_capture(*_: str, cwd: Path | None = None) -> str:
        assert cwd == tmp_path
        answer = remaining.pop(0)

        if isinstance(answer, CalledProcessError):
            raise answer

        return answer

    monkeypatch.setattr("manage._release.capture", fake_capture)
    clock = _no_wait(monkeypatch)
    lines: list[str] = []
    status = _wait_for_release(TAG, WHEEL, SDIST, cwd=tmp_path, report=lines.append)
    assert status is _ReleaseStatus.READY
    assert lines == [f"Waiting: the GitHub release v1.0.0 {wait}..." for wait in waits]
    assert remaining == []
    assert clock[0] == POLL_SECONDS * len(waits)


def test_wait_for_release_gives_up_after_15_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stops polling once the wait passes its deadline."""
    tools = FakeTools({(GH,): _view(draft=True)})
    install_tools(monkeypatch, tools)
    clock = _no_wait(monkeypatch)
    status = _wait_for_release(TAG, WHEEL, cwd=tmp_path, report=ignore_line)
    assert status is _ReleaseStatus.DRAFT
    assert clock[0] == WAIT_MINUTES * SECONDS_PER_MINUTE
    assert len(tools.calls) == TIMEOUT_POLLS
    assert set(tools.cwds) == {tmp_path}


def test_wait_for_release_stops_when_gh_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails at once with gh's error when gh fails for any reason but no release."""
    error = CalledProcessError(4, (GH,), stderr="To get started, run: gh auth login\n")
    tools = FakeTools({(GH,): error})
    install_tools(monkeypatch, tools)
    _ = _no_wait(monkeypatch)

    with pytest.raises(click.ClickException) as raised:
        _ = _wait_for_release(TAG, WHEEL, cwd=tmp_path, report=ignore_line)

    assert raised.value.message == (
        "Can't check the GitHub release v1.0.0: To get started, run: gh auth login"
    )
    assert tools.cwds == [tmp_path]


@pytest.mark.parametrize(
    ("view", "status"),
    [
        (_view(WHEEL, SDIST, draft=True), _ReleaseStatus.DRAFT),
        (None, _ReleaseStatus.MISSING),
    ],
    ids=["draft", "none"],
)
def test_get_release_status_tells_a_draft_from_a_missing_release(
    view: str | None, status: _ReleaseStatus
) -> None:
    """Gives a draft or no release at all its own status."""
    release = None if view is None else _parse_gh_release(view)
    assert _get_release_status(release, WHEEL, SDIST) is status


def test_parse_gh_release_refuses_a_malformed_view() -> None:
    """Fails loudly when gh's output isn't shaped like a release."""
    with pytest.raises(click.ClickException, match="malformed release view"):
        _ = _parse_gh_release('{"isDraft": "no"}')


def test_cmp_hashes_flags_differing_and_missing_dists() -> None:
    """Flags a differing hash and a missing dist, and skips matches."""
    local = {WHEEL: "aa", SDIST: "bb", "extra.whl": "cc"}
    remote = {"extra.whl": "cc", WHEEL: "ff"}
    assert list(_cmp_hashes(local, remote)) == [
        f"{WHEEL}: hash mismatch. local=aa vs release=ff.",
        f"{SDIST}: not in the release.",
    ]


@pytest.mark.parametrize(
    ("changes", "code", "message"),
    [
        (CHANGES, 0, "Would run: git push origin v1.0.0"),
        (UNRELEASED, 1, "no dated heading for v1.0.0"),
    ],
    ids=["ready", "undated"],
)
def test_release_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: str,
    code: int,
    message: str,
) -> None:
    """Tags the current version, and fails when a check does."""
    _ = make_tree(tmp_path, changes)
    monkeypatch.chdir(tmp_path)
    install_tools(monkeypatch, FakeTools(READY))
    result = CliRunner().invoke(RELEASE_COMMAND, ["--dry-run"])
    assert result.exit_code == code, result.output
    assert message in result.output


@pytest.mark.parametrize("args", [[], [TAG], ["1.0.0"]])
def test_release_notes_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    """Echoes the section body as Markdown."""
    _ = make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(RELEASE_NOTES_COMMAND, args)
    assert result.exit_code == 0, result.output
    assert result.output == "### Added\n\n- The `thing`.\n"


def test_release_notes_command_needs_a_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails for a version with no changelog section."""
    _ = make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(RELEASE_NOTES_COMMAND, ["v0.2.0"])
    assert result.exit_code == 1
    assert "CHANGES.rst has no section for v0.2.0" in result.output


@pytest.mark.parametrize(
    ("args", "code", "output"),
    [
        ([], 0, "### Added\n\n- The `thing`.\n"),
        (["v0.2.0"], 1, "Error: HISTORY.rst has no section for v0.2.0\n"),
    ],
    ids=["found", "missing"],
)
def test_release_notes_command_reads_the_configured_changelog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    code: int,
    output: str,
) -> None:
    """Reads the ``[tool.pkutils.release]`` changelog, and names it when it fails."""
    config = '[tool.pkutils.release]\nchangelog = "HISTORY.rst"\n'
    _ = (tmp_path / PYPROJECT_FILE).write_text(f"{PYPROJECT}{config}")
    _ = (tmp_path / "HISTORY.rst").write_text(CHANGES)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(RELEASE_NOTES_COMMAND, args)
    assert result.exit_code == code
    assert result.output == output


def test_missing_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lists tags without a GitHub release or a PyPI upload."""
    _ = make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    url = "repos/{owner}/{repo}/%s?per_page=100"
    tools = FakeTools(
        {
            (GH, "api", "--paginate", "--jq", ".[].name"): "v0.1.0\nv0.2.0\nv1.0.0\n",
            (GH, "api", "--paginate", "--jq", ".[].tag_name"): "v1.0.0\n",
        }
    )
    install_tools(monkeypatch, tools)

    def fake_fetch(name: str) -> dict[str, list[object]]:
        assert name == "my-pkg"
        return {"0.1.0": []}

    monkeypatch.setattr("manage._release.fetch_pypi_releases", fake_fetch)
    result = CliRunner().invoke(MISSING_COMMAND)
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "github:",
        "  v0.1.0",
        "  v0.2.0",
        "pypi:",
        "  v0.2.0",
        "  v1.0.0",
    ]
    assert [call[-1] for call in tools.calls] == [url % "tags", url % "releases"]


@st.composite
def _tag_sets(draw: st.DrawFn) -> tuple[list[str], list[str], list[str]]:
    """Selects tags, the same tags shuffled, and published tags that overlap them."""
    tags = draw(_TAG_LISTS)
    shuffles = st.permutations(tags)
    shuffled = draw(shuffles)
    published = [tag for tag in tags if draw(FLAGS)]
    return tags, shuffled, published + draw(_STRAY_TAGS)


@given(_tag_sets())
@example((["v0.10.0", "v0.9.0", "x"], ["v0.9.0", "x", "v0.10.0"], [TAG]))
@example(([TAG, NEW_VERSION, "v01.0.0"], ["v01.0.0", NEW_VERSION, TAG], [TAG]))
def test_gen_missing_tags_sorts_unpublished_releases(
    case: tuple[list[str], list[str], list[str]],
) -> None:
    """Lists only unpublished ``vX.Y.Z`` input tags, by version, in any input order."""
    tags, shuffled, published = case
    missing = list(_gen_missing_tags(*tags, published=published))
    assert missing == sorted(missing, key=Version)
    assert not set(missing).intersection(published)
    assert all(tag in tags and _RELEASE_TAG.fullmatch(tag) for tag in missing)
    assert list(_gen_missing_tags(*shuffled, published=published)) == missing
