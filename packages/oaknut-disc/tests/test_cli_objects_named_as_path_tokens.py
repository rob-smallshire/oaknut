"""Objects whose names are Acorn path tokens: ``$`` (root) and ``^`` (parent).

Nothing should create one, but discs hold them (#105): DFS gives ``^`` no
special meaning, and ``disc mv`` used to name a file ``$``. Such an object is
itself, not the root or its own parent, so a walk of the disc ends.
"""

from __future__ import annotations

import shutil

import pytest
from click.testing import CliRunner
from oaknut.adfs import ADFS, ADFS_E, ADFS_L
from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS
from oaknut.disc.cli import cli

from tests.fixtures import REFERENCE_IMAGES_DIRPATH

_L3FS_FILEPATH = REFERENCE_IMAGES_DIRPATH / "l3fs" / "l3fs-wfsinit.dat"
_PLACEHOLDER = "Qz"


def _run(*args, exit_code=0):
    result = CliRunner().invoke(cli, [str(a) for a in args])
    unexpected = result.exception
    assert unexpected is None or isinstance(unexpected, SystemExit), unexpected
    assert result.exit_code == exit_code, result.output
    return result.output


def _patch_name(filepath, name, padding):
    """Rename the placeholder to *name* in the directory's bytes."""
    data = bytearray(filepath.read_bytes())
    old, new = _PLACEHOLDER.encode(), name.encode().ljust(2, padding)
    found = [
        i for i in range(len(data) - 1) if (data[i] & 0x7F, data[i + 1] & 0x7F) == (old[0], old[1])
    ]
    assert len(found) == 1, found
    for offset, byte in enumerate(new):
        data[found[0] + offset] = (data[found[0] + offset] & 0x80) | byte
    filepath.write_bytes(data)


def _adfs(tmp_path, name, adfs_format):
    filepath = tmp_path / "disc.adf"
    with ADFS.create_file(str(filepath), adfs_format, title="DISC") as adfs:
        (adfs.root / "Dir").mkdir()
        (adfs.root / "Dir" / _PLACEHOLDER).write_bytes(b"odd")
        (adfs.root / "Keep").write_bytes(b"keep")
    _patch_name(filepath, name, b"\r")
    return filepath, "$.Dir"


def _dfs(tmp_path, name):
    filepath = tmp_path / "disc.ssd"
    with DFS.create_file(filepath, ACORN_DFS_80T_SINGLE_SIDED, title="DISC") as dfs:
        (dfs.root / f"$.{_PLACEHOLDER}").write_bytes(b"odd")
        (dfs.root / "$.Keep").write_bytes(b"keep")
    _patch_name(filepath, name, b" ")
    return filepath, "$"


_DISCS = {
    "adfs-L-dollar": lambda tmp_path: _adfs(tmp_path, "$", ADFS_L),
    "adfs-L-caret": lambda tmp_path: _adfs(tmp_path, "^", ADFS_L),
    "adfs-L-carets": lambda tmp_path: _adfs(tmp_path, "^^", ADFS_L),
    "dfs-caret": lambda tmp_path: _dfs(tmp_path, "^"),
    "dfs-dollar": lambda tmp_path: _dfs(tmp_path, "$"),
}


@pytest.fixture(params=_DISCS)
def disc(request, tmp_path):
    """``(image, directory, name)`` of a disc holding the odd file."""
    filepath, directory = _DISCS[request.param](tmp_path)
    name = {"dollar": "$", "caret": "^", "carets": "^^"}[request.param.rsplit("-", 1)[1]]
    return filepath, directory, name


def test_it_is_listed_and_read_as_a_file(disc):
    filepath, directory, name = disc
    rows = _run("ls", "--as", "tsv", f"{filepath}:{directory}").splitlines()
    assert any(row.split("\t")[:3] == [name, "file", "3"] for row in rows), rows
    assert "odd" in _run("cat", f"{filepath}:{directory}.{name}")


def test_the_whole_disc_can_be_walked(disc, tmp_path):
    filepath, directory, name = disc
    assert "Keep" in _run("tree", filepath)
    assert f"{directory}.{name}" in _run("find", f"{filepath}:{directory}.*")
    _run("export", filepath, tmp_path / "out")
    exported = tmp_path.joinpath("out", *directory.split(".")[-1:], name)
    assert exported.read_bytes() == b"odd"


def test_it_can_be_renamed(disc):
    filepath, directory, name = disc
    _run("mv", f"{filepath}:{directory}.{name}", f"{directory}.Found")
    assert "odd" in _run("cat", f"{filepath}:{directory}.Found")
    assert _run("validate", filepath).strip() == ""


def test_it_can_be_removed_and_nothing_else_is(disc):
    filepath, directory, name = disc
    _run("rm", "-r", "-f", f"{filepath}:{directory}.{name}")
    assert f"\n{name}\t" not in _run("ls", "--as", "tsv", f"{filepath}:{directory}")
    assert "Keep" in _run("tree", filepath)


@pytest.mark.parametrize("name", ["$", "^"])
def test_validate_reports_it_on_adfs(tmp_path, name):
    filepath, _ = _adfs(tmp_path, name, ADFS_L)
    result = CliRunner().invoke(cli, ["validate", str(filepath)])
    assert result.exit_code != 0
    assert f"$.Dir.{name}" in result.output


@pytest.mark.parametrize("name", ["$", "^"])
def test_a_walk_ends_at_a_directory_so_named(tmp_path, name):
    filepath = tmp_path / "disc.adf"
    with ADFS.create_file(str(filepath), ADFS_E, title="DISC") as adfs:
        (adfs.root / "Dir").mkdir()
        (adfs.root / "Dir" / "Inner").write_bytes(b"inner")
    # A New directory's checksum would need fixing up, so use its own writer.
    with ADFS.from_file(filepath) as adfs:
        adfs._rename(["$", "Dir"], ["$", name])
    assert "Inner" in _run("tree", filepath)
    assert "inner" in _run("cat", f"{filepath}:$.{name}.Inner")


# -- Nothing creates one --


@pytest.mark.parametrize("name", ["$", "^", "^^"])
def test_mv_refuses_the_name_on_adfs(tmp_path, name):
    filepath, _ = _adfs(tmp_path, "OK", ADFS_L)
    _run("mv", f"{filepath}:$.Keep", f"$.{name}", exit_code=64)
    assert "keep" in _run("cat", f"{filepath}:$.Keep")


def test_mv_refuses_a_caret_on_dfs(tmp_path):
    filepath, _ = _dfs(tmp_path, "OK")
    _run("mv", f"{filepath}:$.Keep", "$.^", exit_code=64)
    assert "keep" in _run("cat", f"{filepath}:$.Keep")


def test_mv_refuses_a_caret_on_afs(tmp_path):
    filepath = tmp_path / "l3fs.dat"
    shutil.copy(_L3FS_FILEPATH, filepath)
    _run("mv", f"{filepath}:afs:$.Passwords", "afs:$.^", exit_code=64)
    assert "Passwords" in _run("ls", f"{filepath}:afs:$")


def test_cp_does_not_replace_the_parent(tmp_path):
    """A copy to a name meaning "parent" is refused, even when forced."""
    source_filepath, _ = _dfs(tmp_path, "^")
    target_filepath = tmp_path / "target.adf"
    with ADFS.create_file(str(target_filepath), ADFS_L, title="DISC") as adfs:
        (adfs.root / "Keep").write_bytes(b"keep")
    before = target_filepath.read_bytes()
    for options in ([], ["-f"], ["-r", "-f"]):
        result = CliRunner().invoke(
            cli, ["cp", *options, f"{source_filepath}:$.^", f"{target_filepath}:$"]
        )
        assert isinstance(result.exception, SystemExit), result.exception
        assert result.exit_code != 0
    assert target_filepath.read_bytes() == before


def test_a_caret_still_means_the_parent_where_there_is_no_such_object(tmp_path):
    filepath, _ = _adfs(tmp_path, "OK", ADFS_L)
    assert "keep" in _run("cat", f"{filepath}:$.Dir.^.Keep")
