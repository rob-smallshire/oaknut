#!/usr/bin/env python3
"""Check that every package requires its oaknut siblings at its own version.

The packages are tested and released together under one version number, so
that is the only combination known to work. A looser requirement lets an
installer keep an old sibling beside a new package, which then fails at run
time (#103). ``bump-my-version`` rewrites the requirements along with the
version; this catches a requirement or a package it does not know about.

Uses only the standard library, so CI can run it before installing anything.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

_WORKSPACE_DIRPATH = Path(__file__).parent.parent
_REQUIREMENT_RE = re.compile(r"^(oaknut(?:-[a-z]+)*)(\[[^\]]*\])?\s*(.*)$")
_VERSION_RE = re.compile(r'^__version__ = "([^"]+)"', re.MULTILINE)


def _problems(workspace_dirpath: Path) -> list[str]:
    root = tomllib.loads((workspace_dirpath / "pyproject.toml").read_text(encoding="utf-8"))
    version = root["project"]["version"]
    problems = []
    for project_filepath in sorted(workspace_dirpath.glob("packages/oaknut-*/pyproject.toml")):
        project = tomllib.loads(project_filepath.read_text(encoding="utf-8"))["project"]
        name = project["name"]

        module_dirpath = Path(project_filepath.parent, "src", *name.split("-"))
        found = _VERSION_RE.search((module_dirpath / "__init__.py").read_text(encoding="utf-8"))
        if found is None or found.group(1) != version:
            actual = found.group(1) if found else "missing"
            problems.append(f"{name}: __version__ is {actual}, not {version}")

        requirements = list(project.get("dependencies", []))
        for extra in project.get("optional-dependencies", {}).values():
            requirements.extend(extra)
        for requirement in requirements:
            match = _REQUIREMENT_RE.match(requirement)
            if match and match.group(3) != f"=={version}":
                problems.append(f"{name}: requires {requirement!r}, not '=={version}'")
    return problems


def main() -> int:
    problems = _problems(_WORKSPACE_DIRPATH)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
