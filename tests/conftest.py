"""Registers the Hypothesis settings profiles (pick one with ``HYPOTHESIS_PROFILE``)."""

from __future__ import annotations

import os

from hypothesis import settings

# ci: reproducible and quick; dev: more examples, picked at random.
settings.register_profile("ci", max_examples=100, deadline=None, derandomize=True)
settings.register_profile("dev", max_examples=500, derandomize=False)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
