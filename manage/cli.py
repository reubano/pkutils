"""Groups the task runner's commands under one click entry point."""

import click

from ._build import BUILD_COMMAND, CLEAN_COMMAND
from ._lint import CHECK_COMMAND, LINT_COMMAND, PRETTIFY_COMMAND
from ._release import (
    BUMP_COMMAND,
    MISSING_COMMAND,
    RELEASE_COMMAND,
    RELEASE_NOTES_COMMAND,
)
from ._test import TEST_COMMAND
from ._upgrade import UPGRADE_COMMAND

_COMMANDS = (
    CLEAN_COMMAND,
    BUILD_COMMAND,
    CHECK_COMMAND,
    PRETTIFY_COMMAND,
    LINT_COMMAND,
    TEST_COMMAND,
    BUMP_COMMAND,
    RELEASE_COMMAND,
    RELEASE_NOTES_COMMAND,
    MISSING_COMMAND,
    UPGRADE_COMMAND,
)


@click.group()
def manager() -> None:
    """Runs this repo's development tasks."""


for command in _COMMANDS:
    manager.add_command(command)
