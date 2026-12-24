"""The locks must match requirements.txt.

The image installs requirements.lock, so a pin edited only in requirements.txt
would look like protection without reaching the server (that is how the mcp<2
pin failed on 2026-08-07). Fix a failure with scripts/refresh_lock.sh.
"""

import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent
LOCKS = ["requirements.lock", "requirements-dev.lock"]


def _locked(name):
    out = {}
    for line in (ROOT / name).read_text().splitlines():
        if re.match(r"[A-Za-z0-9]", line):
            req = Requirement(line.rstrip("\\ "))
            out.setdefault(canonicalize_name(req.name), []).append(req)
    return out


@pytest.mark.parametrize("lock", LOCKS)
def test_lock_satisfies_requirements(lock):
    locked = _locked(lock)
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        want = Requirement(line)
        pins = locked.get(canonicalize_name(want.name))
        assert pins, f"{want.name} is missing from {lock}"
        for pin in pins:
            version = next(iter(pin.specifier)).version
            assert want.specifier.contains(version, prereleases=True), f"{lock}: {pin} violates {want}"


@pytest.mark.parametrize("lock", LOCKS)
def test_every_pin_is_exact_and_hashed(lock):
    entries = re.split(r"\n(?=[A-Za-z0-9])", (ROOT / lock).read_text())
    pins = [e for e in entries if re.match(r"[A-Za-z0-9]", e)]
    assert pins
    for e in pins:
        assert "==" in e.split("\n")[0] and "--hash=sha256:" in e, e.split("\n")[0]


def test_image_installs_the_lock_with_hashes():
    docker = (ROOT / "Dockerfile").read_text()
    assert "--require-hashes -r requirements.lock" in docker
