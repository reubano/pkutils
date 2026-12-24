# Modernization (pkutils)

pkutils' own layout is the template other projects copy, so its remaining work is
short. Per `.claude/handoff/README.md`, files in this repo name no other project. This
file is the source of truth for that work: what the other repos copy from pkutils, what
must land first, and v4's slices. `.claude/handoff/design.md` is the 2026-12-18 design
it started from, kept as written; where the two differ, this file wins.

## M1: Land the uv migration

**M1.migrate: Commit the uv-migration branch.** commit the `uv-migration` branch (uv_build, `[tool.tox]`, the
`manage/` package, `.github/` workflows, `dependabot.yml`, `.claude/land/`) after
the blockers in `_docs/audits/pkutils-uv-migration-deep-repo-audit-a87d81b.md`:
the narrowed star-import surface, the py3.7 sdist build (`uv_build` needs Python
3.8+), and the README `__init__` title.

Exit: 3.1.0 on PyPI through `publish.yml`; `.claude/handoff/README.md` marks it done.

## M2: Template for other repos

**M2.add: Copied-files section.** a short section in CONTRIBUTING.rst listing the files the other repos
copy (`[tool.tox]` env list with `lint` and `floors`, the three workflows,
`dependabot.yml`, `land.toml` gates) and what each repo must change in them.

Exit: the section lists every copied file and the per-project edits each needs, so a
consuming project's plan can cite it instead of copying from this repo.

## M3: v4

Started from `.claude/handoff/design.md` (the shared dev-tools design, 2026-12-18): one
versioned `manage` command that every library repo installs as a dev dependency, so each
repo stops copying its own task runner and no published wheel ships one. The trigger:
wheels that published a `manage` script which fails for anyone installing from PyPI,
since it imports click (a dev-only dependency) and looks for repo files beside itself in
site-packages. Semver 3, Python 3.11. When v4's `manage` ships, each repo's plan
replaces its own task runner with it, following `M3.adopt`.

The package has four parts: a click front end; shared functions that know nothing about
click (the long-term investment, so the Poe front end in M5 can wrap them without a
rewrite); a config loader; and the runtime metadata helper (`M3.metadata`), which is
library code, not a command.

**M3.commands: Shared commands.** The shared core: `clean`, `check` (staged changes),
`prettify`, `lint`, `test`, `build`, `bump`, `release` and `upgrade`, plus `--ratchet`
on `lint` and `test`. `bump` and `release` stay separate commands, as in 3.1: `bump`
edits the version files and the changelog date for the user to commit, and `release`
tags and pushes; `bump` keeps its own implementation and doesn't import ongeza (the
version-bump tool), but borrows its good ideas: refusing a version that is already
tagged at bump time, a file override for layouts the default set misses, and an error
that lists the valid bump types. `release` signs with sigstore (PyPI ignores gpg
signatures). `release --dry-run` keeps the local build and check, `release-notes`
turns a changelog section into release notes, `missing` lists versions missing from
PyPI or GitHub, `backfill` completes an incomplete historical release, and a local
`publish` stays for emergencies. `build` runs `uv build`
against whatever backend the repo declares; every library builds with `uv_build` pinned
below uv's next minor version, `upgrade` raises that bound, and an optional lint check
flags a repo off the standard. The code starts from the most complete existing CLI,
split by command, and runs on Python 3.11 (ruff `target-version` and pyright
`pythonVersion` at 3.11): its 3.12 syntax (type aliases and generics, about six lines)
is rewritten with `TypeAlias`, `TypeVar` and `from __future__ import annotations` as it
moves in. `register` (PyPI no longer needs it), `require` and `pipme` (`uv.lock`
replaces them) are dropped.

Open items for M3.commands:

- replace the `TagAction`/`TagStep` plan interpreter in `release` with one direct
  tagging function and a run/preview helper;
- delete `align`/`match_headings`, buffer summaries in `run_checks`, and pick the
  release heading directly in `add_release_date`.

**M3.checks: Shared lint checks.** The checks any library can use, each a `lint` flag:
docstring style (summaries, `Args:` vs `Keyword Args:`, examples); RST rendering and
internal links; and dependency rules (`--deps`: each required dependency imported at run
time, optional imports guarded by `ImportError`, pre-commit pins matching `uv.lock`) and
bounds against PyPI. They move in from the project that has them today; its other checks
stay repo-local.

**M3.config: The `[tool.pkutils]` table.** A loader for the six settings (`sources`,
`strict`, `types`, `sign`, `upgrade.venv`, `commands`), with defaults that fit a plain
uv library, and a repo-local click group merged in beside the shared commands. Test
settings stay in `[tool.pytest]` and `[tool.tox]`; the shared `test` command only
chooses between running pytest directly and running tox. The settings stay at six, so
the table never grows into a second config language: anything rarer becomes a repo-local
command. Repo-local commands live outside the repo's package (a dev-only module or local
package), so its wheel never ships them. `manage` warns when another installed
distribution also claims `bin/manage`: two that both declare it share one file, and
uninstalling either deletes it.

**M3.extra: The `cli` extra and the frozen helpers.** The CLI's dependencies go in a
`cli` extra, so build environments that need only the helpers stay light; installed
without it, `manage` tells the user to install `pkutils[cli]`. The old `setup.py`
helpers stay indefinitely, frozen, and raise a `DeprecationWarning` on import, so
published sdists that use them still build. pkutils' own floor rises to Python 3.11.

**M3.metadata: Runtime metadata.** Library helpers that a package calls to get its
metadata from its installed distribution (`importlib.metadata`), so `pyproject.toml`
stays the only place it is written: the reverse of the old `parse_module`. One builds
the package attributes (`__version__`, `__title__`, `__description__`, `__license__`,
`__author__`, `__email__`), falling back from newer metadata fields to older ones
(`License-Expression` to `License`, `Summary` to `Description`), for `__init__.py` to
serve through a module `__getattr__`; another builds a `name/version` user agent for the
package's HTTP clients. They need no click, so they ship outside the `cli` extra, beside
the frozen helpers. They move in from the project that has them today. An entry-point
lookup (each plugin with the installed distribution that declares it) is considered only
once a second project needs one.

**M3.migrate: Migrate a `setup.py` repo.** `manage migrate` moves a `setup.py` repo to
uv and `pyproject.toml`: its dependencies with their old floors, its `setup.py`
metadata, `tox.ini` into `[tool.tox]`, and `uv_build`. It runs before install, as `uvx
--from 'pkutils[cli]' manage migrate`.

**M3.codegen: Marked-block engine (optional).** Writes and drift-checks generated blocks
between markers in hand-written Markdown (`<!-- key -->` … `<!-- /key -->`) and
reStructuredText (`.. begin key` … `.. end key`); the generators that fill them stay
repo-local.

**M3.upstream: Upstream defect checks (optional).** A framework for checking whether the
dependency defects a repo works around are still present. Each check calls the
dependency directly, never through the repo's workaround, and reports `present`, `fixed`
(the workaround can go once the floor reaches that release), `error` or `skipped`; the
checks themselves stay repo-local.

**M3.planning: Planning checks and the forward-track page.** The gameplan loader
(phases, milestones, slices and decisions in planning TOML beside each Markdown plan)
and the forward-track page builder, with its template, style sheet and schema, as a
`manage plan` command: check every plan in `_docs/gameplans` and write the page. With
them come the external tripwires (`lint --external`: through `gh`, whether each GitHub
issue or repository a slice waits for has closed or appeared, reported as `waiting`,
`tripped`, `dropped` or `unknown`) and the internal-docs lint (for example, a plan that
claims its own status). All move in from the project that has them today, their imports
of that project's internals (guards, paths, its frozen mapping, its RST checks) replaced
on the way.

**M3.docs: Docs build (optional).** A `docs` command that builds the Sphinx docs. It can
also publish the built site to a pages branch (`gh-pages`), with ideas taken from the
retired `gup` script in the author's `bin` repo (now `attic/gup`).
Publishing goes through a separate git worktree, so the user's branch, working tree and
stash are never touched. When the build fails, it stops and publishes nothing. The build
command and the output folder are settings, not a hardcoded list of files.

**M3.flask: Flask profile (deferred).** A `pkutils[flask]` extra that `profile =
"flask"` in `[tool.pkutils]` turns on, with the Flask API commands (`serve`, `deploy`,
`add_keys`), written from the first Flask repo that joins; commands that differ between
Flask repos stay repo-local. Each Flask repo joins the next time it is edited.

**M3.selftest: Self-check before each release.** CI runs pkutils' own commands on itself
before each release, since every repo's daily upgrade pulls a new release at once (the
hold-back window does not apply to libraries maintained here) and a bad one would break
all their gates the same day.

**M3.adopt: Adoption checklist.** A short section listing what each repo does to adopt
v4, so its plan can cite it: add `pkutils[cli]` to the dev group and run `uv sync`;
write the `[tool.pkutils]` table, setting only what differs from the defaults; run
`manage --help` and each command the README, land gates and CI call, to check every old
command has a replacement; delete the old task runner and its helper scripts, and remove
any `manage` entry from `[project.scripts]` and setuptools `py-modules` in the same
change, then reinstall the project once (`uv sync --reinstall-package <project>`) so the
removed entry point doesn't delete pkutils' `bin/manage`; point the README, land gates
and CI at `manage <command>`; and build the wheel to confirm it holds only the library.
Repos adopt in order of readiness, not consumer count: those already on uv first, then
those that need a stack migration (`M3.migrate`).

Exit: v4 on PyPI; after `uv sync` with `pkutils[cli]` in a dev group, `manage --help`
lists the shared core, the metadata helper imports without the `cli` extra, and the
adoption checklist is published.

**M3.release-model: Release model.** Settled 2026-12-18: a pushed version tag that
GitHub Actions publishes with PyPI trusted publishing, keeping a local publish for
emergencies; not a local build and twine upload. PyPI ignores gpg signatures, while it
shows trusted-publishing attestations, and trusted publishing removes PyPI tokens from
maintainers' machines.

**M3.distribution: Distribution.** Settled 2026-12-18: published to PyPI, not a git
dependency, so `uv lock --upgrade` picks up new versions.

**M3.home: Home and name.** Settled 2026-12-18: pkutils v4 is the package, not a new
one. Its original job, reading project metadata into `setup.py`, runs the other way:
`pyproject.toml` stays static as the single source, and the package checks everything
else against it, because dynamic metadata proved too hard to get right. It keeps the old
`setup.py` helpers and puts the CLI's dependencies in a `cli` extra.

**M3.front-end: Front end.** Settled 2026-12-18: Poe (Poe the Poet) over a shared Python
package is the preferred task runner, since a repo loads versioned tasks from an
installed dependency (`[tool.poe] include_script = "pkutils:<profile>"`) and overrides
single tasks locally. It also resolves paths itself: a task runs from the project root
unless its `cwd` (relative to that root) says otherwise, `include_script` takes a `cwd`
for the tasks it loads, and `POE_ROOT` (the folder holding `pyproject.toml`), `POE_PWD`
(where `poe` was run) and `POE_CONF_DIR` reach every task, so the shared functions need
not find the root or resolve their paths on their own. v4 still ships click first,
because the existing CLIs are already click apps and moving them needs almost no
rewriting; the shared functions stay free of click so Poe can wrap them next (M5). mise
(remote git tasks, one runner across non-Python repos too) is the main alternative;
Invoke and Just were ranked lower.

## M4: Property-based tests

Hypothesis tests, with a focused scope. The conventions:
- settings profiles in `tests/conftest.py`: `ci` (`max_examples=100, deadline=None,
  derandomize=True`, the default) and `dev` (`max_examples=500`), picked with the
  `HYPOTHESIS_PROFILE` environment variable;
- every failing input Hypothesis finds is pinned with `@example`, and its fix gets a
  changelog line under the repo's changelog rule;
- a property added before its fix lands is a strict xfail;
- strategies follow the documented input grammar, with `assume` rejecting under about 10%
  of draws; shared strategies move to `tests/strategies.py` once a second file needs them;
- `hypothesis` goes in the `test` dependency group only.

The first targets are the version helpers in `manage/_release.py`; each property test
lives beside its module's example tests (`tests/manage/test_<module>.py`). The frozen
helpers in
`pkutils/_legacy.py` gain properties only with a fix the freeze ruling allows (see
`_docs/briefs/pkutils-fix-shapes.md`, "Hypothesis integration").

**M4.add: Setup and the version properties.** `hypothesis` in the `test` dependency group
(its floor must install on Python 3.8: the `floors` env resolves the `test` group's
direct dependencies to their floors too), the `ci`/`dev`
settings profiles in a new `tests/conftest.py`, and `.hypothesis/` in `.gitignore`. Then the
first targets, with versions built from three non-negative integers:
- `parse_version` round trip: `parse_version(v) == parse_version(f"v{v}") == v` for every
  `X.Y.Z`;
- every bump increases the version: `Version(bump_version(v, b)) > Version(v)` for each
  bump type;
- a patch bump keeps major and minor.

**M4.extend: The remaining targets.** `replace_version_line` round trip (replacing `old`
with `new`, then `new` with `old`, gives back the source when exactly one line assigns
`old`, no line assigns `new`, and that line has no trailing blanks, which the replace
drops), and the `_legacy` properties for C4 (`#egg=` names), C5 (equal versions hash
equally) and C6 (`Dictlike` copy and pickle), each landing with its fix if the freeze
ruling allows one. Then these `manage` targets:
- round trips: dating a version with `add_release_date`, then reading it back with
  `gen_releases`, finds one section for it with that date and its body unchanged;
  `build_pinned_config` then `gen_hook_pins` gives the locked versions, with every other
  character kept; the ratchet's rewritten pyproject reads back the new ceiling and day,
  with every other line kept; the table-aware bump changes only the `[project]` span,
  and both rewrites re-parse the result with `tomllib` and refuse any other change;
- strategies in place of example tables: `gen_missing_tags` output is sorted by
  `Version`, holds no published tag, and doesn't depend on input order; `split_staged`
  and `filter_names` put each name in at most one place, and splitting `a + b` equals
  splitting each;
- no crash on valid input: `gen_docstring_issues` on generated docstrings inside a
  fixed function skeleton, `to_markdown` and `gen_releases` on arbitrary text, and
  `parse_exclude_newer` raising only `ClickException` for a bad value;
- an oracle: `_gen_table_spans` agrees with a naive line-by-line scanner.

Exit: the property tests pass under the `ci` profile, and `uncovered = 0` still holds.

## M5: Poe front end

The next stage after v4: a Poe front end over the same shared functions, so a repo can
define and compose tasks in `pyproject.toml` instead of Python. It wraps the functions
rather than replacing them, and the click `manage` command stays.

**M5.add: Poe task profiles.** `include_script` functions in pkutils (a library profile
first, then the `flask` profile once it exists) that build Poe tasks from the shared
functions, with a repo overriding or adding single tasks in its own `[tool.poe]`. The
profiles pass Poe's paths (`POE_ROOT`, `POE_PWD`) to the functions' `root` and `where`
parameters rather than resolving them again. One detail to test first: running tasks
inside an already-active uv environment (the `uv run --active --no-sync` convention)
through Poe's simple executor.

Exit: a repo that sets `[tool.poe] include_script` to a pkutils profile gets every
shared command as a Poe task, with the same results as `manage`.

## Releases

### V1: 3.1.0

The uv migration on PyPI through `publish.yml`.

### V2: v4

Semver 3, Python 3.11 and the shared `manage` CLI.

### V3: Poe front end

The shared tasks as Poe tasks, beside `manage`.

## Areas

Each phase belongs to one area.

**packaging: Packaging.** Build backend, metadata, version source and lock file.

**template: Template.** What other projects copy from this one.

**testing: Testing.** Property-based tests and their settings profiles.

**v4: Version 4.** The next major version: the shared `manage` command, first designed
in `.claude/handoff/design.md`, and the Poe front end that follows it.
