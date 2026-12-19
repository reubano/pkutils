============
Contributing
============

Contributions are welcome and greatly appreciated! Every little bit helps, and credit
will always be given.

When contributing, please mimic the coding style/conventions used in this repo. If you
add new classes or functions, please add the appropriate doc blocks with examples. Also,
make sure the linter and tests pass.

Not sure how to contribute? Here are some way.

Types of Contributions
----------------------

Report Bugs
~~~~~~~~~~~

Report bugs at https://github.com/reubano/pkutils/issues.

If you are reporting a bug, please include:

- Your operating system name and version.
- Any details about your local setup that might be helpful in troubleshooting.
- Detailed steps to reproduce the bug.

Fix Bugs
~~~~~~~~

Look through the GitHub issues_ for anything tagged with ``bug`` and hack away.

Implement Features
~~~~~~~~~~~~~~~~~~

Look through the GitHub issues_ for anything tagged with ``feature`` and hack away.

Write Documentation
~~~~~~~~~~~~~~~~~~~

pkutils could always use more documentation, whether as part of the official docs, in
docstrings, or even on the web in blog posts, articles, etc. Feel free to contribute any
type of documentation.

Submit Feedback
~~~~~~~~~~~~~~~

The best way to send feedback is to file an issue at
https://github.com/reubano/pkutils/issues.

If you are proposing a feature:

- Explain in detail how it would work.
- To make it easier to implement, Keep the scope as narrow as possible.
- Remember that this is a volunteer-driven project, and that contributions are welcome
  :)

Get Started!
------------

Ready to contribute? Here's how to set up ``pkutils`` for local development.

1. Fork the ``pkutils`` repo on GitHub and clone

.. code-block:: bash

    git clone git@github.com:<your_username>/pkutils.git
    cd pkutils

2. Install uv_, then create the development environment and install the git hooks

.. code-block:: bash

    uv sync --group dev
    uv run pre-commit install

3. Create a branch for local development

.. code-block:: bash

    git checkout -b name-of-your-bugfix-or-feature

4. Make your changes, format them, and run the linters and tests

.. code-block:: bash

    uv run python -m manage prettify --all
    uv run python -m manage lint --all
    uv run python -m manage test --tox

5. Commit your changes and push your branch to GitHub

.. code-block:: bash

    git add .
    git commit -m "Your detailed description of your changes."
    git push origin name-of-your-bugfix-or-feature

6. Submit a pull request on the pkutils repo_.

Common Commands
---------------

A dev-only task runner, ``manage`` (not included in the wheel or sdist), wraps the
checks.

.. code-block:: bash

    uv run python -m manage --help          # lists every command
    uv run python -m manage test            # runs tests in the active Python
    uv run python -m manage test --tox      # tests every supported Python, via tox
    uv run python -m manage lint            # lints Python files
    uv run python -m manage lint --rst      # lints RST
    uv run python -m manage lint --all      # also lints YAML, block spacing, names,
                                            # dependencies, kept casts, actions, and
                                            # types
    uv run python -m manage prettify        # formats Python
    uv run python -m manage prettify --rst  # formats RST
    uv run python -m manage prettify --all  # formats everything
    uv run python -m manage upgrade         # relocks to the newest releases and syncs
    uv run python -m manage build           # builds and checks the wheel and sdist

``prettify`` can't format Python files with invalid UTF-8 names. The ruff steps refuse
without modifying them. The other steps still run, and the command exits 1.

Write each ``exclude`` path in ``.yamlfmt`` relative to the project root, without a
leading ``./``. An exclusion written as an absolute path, or with a leading ``./``, has
no effect.

Releasing
---------

``manage bump minor`` (or ``major``, ``patch``, ``m``, ``n``, ``p``, or a version) bumps
the version files and the changelog date for you to commit, and a bare ``manage bump``
prints the current version; ``manage release`` then tags and pushes, and CI publishes to
PyPI and creates the GitHub release.

``manage bump`` always sets the ``[project]`` version in pyproject.toml. It also sets
the ``__version__ = "X.Y.Z"`` line in each version file, and dates the changelog. Both
are configurable in pyproject.toml, with paths relative to the project root. Each
version file needs exactly one unindented ``__version__ =`` line. One inside a docstring
counts too, so indent any ``__version__`` example. The defaults are:

.. code-block:: toml

    [tool.pkutils.release]
    changelog = "CHANGES.rst"
    version-files = ["<package>/__init__.py"]  # [] sets no file besides pyproject.toml

Pull Request Guidelines
-----------------------

Before you submit a pull request, check that it meets these guidelines:

1. The pull request includes tests. Docstring examples (doctests) show typical usage,
   with a few examples at most. Edge cases and everything else go in pytest unit tests,
   which never repeat a doctest. Coverage stays at 100% (lines and branches).
2. If the pull request adds functionality, the docs should be updated. Put your new
   functionality into a function with a docstring, and add the feature to the list in
   README.rst.
3. New code is fully type annotated (run the type checks with ``manage lint --all``).

.. _issues: https://github.com/reubano/pkutils/issues

.. _repo: https://github.com/reubano/pkutils

.. _uv: https://docs.astral.sh/uv/
