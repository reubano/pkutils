"""Registers the Hypothesis settings profiles (pick one with ``HYPOTHESIS_PROFILE``)."""

from __future__ import annotations

import os

from hypothesis import settings

# ci: reproducible and quick; dev: more examples, with Hypothesis' default deadline
settings.register_profile("ci", max_examples=100, deadline=None, derandomize=True)
settings.register_profile("dev", max_examples=500)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
