"""Recursive attribute commands started at a root directory (#106).

A root has no directory entry, so it can hold neither a datestamp nor
access. ``-r`` sets everything below it; naming the root alone is an error.
"""

from __future__ import annotations

import shutil

import pytest
from click.testing import CliRunner
from oaknut.adfs import ADFS, ADFS_E, ADFS_L
from oaknut.disc.cli import cli
from oaknut.disc.mount import resolve_mount
from oaknut.file import Access

from tests.fixtures import REFERENCE_IMAGES_DIRPATH

_L3FS_FILEPATH = REFERENCE_IMAGES_DIRPATH / "l3fs" / "l3fs-wfsinit.dat"


def _run(*args, exit_code=0):
    result = CliRunner().invoke(cli, [str(a) for a in args])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == exit_code, result.output
    return result.output


def _adfs(tmp_path, adfs_format):
    filepath = tmp_path / "disc.adf"
    with ADFS.create_file(str(filepath), adfs_format, title="DISC") as adfs:
        (adfs.root / "Dir").mkdir()
        (adfs.root / "Dir" / "Inner").write_bytes(b"inner")
        (adfs.root / "Top").write_bytes(b"top")
    return f"{filepath}:$", ["Dir", "Dir.Inner", "Top"]


def _afs(tmp_path):
    filepath = tmp_path / "l3fs.dat"
    shutil.copy(_L3FS_FILEPATH, filepath)
    return f"{filepath}:afs:$", ["HOLMES", "Passwords"]


_DISCS = {
    "adfs-L": lambda tmp_path: _adfs(tmp_path, ADFS_L),
    "adfs-E": lambda tmp_path: _adfs(tmp_path, ADFS_E),
    "afs": _afs,
}


@pytest.fixture(params=_DISCS)
def disc(request, tmp_path):
    """``(compound path of the root, paths of objects below it)``."""
    return _DISCS[request.param](tmp_path)


def test_set_datestamp_dates_everything_below_the_root(disc):
    root, names = disc
    _run("set-datestamp", root, "1987-01-02", "-r")
    for name in names:
        assert "1987-01-02" in _run("get-datestamp", f"{root}.{name}")


def test_chmod_sets_everything_below_the_root(disc):
    root, names = disc
    _run("chmod", root, "LR/R", "-r")
    for name in names:
        # disc stat does not show a directory's access, so ask the mount.
        with resolve_mount(f"{root}.{name}") as resolved:
            access = Access(resolved.mount.acorn_meta(resolved.path).access)
        assert Access.L in access, name
        assert Access.W not in access, name


@pytest.mark.parametrize("command", [("set-datestamp", "1987-01-02"), ("chmod", "LR/R")])
def test_a_dry_run_does_not_claim_the_root(disc, command):
    root, names = disc
    name, value = command
    lines = _run(name, root, value, "-r", "--dry-run").splitlines()
    assert len(lines) >= len(names)
    assert not any("$" in line.replace("$.", "").split() for line in lines), lines


@pytest.mark.parametrize("command", [("set-datestamp", "1987-01-02"), ("chmod", "LR/R")])
def test_the_root_alone_is_refused_and_named(disc, command):
    root, _ = disc
    name, value = command
    output = _run(name, root, value, exit_code=72)
    assert "root directory" in output
    assert "not found" not in output
