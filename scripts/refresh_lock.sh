#!/usr/bin/env bash
# Rebuild requirements.lock (server image) and requirements-dev.lock (CI) with
# hashes. Only takes releases at least COOLDOWN_DAYS old (default 7), so a
# hijacked release has time to be found and pulled before we install it.
#
#   scripts/refresh_lock.sh             # after editing requirements.txt / pyproject.toml
#   scripts/refresh_lock.sh --upgrade   # move every package to the newest allowed release
#
# For an urgent security fix newer than the cooldown: COOLDOWN_DAYS=0, and read the diff.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

cutoff="$(date -u -d "${COOLDOWN_DAYS:-7} days ago" +%Y-%m-%dT00:00:00Z)"
opts=(--universal --python-version 3.11 --generate-hashes --exclude-newer "$cutoff"
      --custom-compile-command scripts/refresh_lock.sh --quiet "$@")

uv pip compile requirements.txt "${opts[@]}" -o requirements.lock
# setuptools + wheel are the build backend, so CI can install the project itself
# with --no-build-isolation instead of fetching them unhashed.
echo "setuptools>=68.0
wheel" | uv pip compile requirements.txt pyproject.toml - --extra dev -c requirements.lock \
    --no-strip-extras "${opts[@]}" -o requirements-dev.lock
echo "Locked with releases up to $cutoff"
