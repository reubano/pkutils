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
copy (`[tool.tox]` env list with `lint` and `floors`, the two workflows,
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

What belongs in the package, and not in a shared Claude skill, was settled on
2026-12-27. The first question answered yes decides:

1. Does it only make sense in one repo? It stays in that repo.
2. Does it need Claude, a session, or the user's staged changes? It is a skill.
3. Does someone have to judge the result? It is a skill, and its scripts only give
   leads.
4. Is it a clear pass or fail, or an automatic fix? It belongs here, so that a person or
   CI can run it without Claude.

Skills call `manage`, and nothing here calls a skill. `/tidy` runs `manage lint` first,
then looks only at what needs judgment. The check that counts helpers with a single use
stays in the repo that has it, because whether a helper is worth keeping is a judgment.

**M3.commands: Shared commands.** The shared core: `clean`, `check` (staged changes),
`prettify`, `lint`, `test`, `build`, `bump`, `release`, and `upgrade`, plus `--ratchet`
on `lint` and `test`. `bump` and `release` stay separate commands, as in 3.1: `bump`
edits the version files and the changelog date for the user to commit, and `release`
tags and pushes; `bump` keeps its own implementation and doesn't import ongeza (the
version-bump tool), but borrows its good ideas: refusing a version that is already
tagged at bump time, a file override for layouts the default set misses, and an error
that lists the valid bump types. `release` signs with sigstore (PyPI ignores gpg
signatures). `release --dry-run` keeps the local build and check, `release-notes`
turns a changelog section into release notes, `missing` lists versions missing from
PyPI or GitHub (and what each release shipped, which a skill script reports today),
`backfill` completes an incomplete historical release, and a local
`publish` stays for emergencies. `build` runs `uv build`
against whatever backend the repo declares; every library builds with `uv_build` pinned
below uv's next minor version, `upgrade` raises that bound, and an optional lint check
flags a repo off the standard. The code starts from the most complete existing CLI,
split by command, and runs on Python 3.11 (ruff `target-version` and pyright
`pythonVersion` at 3.11): its 3.12 syntax (type aliases and generics, about six lines)
is rewritten with `TypeAlias`, `TypeVar`, and `from __future__ import annotations` as it
moves in. `register` (PyPI no longer needs it), `require`, and `pipme` (`uv.lock`
replaces them) are dropped.

Open items for M3.commands:

- replace the `_TagAction`/`_TagStep` plan interpreter in `release` with one direct
  tagging function and a run/preview helper.

**M3.checks: Shared lint checks.** The checks any library can use, each a `lint` flag:
docstring style (summaries, `Args:` vs `Keyword Args:`, examples); RST rendering and
internal links; and dependency rules (`--deps`: each required dependency imported at run
time, optional imports guarded by `ImportError`, pre-commit pins matching `uv.lock`) and
bounds against PyPI. The docstring checks include the public-docstring rule (a docstring
on every public name, even in a private `_x.py` module, where ruff's `D10x` codes never
fire; overloads, property setters, and `...` bodies excepted), scoped to the `D10x`
codes the project enables: functions and methods always, classes only with `D101`. A
repo that copied that rule keeps its copy until it adopts this check. They move in from
the project that has them today; its other checks stay repo-local.

These house rules are shared too (settled 2026-12-27), because they apply to every repo:

- **Spacing** (`--spacing`): a blank line around each `if`, `for`, `while`, and `with`
  block, which `prettify` adds.
- **Public names** (`--names`): a module's public names are the ones other modules use.
  This replaces the earlier ruling that kept the check repo-local.
- **Constant order**: logger, type aliases, then constants, private before public.
  `prettify` fixes it, with the `lift_constants.py` that `/tidy` runs today.
- **Define before use**: every function, class, and method sits above its first use,
  except within a call cycle. It starts from `/tidy`'s `helper_order.py`, which checks
  only the private helpers on lines a diff added, so it needs a whole-file mode.
- **Shipped text**: no plan codes or internal docs paths in docstrings, comments, tests,
  or messages. The codes come from the planning TOML, so this adds no setting. Terms
  that only one repo bans stay in that repo.

Each script leaves its skill once the check ships, and the skill calls `manage` instead.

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

**M3.standard: Standard settings.** The package ships the standard Ruff, pytest, and
coverage settings (for example, `max-complexity = 8` and `max-returns = 1`), and a lint
compares each repo's `pyproject.toml` with them. A difference fails unless a comment
beside it gives the reason. Once this ships, it replaces copying those settings by hand
(M2.add).

**M3.extra: The `cli` extra and the frozen helpers.** The CLI's dependencies go in a
`cli` extra, so build environments that need only the helpers stay light; installed
without it, `manage` tells the user to install `pkutils[cli]`. The old `setup.py`
helpers stay frozen through 4.x, so published sdists that use them still build, and 4.x
is never yanked, so a sdist that pins `pkutils<5` keeps building after v5 removes them
(M6.remove). In v4 a helper raises a `FutureWarning` instead of a `DeprecationWarning`,
because build front ends hide the latter; its message names pkutils 5 as the removal
version and gives both fixes, pinning `pkutils<5` or declaring the metadata in
`pyproject.toml`. The README gains a migration guide that names a modern replacement for
each helper and for each name pkutils only exposed by accident, and the warning links to
it. pkutils' own floor rises to Python 3.11.

**M3.egg-refs: Direct references from `#egg=` lines.** `parse_requirements` yields an
`#egg=` line as a PEP 508 direct reference (`demo @ git+https://host/repo`) that keeps
its URL, extras, other fragment keys, and environment marker, instead of the
`name==version` pin or bare name 3.x gives; a local path still gives the pin. Changing a
frozen helper's output breaks semver, so it waits for v4. Its changelog line goes under
Changes and says that PyPI rejects uploads whose metadata has direct references, so a
project that uploads declares its dependencies statically. The working implementation
and its tests are a local git stash named "4.0: parse_requirements yields #egg= lines as
PEP 508 direct references (unspaced markers fixed)"; `git stash show -p` on that entry
gives its `pkutils/_legacy.py` and `tests/test_legacy.py` changes.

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
(the workaround can go once the floor reaches that release), `error`, or `skipped`; the
checks themselves stay repo-local.

**M3.planning: Planning checks and the forward-track page.** The gameplan loader
(phases, milestones, slices, and decisions in planning TOML beside each Markdown plan)
and the forward-track page builder, with its template, style sheet, and schema, as a
`manage plan` command: check every plan in `_docs/gameplans` and write the page. With
them come the external tripwires (`lint --external`: through `gh`, whether each GitHub
issue or repository a slice waits for has closed or appeared, reported as `waiting`,
`tripped`, `dropped`, or `unknown`) and the internal-docs lint (for example, a plan that
claims its own status). All move in from the project that has them today, their imports
of that project's internals (guards, paths, its frozen mapping, its RST checks) replaced
on the way.

**M3.docs: Docs build (optional).** A `docs` command that builds the Sphinx docs. It can
also publish the built site to a pages branch (`gh-pages`), with ideas taken from the
retired `gup` script in the author's `bin` repo (now `attic/gup`).
Publishing goes through a separate git worktree, so the user's branch, working tree, and
stash are never touched. When the build fails, it stops and publishes nothing. The build
command and the output folder are settings, not a hardcoded list of files.

**M3.flask: Flask profile (deferred).** A `pkutils[flask]` extra that `profile =
"flask"` in `[tool.pkutils]` turns on, with the Flask API commands (`serve`, `deploy`,
`add_keys`), written from the first Flask repo that joins; commands that differ between
Flask repos stay repo-local. Each Flask repo joins the next time it is edited.

**M3.selftest: Self-check before each release.** CI runs pkutils' own commands on itself
before each release, since every repo's daily upgrade pulls a new release at once (the
hold-back window does not apply to libraries maintained here) and a bad one would break
all their gates the same day. The Windows CI job, which only reports in 3.1
(`continue-on-error`), becomes blocking, so fix what it finds first.

**M3.adopt: Adoption checklist.** A short section listing what each repo does to adopt
v4, so its plan can cite it: add `pkutils[cli]` to the dev group and run `uv sync`;
write the `[tool.pkutils]` table, setting only what differs from the defaults; run
`manage --help` and each command the README, land gates, and CI call, to check every old
command has a replacement; delete the old task runner and its helper scripts, and remove
any `manage` entry from `[project.scripts]` and setuptools `py-modules` in the same
change, then reinstall the project once (`uv sync --reinstall-package <project>`) so the
removed entry point doesn't delete pkutils' `bin/manage`; point the README, land gates,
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
(where `poe` was run), and `POE_CONF_DIR` reach every task, so the shared functions need
not find the root or resolve their paths on their own. v4 still ships click first,
because the existing CLIs are already click apps and moving them needs almost no
rewriting; the shared functions stay free of click so Poe can wrap them next (M5). mise
(remote git tasks, one runner across non-Python repos too) is the main alternative;
Invoke and Just were ranked lower.

## M4: Property-based tests

Hypothesis tests, with a focused scope. The conventions:
- settings profiles in `tests/conftest.py`: `ci` (`max_examples=100, deadline=None,
  derandomize=True`, the default) and `dev` (`max_examples=500, derandomize=False`),
  picked with the `HYPOTHESIS_PROFILE` environment variable; `fuzz.yml` runs `dev`
  weekly;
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
- `_parse_version` round trip: `_parse_version(v) == _parse_version(f"v{v}") == v` for every
  `X.Y.Z`;
- every bump increases the version: `Version(_bump_version(v, b)) > Version(v)` for each
  bump type;
- a patch bump keeps major and minor.

**M4.extend: The remaining targets.** `_replace_version_line` round trip (replacing `old`
with `new`, then `new` with `old`, gives back the source when exactly one line assigns
`old`, no line assigns `new`, and that line has no trailing blanks, which the replace
drops), and the `_legacy` properties for C4 (`#egg=` names), C5 (equal versions hash
equally), and C6 (`Dictlike` copy and pickle), each landing with its fix if the freeze
ruling allows one. Then these `manage` targets:
- round trips: dating a version with `_add_release_date`, then reading it back with
  `_gen_changelog_releases`, finds one section for it with that date and its body
  unchanged; `build_pinned_config` then `_gen_hook_pins` gives the locked versions, with
  every other character kept; the ratchet's rewritten pyproject reads back the new
  ceiling and day, with every other line kept; the table-aware bump changes only the
  `[project]` span, and both rewrites re-parse the result with `tomllib` and refuse
  any other change;
- strategies in place of example tables: `_gen_missing_tags` output is sorted by
  `Version`, holds no published tag, and doesn't depend on input order; `_split_staged`
  and `filter_paths` put each name in at most one place, and splitting `a + b` equals
  splitting each;
- no crash on valid input: `_gen_docstring_issues` on generated docstrings inside a
  fixed function skeleton, `_to_markdown` and `_gen_changelog_releases` on arbitrary
  text, and `_parse_exclude_newer` raising only `ClickException` for a bad value;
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

## M6: v5

The release after v4 that removes the frozen `setup.py` helpers, once nothing still
builds with them.

**M6.usage: Usage check.** A repo-local command that repeats the usage check the removal
rule needs: public code search for `pkutils` imported in a `setup.py`, PyPI dependents,
and PyPI download counts by pkutils version. It lists each project that imports a helper
without a `pkutils<5` pin, so the check can be rerun until the rule holds, and the
projects it finds are the ones to tell.

**M6.maintain: The 4.x maintenance branch.** After v5 ships, 4.x gets security fixes and
fixes for builds that break, for 12 months, from a `4.x` branch. `manage release`
refuses any branch but `master` today, so it learns to release from a maintenance branch
whose version stays below the default branch's major, and `publish.yml` publishes a tag
from it. 4.x stays on PyPI after that, unyanked.

**M6.remove: Remove the frozen helpers.** Deletes `pkutils/_legacy.py`, the lazy loader
in `pkutils/__init__.py`, and their tests, and keeps a module `__getattr__` that raises
`ImportError` for each old name, naming the `pkutils<5` pin and the migration guide, so
a build log says how to fix the build. Its changelog line goes under Changes.

Removal rule: v5 ships only when all of these hold:

- the v4 `FutureWarning` (M3.extra) has been on PyPI for at least 12 months;
- the usage check (M6.usage) finds no actively maintained project that imports a helper
  without a `pkutils<5` pin, and each project it found earlier was told at least 3
  months before v5 ships;
- the 4.x branch can be released (M6.maintain).

Until they all hold, the helpers stay; removing any of them early contradicts this rule.

Exit: `import pkutils` exposes none of the old names, each raises the `ImportError`
above, and the migration guide stays in the README.

## Releases

### V1: 3.1.0

The uv migration on PyPI through `publish.yml`.

### V2: v4

Semver 3, Python 3.11, and the shared `manage` CLI.

### V3: Poe front end

The shared tasks as Poe tasks, beside `manage`.

### V4: v5

The frozen helpers removed, under the M6 removal rule.

## Areas

Each phase belongs to one area.

**packaging: Packaging.** Build backend, metadata, version source, and lock file.

**template: Template.** What other projects copy from this one.

**testing: Testing.** Property-based tests and their settings profiles.

**v4: Version 4.** The next major version: the shared `manage` command, first designed
in `.claude/handoff/design.md`, and the Poe front end that follows it.

**v5: Version 5.** The major version after v4: removing the frozen `setup.py` helpers.
