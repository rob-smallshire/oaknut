"""Writing to a DFS directory that holds no files yet.

A DFS directory is a prefix on the files that carry it, not an object on the
disc, so an unused one does not exist. ``$`` alone can still only mean the
default directory, so as a destination it works whether or not it is in use.
Any other unused character alone is a filename, in ``$`` like any bare name.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner
from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS
from oaknut.disc.cli import cli


@pytest.fixture
def source_filepath(tmp_path):
    filepath = tmp_path / "source.ssd"
    with DFS.create_file(filepath, ACORN_DFS_80T_SINGLE_SIDED, title="SRC") as dfs:
        for name in ("D.ONE", "D.TWO"):
            (dfs.root / name).write_bytes(name.encode(), load_address=0x1900)
    return filepath


@pytest.fixture
def blank_filepath(tmp_path):
    filepath = tmp_path / "blank.ssd"
    with DFS.create_file(filepath, ACORN_DFS_80T_SINGLE_SIDED, title="DST"):
        pass
    return filepath


@pytest.fixture
def host_filepath(tmp_path):
    filepath = tmp_path / "HELLO"
    filepath.write_bytes(b"hello")
    return filepath


def _paths(image_filepath) -> set[str]:
    with DFS.from_file(image_filepath) as dfs:
        return {f.path for f in dfs.files}


def _run(runner: CliRunner, *args, exit_code=0):
    result = runner.invoke(cli, [str(a) for a in args])
    assert result.exit_code == exit_code, result.output
    return result


def test_cp_of_a_file_to_dollar(runner, source_filepath, blank_filepath):
    _run(runner, "cp", f"{source_filepath}:D.ONE", f"{blank_filepath}:$")
    assert _paths(blank_filepath) == {"$.ONE"}


def test_cp_of_a_wildcard_to_dollar(runner, source_filepath, blank_filepath):
    _run(runner, "cp", f"{source_filepath}:D.*", f"{blank_filepath}:$")
    assert _paths(blank_filepath) == {"$.ONE", "$.TWO"}


def test_cp_of_a_directory_to_dollar_is_the_same_whether_or_not_it_is_in_use(
    runner, source_filepath, blank_filepath, host_filepath
):
    _run(runner, "cp", "-r", f"{source_filepath}:D", f"{blank_filepath}:$")
    when_empty = _paths(blank_filepath)
    _run(runner, "put", f"{blank_filepath}:$.HELLO", host_filepath)
    _run(runner, "cp", "-r", "-f", f"{source_filepath}:D", f"{blank_filepath}:$")
    assert _paths(blank_filepath) == when_empty | {"$.HELLO"}
    assert when_empty == {"D.ONE", "D.TWO"}


def test_put_to_dollar(runner, blank_filepath, host_filepath):
    _run(runner, "put", f"{blank_filepath}:$", host_filepath)
    assert _paths(blank_filepath) == {"$.HELLO"}


def test_put_to_an_unused_letter_names_a_file(runner, blank_filepath, host_filepath):
    _run(runner, "put", f"{blank_filepath}:Z", host_filepath, "--load", "0x1900")
    assert _paths(blank_filepath) == {"$.Z"}
    with DFS.from_file(blank_filepath) as dfs:
        path = dfs.root / "$.Z"
        assert path.read_bytes() == b"hello"
        assert path.stat().load_address == 0x1900


def test_cp_to_an_unused_letter_names_a_file(runner, source_filepath, blank_filepath):
    _run(runner, "cp", f"{source_filepath}:D.ONE", f"{blank_filepath}:Z")
    assert _paths(blank_filepath) == {"$.Z"}


def test_put_to_a_letter_in_use_goes_into_it(runner, source_filepath, host_filepath):
    _run(runner, "put", f"{source_filepath}:D", host_filepath)
    assert _paths(source_filepath) == {"D.ONE", "D.TWO", "D.HELLO"}


def test_put_over_a_locked_single_letter_file_needs_force(runner, blank_filepath, host_filepath):
    with DFS.from_file(blank_filepath) as dfs:
        (dfs.root / "$.Z").write_bytes(b"old", access=True)
    result = _run(runner, "put", f"{blank_filepath}:Z", host_filepath, exit_code=77)
    assert "locked" in result.output
    _run(runner, "put", "-f", f"{blank_filepath}:Z", host_filepath)
    with DFS.from_file(blank_filepath) as dfs:
        assert (dfs.root / "$.Z").read_bytes() == b"hello"


def test_an_unused_dollar_still_does_not_exist(runner, blank_filepath):
    result = runner.invoke(cli, ["ls", f"{blank_filepath}:$"])
    assert result.exit_code != 0
    assert "path not found: $" in result.output
