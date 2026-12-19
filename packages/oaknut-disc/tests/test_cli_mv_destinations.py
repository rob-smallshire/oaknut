"""Where ``mv`` puts a file: the default directory, and sides (#104)."""

from __future__ import annotations

import pytest
from click.testing import CliRunner
from oaknut.adfs import ADFS, ADFS_S
from oaknut.dfs import ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED, DFS
from oaknut.disc.cli import cli


@pytest.fixture
def dsd_filepath(tmp_path):
    """A disc whose sides both hold A.OLD, and neither any file in $."""
    filepath = tmp_path / "sides.dsd"
    with DFS.create_file(filepath, ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED, title="ZERO") as dfs:
        (dfs.root / "A.OLD").write_bytes(b"zero")
    with DFS.from_file(filepath, ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED, side=1) as dfs:
        (dfs.root / "A.OLD").write_bytes(b"two")
    return filepath


def _sides(filepath):
    found = []
    for side in (0, 1):
        with DFS.from_file(filepath, ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED, side=side) as dfs:
            found.append({f.path for f in dfs.files})
    return found


def _mv(runner: CliRunner, *args):
    return runner.invoke(cli, ["mv", *map(str, args)])


@pytest.mark.parametrize("destination", ["$", "{image}::0.$", ":0.$", "{image}::0", ":0"])
def test_to_the_default_directory_keeps_the_name(runner, dsd_filepath, destination):
    result = _mv(runner, f"{dsd_filepath}::0.A.OLD", destination.format(image=dsd_filepath))
    assert result.exit_code == 0, result.output
    assert _sides(dsd_filepath) == [{"$.OLD"}, {"A.OLD"}]


@pytest.mark.parametrize("destination", ["{image}::2.A.NEW", ":2.A.NEW", "A.NEW"])
def test_to_the_sources_own_side(runner, dsd_filepath, destination):
    result = _mv(runner, f"{dsd_filepath}::2.A.OLD", destination.format(image=dsd_filepath))
    assert result.exit_code == 0, result.output
    assert _sides(dsd_filepath) == [{"A.OLD"}, {"A.NEW"}]


@pytest.mark.parametrize("source, destination", [(":0", ":2"), (":2", ":0")])
def test_to_the_other_side_is_refused(runner, dsd_filepath, source, destination):
    result = _mv(runner, f"{dsd_filepath}:{source}.A.OLD", f"{destination}.A.NEW")
    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit), result.exception
    assert f"must be on the same side: the source is on {source}" in result.output
    assert _sides(dsd_filepath) == [{"A.OLD"}, {"A.OLD"}]


def test_force_replaces_the_file_of_that_name_in_the_default_directory(runner, dsd_filepath):
    with DFS.from_file(dsd_filepath, ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED) as dfs:
        (dfs.root / "$.OLD").write_bytes(b"replace me")
    assert _mv(runner, f"{dsd_filepath}::0.A.OLD", "$").exit_code != 0
    result = _mv(runner, "-f", f"{dsd_filepath}::0.A.OLD", "$")
    assert result.exit_code == 0, result.output
    with DFS.from_file(dsd_filepath, ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED) as dfs:
        assert (dfs.root / "$.OLD").read_bytes() == b"zero"


def test_adfs_to_the_root_keeps_the_name(runner, tmp_path):
    filepath = tmp_path / "disc.ads"
    with ADFS.create_file(str(filepath), ADFS_S, title="DISC") as adfs:
        (adfs.root / "Dir").mkdir()
        (adfs.root / "Dir" / "File").write_bytes(b"x")
    result = _mv(runner, f"{filepath}:$.Dir.File", "$")
    assert result.exit_code == 0, result.output
    with ADFS.from_file(filepath) as adfs:
        assert (adfs.root / "File").read_bytes() == b"x"
        assert not (adfs.root / "Dir" / "File").exists()
