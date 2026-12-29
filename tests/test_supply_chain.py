"""Everything that is installed or run in CI and in the Docker image is pinned to its exact content."""

import re

import pytest

from gateway.config import ROOT

PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", re.M)
SOURCES = sorted(p.name for p in ROOT.glob("requirements*.in"))
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))


def pins(name):
    return {n.lower().replace("_", "-"): v for n, v in PIN.findall((ROOT / name).read_text())}


@pytest.mark.parametrize("source", SOURCES)
def test_lock_files_are_up_to_date_and_hashed(source):
    lock = source.replace(".in", ".txt")
    assert pins(source).items() <= pins(lock).items(), f"recompile {lock}, see requirements.in"
    text = (ROOT / lock).read_text()
    for entry in re.split(r"\n(?=\S)", text):
        if PIN.match(entry):
            assert "--hash=sha256:" in entry, entry.splitlines()[0]


def test_tests_run_with_the_versions_that_are_served():
    assert pins("requirements.txt").items() <= pins("requirements-dev.txt").items()


def test_base_image_and_actions_are_pinned():
    images = re.findall(r"^FROM (\S+)", (ROOT / "Dockerfile").read_text(), re.M)
    assert images and all(re.search(r"@sha256:[0-9a-f]{64}$", i) for i in images)
    for path in WORKFLOWS:
        text = path.read_text()
        for action in re.findall(r"uses: (\S+)", text):
            assert re.search(r"@[0-9a-f]{40}$", action), f"{path.name}: {action}"
        assert "permissions:\n  contents: read\n" in text
        assert "secrets." not in text and "pull_request_target" not in text
