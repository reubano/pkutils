#!/usr/bin/env bash
# Runs the working tree's tests with coverage in a Linux container.
#
# Covers the non-UTF-8 file name tests, which macOS can't run. Needs Docker and network
# access. Mounts the repo read-only and tests a copy.
#
# Usage (from the repo root): bash .claude/land/linux_suite.sh [image]
set -euo pipefail
docker run -i --rm -v "$PWD":/src:ro "${1:-python:3.12-slim}" bash -s <<'IN'
set -euo pipefail
apt-get update -qq >/dev/null && apt-get install -y -qq git >/dev/null 2>&1
pip install -q uv 2>/dev/null
mkdir /work && cd /src && tar --exclude=./.git --exclude=./.venv --exclude=./.tox -cf - . | tar -xf - -C /work
cd /work && git config --global --add safe.directory /work && git init -q
git config --global user.email a@example.com && git config --global user.name a
uv sync --locked --group dev -q
uv run --no-sync python -m manage test --cov 2>&1 | grep -E '^FAILED|^E  |TOTAL|passed|failed'
IN
