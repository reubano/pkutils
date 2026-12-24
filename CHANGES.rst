Changelog
=========

Here you can find the recent changes to pkutils.

v3.1.0 (Unreleased)
-------------------

New
~~~

- Added ``py.typed`` type hints.
- Added Python 3.10 through Python 3.15, and PyPy3.11 support.

Changes
~~~~~~~

- The setup.py helpers (``parse_requirements``, ``read``, ``get_status``, …) now raise a
  ``DeprecationWarning``. Declare metadata statically in ``pyproject.toml`` instead.
- Accessing module names exposed by accident (e.g., ``re``, ``semver``, …) warns too.
- Rebinding ``pkutils.LICENSES`` or ``pkutils.STATUSES``, which was never supported, no
  longer changes ``get_license`` or ``get_status``; mutate the table in place instead.
- The package metadata now follows Metadata 2.4: License-Expression replaces License,
  and Project-URL entries (home page, source, changelog, release notes, and issues)
  replace Home-page and Download-URL.
- ``Dictlike`` attribute access no longer reaches keys named ``__copy__`` or
  ``__deepcopy__``, since Python reserves dunder names; use ``[…]`` or ``.get(…)``.
- Building from source now needs Python 3.8 or later; Python 3.7 installs the wheel.
- pip now refuses to install on Python older than 3.7.

Fixes
~~~~~

- Loosened ``semver`` to accept any release from 2.2.1 on.
- ``parse_requirements`` now parses ``#egg=`` names with no version, finds ``egg=``
  anywhere in the URL fragment (not only right after the ``#``), and no longer reads a
  trailing segment that isn't a PEP 440 version (e.g., ``tools-3d``) as one.
- ``parse_requirements`` now drops trailing comments and later fragment keys from
  ``#egg=`` pins, e.g., ``#egg=demo-1.0&subdirectory=x`` returns ``demo==1.0``. It also
  ignores ``#egg=`` in comments and markers. Neither applies with ``dep=True``.
- ``Version`` objects that compare equal now hash equally.
- ``str(Version(b"…"))`` now returns its text instead of raising ``TypeError``.
- ``parse_module``'s ``Dictlike`` objects can now be copied, deep-copied, and pickled
  (pickling needs Python 3.8+).
- Checking a ``Version`` for equality with a non-``Version`` returns ``False`` instead
  of raising, and ordering one against a non-``Version`` raises ``TypeError``.

Documentation
~~~~~~~~~~~~~

- Rewrote the README, added plans for v4, and updated contributing docs for ``uv``.
- Backfilled the changelog from the project history.
- Fixed the README's description of the default ``__title__`` for ``__init__.py`` files.

Dev
~~~

- Migrated to ``uv`` with ``pytest``, and removed ``nose``/``Makefile``/``helpers``.
- Replaced ``manage.py`` with a dev-only ``manage`` task runner (``python -m manage``)
- Added ``ruff``, ``basedpyright``, coverage ratchet, and updated ``pre-commit`` hooks.
- Added commands to format and lint YAML/RST files and docstrings.
- Added a ``lint --names`` check for public names that no other module uses, and for
  exceptions not named ``error``, ``failure``, or ``cause``.
- ``lint --docstrings`` now flags public functions, classes, and methods without a
  docstring, which ruff skips in private modules.
- ruff now caps complexity at 8 and returns at 1, and bans ``typing.cast``.
- Added a ``lint --spacing`` check for blank lines around ``with``, ``while``, ``for``,
  and ``if`` blocks, which ``manage prettify`` adds.
- Added a ``lint --escapes`` check that ratchets the casts kept with ``# noqa: TID251``.
- Replaced Travis with GitHub Actions for testing, PyPI publishing, and GitHub releases.
- Added a weekly fuzz testing GitHub Actions job (``fuzz.yml``).
- Added a Windows test job to GitHub Actions that reports but doesn't block.
- The sdist now includes the tests and docs.

v3.0.2 (2021-12-28)
-------------------

Dev
~~~

- Set a minimum ``wheel`` version in the development requirements.

v3.0.1 (2021-12-23)
-------------------

Documentation
~~~~~~~~~~~~~

- Pointed the README's Travis badge at travis-ci.com.

v3.0.0 (2021-12-23)
-------------------

Changes
~~~~~~~

- Dropped Python 3.6 support and added Python 3.9 support.

Dev
~~~

- Bumped development requirements for Python 3.7 and later, and restored ``pippy``.

v2.1.1 (2021-12-23)
-------------------

Dev
~~~

- Allowed PyPy test failures on Travis.

v2.1.0 (2021-12-23)
-------------------

Fixes
~~~~~

- Loosened ``semver`` to accept any 2.x release from 2.2.1 on again.
- The sdist includes the ``LICENSE`` file again.

Dev
~~~

- Added ``manage prettify`` and configured ``manage lint`` to use ``tests/pylintrc``.
- ``manage test`` has new options and ``manage lint --strict`` now runs only ``pylint``.
- Removed the ``manage lint --compatibility`` option.

v2.0.0 (2020-07-29)
-------------------

Changes
~~~~~~~

- Dropped Python 2 support, and added Python 3.7 and 3.8 support.

Dev
~~~

- Dropped Python 2 from Travis, tox, and ``manage.py``; and bumped ``pylint`` to 2.x.
- Moved ``manage lint``'s Python 3 porting check behind a new ``--compatibility``
  option.

v1.2.1 (2020-07-29)
-------------------

Dev
~~~

- Pinned the ``pylint`` development requirement back to 1.x (``>=1.8.3,<2.0.0``).

v1.2.0 (2020-07-29)
-------------------

Fixes
~~~~~

- ``Version`` objects are now hashable, so ``hash`` no longer raises ``TypeError``.

Dev
~~~

- Bumped development requirements, and dropped unneeded requirements.
- Pointed ``manage lint`` at ``pkutils.py`` by default.

v1.1.1 (2020-07-07)
-------------------

Documentation
~~~~~~~~~~~~~

- Fixed a missing word in the README and removed a dangling footnote marker.

Dev
~~~

- Fixed the ``twine`` upload command in ``manage.py``.

v1.1.0 (2018-06-27)
-------------------

New
~~~

- Added ``get_user``, which gets the user name from an email address.
- Added ``get_license``, which gets the classifier from a license name (or ``public``).
- Added more licenses to ``LICENSES`` (GPL, LGPL, AGPL, and MPL variants, and Apache).

Changes
~~~~~~~

- ``LICENSES`` is now the bare license names (use ``get_license`` for the classifier).
- ``parse_module`` defaults ``__title__`` to the module's file name.

Removed
~~~~~~~

- ``pkutils.__title__``.

Documentation
~~~~~~~~~~~~~

- Documented that ``__title__`` is optional.
- Updated the README's ``setup.py`` example to use ``get_user`` and ``get_license``.

v1.0.0 (2018-04-07)
-------------------

Changes
~~~~~~~

- Dropped Python 3.4 support and added Python 3.6 support.

Dev
~~~

- Moved Travis and tox to Python 3.6, Travis' to PyPy3.5, and bumped requirement floors.

v0.13.6 (2017-02-28)
--------------------

Dev
~~~

- Stopped ``manage.py`` from cleaning between builds.

v0.13.5 (2017-02-28)
--------------------

Changes
~~~~~~~

- Pinned ``semver`` to releases before 2.7.3.

v0.13.4 (2016-06-24)
--------------------

Fixes
~~~~~

- Loosened ``semver`` to accept any 2.x release from 2.2.1 on again.

Dev
~~~

- Loosened the dev requirements, and removed ``pippy`` (tox now installs with ``pip``).
- Renamed the tox ``style`` environment to ``py27-style``.

v0.13.3 (2016-06-22)
--------------------

Dev
~~~

- Removed the ``builtins`` import from ``manage.py``, so it no longer needs ``future``.

v0.13.2 (2016-06-22)
--------------------

Fixes
~~~~~

- Installing from the sdist on Python 2 no longer fails when ``future`` isn't installed.

Dev
~~~

- Installed the same requirements on every Travis and tox Python version.

v0.13.1 (2016-06-22)
--------------------

Fixes
~~~~~

- Removed Python 2 ``future`` requirement, so importing no longer fails.

v0.13.0 (2016-06-22)
--------------------

New
~~~

- Added ``parse_module`` to read a module's dunder variables without importing them.
- Added ``Dictlike``, an object whose attributes are also accessible like a dict.
- Added an ``encoding`` argument to ``read`` and ``parse_requirements``.

Changes
~~~~~~~

- ``read``/``parse_requirements`` now raise for a missing file instead of giving ``""``.

Fixes
~~~~~

- Installing from the sdist no longer fails if ``semver`` isn't installed.

Documentation
~~~~~~~~~~~~~

- Added a ``parse_module`` example to the README's usage section.
- Updated the README's tested PyPy versions (PyPy2 5.1.1 and PyPy3 5.2.0-alpha1).

Dev
~~~

- Shipped the requirements files in the sdist (which dropped ``LICENSE`` from it).

v0.12.5 (2016-06-21)
--------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.13.0.

Changes
~~~~~~~

- Pinned ``semver`` to 2.2.x releases.
- On Python 2, ``future`` is limited to 0.15.x releases.
- Installing the wheel on Python 2 no longer installs ``future``.

Documentation
~~~~~~~~~~~~~

- Reformatted and reorganized the README.
- Gave the README's installation doc link a target.

Dev
~~~

- Added pip caching and PyPy2 5.1.1 to Travis, and dynamic requirements to Travis/tox.
- Loosened the development requirements from exact pins to compatible releases.

v0.12.4 (2015-12-30)
--------------------

Dev
~~~

- Computed the Python 2-only requirements as the difference from ``requirements.txt``.

v0.12.2 (2015-12-30)
--------------------

Dev
~~~

- Fixed a doctest and moved the Python 2 requirements to ``py2-requirements.txt``.

v0.12.1 (2015-12-30)
--------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.12.2.

Fixes
~~~~~

- Loosened ``semver`` to accept any 2.x release from 2.2.1 on.
- Loosened ``future`` on Python 2 to accept any release from 0.15.2 on.

Fixes
~~~~~

- Installing the wheel on Python 3 no longer installs ``future``.

Documentation
~~~~~~~~~~~~~

- Added a README index and moved detailed installation steps to ``INSTALLATION.rst``.

Dev
~~~

- Added PyPy3 to Travis and a ``make tox`` target.
- Added a ``--py3`` option to the ``pippy`` script.

v0.12.0 (2015-12-28)
--------------------

Documentation
~~~~~~~~~~~~~

- Updated the README's tested versions and ``setup.py`` example.

Dev
~~~

- Added a PyPy3 environment to tox.

v0.11.1 (2015-12-28)
--------------------

Documentation
~~~~~~~~~~~~~

- Updated the README's ``setup()`` example.

v0.11.0 (2015-12-28)
--------------------

New
~~~

- Added ``get_url`` and ``get_dl_url``, to get a project's repository and download URLs.

Documentation
~~~~~~~~~~~~~

- Improved the README's ``setup.py`` example and listed updated tested Python versions.
- Fixed the package name in the README's installation commands.

v0.10.2 (2015-12-28)
--------------------

Documentation
~~~~~~~~~~~~~

- Added a Travis build badge to the README.

Dev
~~~

- Installed ``future`` on Travis for Python 2.

v0.10.1 (2015-12-28)
--------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.2.

Documentation
~~~~~~~~~~~~~

- Moved the README's detailed installation instructions to a Footnotes section.
- Changed the contributing doc to run ``manage test --tox`` instead of ``manage tox``.

v0.10.0 (2015-12-28)
--------------------

Dev
~~~

- Moved the ``flake8`` complexity limit from ``manage lint`` back to ``setup.cfg``.

v0.9.2 (2015-12-28)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

Dev
~~~

- Added a ``--sudo`` option to ``pippy`` and fixed its boolean flag checks.
- Relaxed ``pylint``'s minimum public methods check to 0.

v0.9.1 (2015-12-26)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

Dev
~~~

- Fixed the ``parse_requirements`` doctest.

v0.9.0 (2015-12-26)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

New
~~~

- Added ``get_status`` (gets the development status), ``Version``, and ``STATUSES``.

Changes
~~~~~~~

- pkutils now requires ``semver`` (pinned to 2.2.1).

Documentation
~~~~~~~~~~~~~

- Added a ``get_status`` example to the README.

v0.8.0 (2015-12-26)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

Dev
~~~

- Added a ``pre-commit`` hook that runs ``helpers/check-stage``
- Added ``pippy`` to cache packages and wheels (tox uses it instead of ``pip``).
- Added ``tox`` to the ``Makefile`` help and excluded ``.tox`` from ``flake8``.

v0.7.3 (2015-12-26)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

Dev
~~~

- Stopped ``manage test`` from also running the ``tests/test.py`` script.

v0.7.2 (2015-12-26)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

Dev
~~~

- ``manage.py`` stops at the first failing step and exits with its status.
- ``clean`` runs once per release instead of in each build script.

v0.7.1 (2015-12-23)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

New
~~~

- Declared PyPy support in the package classifiers.

Changes
~~~~~~~

- ``future`` is required only on Python 2.

Dev
~~~

- Replaced ``manage tox`` with ``manage test --tox``, which runs with ``nosetests``.

v0.7.0 (2015-12-23)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

New
~~~

- Added Python 3 (3.4 and 3.5) and PyPy support, which adds a ``future`` requirement.

Changes
~~~~~~~

- ``read`` and ``parse_requirements`` read files as UTF-8.
- ``parse_requirements`` yields an empty string for a missing file instead of raising.

v0.6.2 (2015-12-23)
-------------------

Tagged only; not published to PyPI. Its changes first shipped in 0.10.0.

Fixes
~~~~~

- Fixed a typo in the package summary ("Packing" -> "packaging").

Documentation
~~~~~~~~~~~~~

- Expanded the README with new sections and badges, and converted it from .md to .rst.
- Added ``virtualenv`` setup steps to the contributing doc.

Dev
~~~

- Enabled ``nose`` coverage reports and added a ``--strict`` option to ``manage lint``.

v0.6.1 (2015-11-02)
-------------------

Documentation
~~~~~~~~~~~~~

- Revised the module docstring's with a ``parse_requirements`` example.

v0.6.0 (2015-11-02)
-------------------

New
~~~

- First release on PyPI, with ``read``, ``parse_requirements``, and ``LICENSES``.
