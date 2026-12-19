pkutils: a Python packaging library
===================================

|ci| |versions| |pypi|

Index
-----

Introduction_ | Requirements_ | Motivation_ | Usage_ | Installation_ | `Project
Structure`_ | `Design Principles`_ | Development_ | Contributing_ | License_

Introduction
------------

pkutils is a Python packaging library_ in transition. Python packaging has moved from
``setup.py`` files to ``pyproject.toml``, and pkutils is moving with it. pkutils 3
builds a dynamic ``setup.py`` from a static ``__init__.py``; pkutils 4 will instead
build a dynamic ``__init__.py`` from a static ``pyproject.toml``.

*What pkutils will do.* pkutils 4 will migrate ``setup.py`` projects to
``pyproject.toml``, read their metadata at runtime, and, through a ``manage`` command,
check, test, release, and upgrade them (see Usage_).

*What pkutils does today.* pkutils 3 provides helpers for a package's ``setup.py`` file
that:

- Parses requirements files
- Determine your project's development status
- Reads text files
- and much more...

*Why switch.* Build tools and installers read a static ``pyproject.toml`` without
running any of your code, every modern build backend supports it, and setuptools has
deprecated running ``setup.py`` directly.

.. note::

    The ``setup.py`` helpers are deprecated: declare project metadata statically in
    ``pyproject.toml`` instead. The helpers will keep working until pkutils 5, but won't
    get new features. Existing ``setup.py`` files will still build, but accessing a
    helper (e.g. ``pkutils.parse_requirements``) raises a ``DeprecationWarning``.

Requirements
------------

pkutils supports Python 3.7 and later. CI tests each version: the full test suite on
CPython 3.8–3.15 and PyPy3.11, and the installed wheel (its import and doctests) on 3.7.
On Python 3.7, pip installs the wheel. Building pkutils from source needs Python 3.8 or
later.

Motivation
----------

pkutils began as a way to compute a package's metadata in ``setup.py``. The metadata
lived in static ``__init__.py`` attributes (``__version__``, ``__author__``, etc.) and
requirements files, and ``setup.py`` read them at build time. That kept the metadata in
one place, but only by running code at build time. It was also hard to get right.

pkutils 4 flips the direction. The metadata lives statically in ``pyproject.toml``, and
the package's ``__init__.py`` reads it from the installed distribution at runtime.
pkutils will also check everything else against ``pyproject.toml``: dependency floors,
lock file, pre-commit pins, and the package's own ``__version__``. A ``manage`` command
will lint project code, run its tests, and create new releases.

.. _library:

Usage
-----

Future: pkutils 4
~~~~~~~~~~~~~~~~~

pkutils 4 isn't released yet. The plan is for it to:

- *Migrate ``setup.py`` projects* to ``pyproject.toml``: their metadata, dependencies,
  and ``.ini`` files.
- *Read project metadata* like ``__version__``, ``__title__``, ``__description__``,
  ``__license__``, etc. to keep ``__init__.py`` in sync with ``pyproject.toml``.
- *Lint, test, and build projects* with a shared ``manage`` command
- *Create project releases* by bumping the version files, updating the changelog,
  tagging the release, and publishing to PyPI
- *Upgrade a project's dependencies* by relocking to the newest releases it works on

``pyproject.toml``

.. code-block:: toml

    [project]
    name = "my_package"
    version = "0.5.4"
    description = "My super awesome great package"
    readme = "README.rst"
    authors = [{name = "Reuben Cummings", email = "reubano@gmail.com"}]
    license = "MIT"
    dependencies = ["semver>=2.2.1"]

    [project.urls]
    Homepage = "https://github.com/reubano/my_package"

    [dependency-groups]
    dev = ["pkutils[cli]>=4"]

    [build-system]
    requires = ["uv_build>=0.13.14,<0.14.0"]
    build-backend = "uv_build"

.. code-block:: bash

    uv sync
    uv run manage lint
    uv run manage test
    uv run manage bump minor
    uv run manage release

Current: the legacy ``setup.py`` helpers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

pkutils 3's helpers are deprecated (see the note in the Introduction_) but still work.
Use them directly as a Python library.

``my_package/__init__.py``

.. code-block:: python

    __version__ = '0.5.4'

    __title__ = 'my_package'
    __author__ = 'Reuben Cummings'
    __description__ = 'My super awesome great package'
    __email__ = 'reubano@gmail.com'
    __license__ = 'MIT'
    __copyright__ = 'Copyright 2015 Reuben Cummings'

Set ``__title__`` explicitly in your Python file. If you leave ``__title__`` unset,
pkutils uses the file name without its extension (e.g. ``my_package`` for
``my_package.py``).

``setup.py``

.. code-block:: python

    import pkutils

    try:
        from setuptools import setup
    except ImportError:
        from distutils.core import setup

    requirements = list(pkutils.parse_requirements('requirements.txt'))
    dependencies = list(pkutils.parse_requirements('requirements.txt', True))
    dev_requirements = list(pkutils.parse_requirements('dev-requirements.txt'))
    readme = pkutils.read('README.rst')
    module = pkutils.parse_module('my_package/__init__.py')
    version = module.__version__
    project = module.__title__
    email = module.__email__
    user = pkutils.get_user(email)

    setup(
        name=project,
        version=version,
        description=module.__description__,
        long_description=readme,
        author=module.__author__,
        author_email=email,
        install_requires=requirements,
        tests_require=dev_requirements,
        dependency_links=dependencies,
        setup_requires=['pkutils'],
        url=pkutils.get_url(project, user),
        download_url=pkutils.get_dl_url(project, user, version),
        classifiers=[
            pkutils.get_license(module.__license__),
            pkutils.get_status(version),
            ...
        ],
        # ...
    )

This is then converted into something like the following:

.. code-block:: python

    ...

    setup(
        name='my_package',
        version='0.5.4',
        description='My super awesome great package',
        long_description='my_package: a super awesome great...',
        author='Reuben Cummings',
        author_email='reubano@gmail.com',
        install_requires=['semver==2.2.1'],
        tests_require=['semver==2.2.1', 'wheel==0.24.0', 'flake8==2.5.1', ...],
        dependency_links=[],
        setup_requires=['pkutils'],
        url='https://github.com/reubano/my_package',
        download_url='https://github.com/reubano/my_package/archive/v0.5.4.tar.gz',
        classifiers=[
            'License :: OSI Approved :: MIT License',
            'Development Status :: 3 - Alpha',
            ...
        ],
        # ...
    )

Installation
------------

The ``setup.py`` helpers run while a package builds. A ``setup.py`` project should list
pkutils in its build requirements, not in its dependencies:

.. code-block:: toml

    [build-system]
    requires = ["setuptools", "pkutils"]
    build-backend = "setuptools.build_meta"

To use pkutils from your own code, install it with ``pip``

.. code-block:: bash

    pip install -U pkutils

or add it to a uv_ project

.. code-block:: bash

    uv add pkutils

pkutils 4's ``manage`` command will be a development tool: add ``pkutils[cli]`` to a dev
dependency group rather than to the project's dependencies

.. code-block:: bash

    uv add --dev 'pkutils[cli]'

Project Structure
-----------------

.. code-block:: bash

    ┌── .github
    │   ├── dependabot.yml
    │   └── workflows
    ├── .pre-commit-config.yaml
    ├── .yamlfmt
    ├── CHANGES.rst
    ├── CONTRIBUTING.rst
    ├── LICENSE
    ├── README.rst
    ├── conftest.py
    ├── manage
    │   ├── __init__.py
    │   ├── __main__.py
    │   ├── _build.py
    │   ├── _docstyle.py
    │   ├── _files.py
    │   ├── _lint.py
    │   ├── _lint_bounds.py
    │   ├── _lint_deps.py
    │   ├── _lint_rst.py
    │   ├── _project.py
    │   ├── _ratchet.py
    │   ├── _release.py
    │   ├── _run.py
    │   ├── _test.py
    │   ├── _upgrade.py
    │   └── cli.py
    ├── pkutils
    │   ├── __init__.py
    │   ├── _legacy.py
    │   └── py.typed
    ├── pyproject.toml
    ├── tests
    │   ├── __init__.py
    │   ├── conftest.py
    │   ├── data
    │   │   ├── dev-requirements.txt
    │   │   └── requirements.txt
    │   ├── manage
    │   ├── test_init.py
    │   └── test_legacy.py
    └── uv.lock

Design Principles
-----------------

- ``pyproject.toml`` is the single source of a project's metadata
- minimize external dependencies
- prefer functions over objects
- keep the API as simple as possible

Development
-----------

pkutils uses uv_ for its environment and tox_ for the other Pythons. A dev-only task
runner, ``manage`` (not included in the wheel or sdist), wraps the checks:

.. code-block:: bash

    uv sync --group dev
    uv run python -m manage --help

See the `contributing doc`_ for the git hooks, the common commands, and releasing.

Contributing
------------

Please mimic the coding style/conventions used in this repo. If you add new classes or
functions, please add the appropriate doc blocks with examples. Also, make sure the
linters and tests pass.

Please see the `contributing doc`_ for more details.

License
-------

pkutils is distributed under the `MIT License`_.

.. |ci| image:: https://github.com/reubano/pkutils/actions/workflows/ci.yml/badge.svg
    :target: https://github.com/reubano/pkutils/actions/workflows/ci.yml

.. |versions| image:: https://img.shields.io/pypi/pyversions/pkutils.svg
    :target: https://pypi.python.org/pypi/pkutils

.. |pypi| image:: https://img.shields.io/pypi/v/pkutils.svg
    :target: https://pypi.python.org/pypi/pkutils

.. _contributing doc: https://github.com/reubano/pkutils/blob/master/CONTRIBUTING.rst

.. _mit license: http://opensource.org/licenses/MIT

.. _tox: https://tox.wiki/

.. _uv: https://docs.astral.sh/uv/
