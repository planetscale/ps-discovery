"""The release workflow builds the package it publishes with hash-pinned tools.

The build-dist job builds the sdist and the wheel that publish-pypi uploads to
PyPI. It installs its build tools from requirements/build-lock.txt with
--require-hashes and builds with --no-isolation, so the build fetches nothing
by version range.
"""

import re
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from setuptools.config.pyprojecttoml import load_file

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
LOCK = ROOT / "requirements" / "build-lock.txt"


def build_dist():
    """The build-dist job, as GitHub Actions reads it."""
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["build-dist"]


def commands():
    """Each command the build-dist job runs, with line continuations joined."""
    text = "\n".join(step.get("run", "") for step in build_dist()["steps"])
    text = re.sub(r"\\\n\s*", " ", text)
    return [line.strip() for line in text.splitlines() if line.strip()]


def locked():
    """{name: (version, hash count)} for each entry in the build lock."""
    entries = {}
    for block in re.split(r"\n(?=[A-Za-z0-9])", LOCK.read_text()):
        match = re.match(r"([A-Za-z0-9_.-]+)==([^\s;\\]+)", block)
        if match:
            name, version = match.groups()
            hashes = len(re.findall(r"--hash=sha256:", block))
            entries[canonicalize_name(name)] = (version, hashes)
    return entries


def test_build_dist_installs_its_tools_only_from_the_hash_pinned_lock():
    """Catches a pip install in build-dist that skips the hash check or the
    lock, such as `pip install build==1.6.1`."""
    installs = [c for c in commands() if re.search(r"\bpip\b.*\binstall\b", c)]
    assert installs == [
        "python -m pip install --require-hashes --only-binary :all:"
        " -r requirements/build-lock.txt"
    ]


def test_build_dist_builds_without_isolation():
    """Catches a build in an isolated environment, which fetches
    [build-system].requires from PyPI by version range."""
    builds = [c for c in commands() if re.search(r"-m build\b", c)]
    assert builds == ["python -m build --no-isolation"]


def test_the_lock_pins_every_build_tool_with_a_hash():
    """Catches a build requirement in pyproject.toml that the lock does not
    pin, which --no-isolation reports only when a release tag builds, and a
    lock entry without a hash."""
    requires = load_file(ROOT / "pyproject.toml")["build-system"]["requires"]
    tools = [Requirement(text) for text in ["build", *requires]]
    assert [tool.name for tool in tools] == ["build", "setuptools", "wheel"]

    lock = locked()
    assert [tool.name for tool in tools if tool.name not in lock] == []
    assert [
        f"{tool.name}=={lock[tool.name][0]} vs {tool.specifier}"
        for tool in tools
        if lock[tool.name][0] not in tool.specifier
    ] == []
    assert [name for name, (_, hashes) in lock.items() if hashes == 0] == []


def test_build_dist_runs_the_python_the_lock_is_compiled_for():
    """Catches a change to the job's Python without a new lock. The lock is
    compiled for Python 3.11. On 3.10, build needs tomli, which it does not
    pin."""
    setup = [s for s in build_dist()["steps"] if "setup-python" in s.get("uses", "")]
    assert [s["with"]["python-version"] for s in setup] == ["3.11"]
