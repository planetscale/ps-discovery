"""What the wheel built from pyproject.toml holds.

The release workflow publishes the sdist and the wheel to PyPI. These tests
read pyproject.toml with the setuptools that builds the package, so they see
the package list the build sees.
"""

from pathlib import Path

from setuptools.config.pyprojecttoml import read_configuration

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = ROOT / "pyproject.toml"


def packages():
    """The packages that go into the wheel, found as the build finds them."""
    return set(read_configuration(PYPROJECT)["tool"]["setuptools"]["packages"])


def test_the_package_is_built_as_ps_discovery():
    """Catches a change to the distribution name, which would publish the
    package to PyPI under a name other than ps-discovery."""
    project = read_configuration(PYPROJECT, expand=False)["project"]
    assert project["name"] == "ps-discovery"


def test_the_wheel_installs_only_planetscale_discovery():
    """Catches a directory outside planetscale_discovery, such as requirements/,
    installed as a top-level package next to it."""
    assert {name.split(".")[0] for name in packages()} == {"planetscale_discovery"}


def test_the_wheel_holds_every_subpackage():
    """Catches a package filter that keeps planetscale_discovery but drops a
    subpackage, which installs a tool that fails on import."""
    on_disk = {
        ".".join(init.parent.relative_to(ROOT).parts)
        for init in (ROOT / "planetscale_discovery").rglob("__init__.py")
    }
    assert "planetscale_discovery.cloud.analyzers" in on_disk
    assert on_disk - packages() == set()
