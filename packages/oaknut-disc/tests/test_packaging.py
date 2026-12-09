"""oaknut-disc installs every filesystem and decoder the workspace offers.

The workspace installs every package, so a missing dependency never shows
in the test suite: ``disc`` simply lacks the format once installed from
PyPI (as ZIP archives did in 14.0.1).
"""

import re
import tomllib
from pathlib import Path

_PACKAGES_DIRPATH = Path(__file__).resolve().parents[2]
_PLUGIN_AXES = ("oaknut.filesystem", "oaknut.decoder")


def _pyproject(package_dirpath: Path) -> dict:
    with (package_dirpath / "pyproject.toml").open("rb") as pyproject_file:
        return tomllib.load(pyproject_file)


def _distribution_name(requirement: str) -> str:
    return re.match(r"[A-Za-z0-9_.-]+", requirement).group(0).lower()


def _plugin_distributions() -> set[str]:
    names = set()
    for package_dirpath in _PACKAGES_DIRPATH.iterdir():
        if not (package_dirpath / "pyproject.toml").is_file():
            continue
        project = _pyproject(package_dirpath)["project"]
        entry_points = project.get("entry-points", {})
        if any(axis in entry_points for axis in _PLUGIN_AXES):
            names.add(project["name"].lower())
    return names


def test_every_filesystem_and_decoder_is_a_dependency():
    project = _pyproject(_PACKAGES_DIRPATH / "oaknut-disc")["project"]
    dependencies = {_distribution_name(r) for r in project["dependencies"]}
    plugins = _plugin_distributions()
    assert plugins, "found no plug-in packages; the workspace layout has changed"
    assert plugins <= dependencies, f"missing: {sorted(plugins - dependencies)}"
