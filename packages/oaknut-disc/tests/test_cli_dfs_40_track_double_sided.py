"""40-track double-sided DFS images (#109).

A full one is as long as an 80-track single-sided image, and was taken for
it. The tracks of a ``.dsd`` alternate between the sides, so side 0's files
were read from the wrong sectors, and written over side 2.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.dfs import DFS
from oaknut.dfs.formats import (
    ACORN_DFS_40T_DOUBLE_SIDED_INTERLEAVED,
    ACORN_DFS_40T_SINGLE_SIDED,
    ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED,
    ACORN_DFS_80T_SINGLE_SIDED,
)
from oaknut.disc.cli import cli

#: Long enough to run over several tracks, and different in every sector.
FRONT = b"".join(b"FRONT%05d\n" % i for i in range(1500))
BACK = b"".join(b"BACK.%05d\n" % i for i in range(1500))

_TRACK_BYTES = 10 * 256


def _invoke(*args, input=None):
    return CliRunner().invoke(cli, [str(arg) for arg in args], input=input)


def _run(*args, input=None):
    result = _invoke(*args, input=input)
    assert result.exit_code == 0, result.output
    return result


def _cat(path) -> bytes:
    return _run("cat", path).stdout_bytes


def _rows(*args) -> set[str]:
    output = _run(*args, "--as", "tsv").output
    return {line.split("\t")[0] for line in output.splitlines() if not line.startswith("#")}


def _make(filepath: Path, disc_format, files) -> Path:
    """An image with each ``(side, name, data)`` written by the DFS library."""
    with DFS.create_file(filepath, disc_format, title="Test"):
        pass
    for side, name, data in files:
        with DFS.from_file(filepath, disc_format, side=side) as dfs:
            (dfs.root / "$" / name).write_bytes(data)
    return filepath


def _trim(filepath: Path) -> Path:
    """Cut the unused end off an image, as many tools do."""
    filepath.write_bytes(filepath.read_bytes().rstrip(b"\x00"))
    return filepath


@pytest.fixture(params=[False, True], ids=["full", "trimmed"])
def both_sides(request, tmp_path) -> Path:
    image_filepath = _make(
        tmp_path / "both.dsd",
        ACORN_DFS_40T_DOUBLE_SIDED_INTERLEAVED,
        [(0, "FRONT", FRONT), (1, "BACK", BACK)],
    )
    return _trim(image_filepath) if request.param else image_filepath


class TestBothSidesFormatted:
    def test_each_side_is_read(self, both_sides):
        assert _cat(f"{both_sides}::0.$.FRONT") == FRONT
        assert _cat(f"{both_sides}::2.$.BACK") == BACK

    def test_commands_cover_both_sides(self, both_sides):
        assert {":0.$.FRONT", ":2.$.BACK"} <= _rows("find", f"{both_sides}:*")

    def test_a_path_must_name_its_side(self, both_sides):
        result = _invoke("cat", f"{both_sides}:$.FRONT")
        assert result.exit_code != 0
        assert "::2" in result.output

    def test_stat_sizes_each_side_without_a_warning(self, both_sides):
        output = _run("stat", both_sides, "--as", "tsv").output
        assert output.count("102400") == 2
        assert "declares" not in output or both_sides.stat().st_size < 204800

    def test_compare_notices_the_second_side(self, both_sides, tmp_path):
        other = tmp_path / "other.dsd"
        other.write_bytes(both_sides.read_bytes())
        assert _invoke("compare", both_sides, other).exit_code == 0
        _run("rm", f"{other}::2.$.BACK")
        result = _invoke("compare", both_sides, other)
        assert result.exit_code == 1
        assert ":2.$.BACK" in result.output


def test_writing_to_one_side_leaves_the_other_alone(tmp_path):
    image_filepath = tmp_path / "new.dsd"
    _run("create", image_filepath, "--geometry", "40t-ds")
    _run("put", f"{image_filepath}::0.$.FRONT", "-", input=FRONT)
    _run("put", f"{image_filepath}::2.$.BACK", "-", input=BACK)
    assert _cat(f"{image_filepath}::0.$.FRONT") == FRONT
    assert _cat(f"{image_filepath}::2.$.BACK") == BACK
    with DFS.from_file(image_filepath, ACORN_DFS_40T_DOUBLE_SIDED_INTERLEAVED, side=0) as dfs:
        assert (dfs.root / "$" / "FRONT").read_bytes() == FRONT


def test_an_80_track_double_sided_image_trimmed_short(tmp_path):
    """Its length alone looks like a single-sided disc's."""
    image_filepath = _trim(
        _make(
            tmp_path / "short.dsd",
            ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED,
            [(0, "FRONT", FRONT), (1, "BACK", BACK)],
        )
    )
    assert image_filepath.stat().st_size < 102400
    assert _cat(f"{image_filepath}::0.$.FRONT") == FRONT
    assert _cat(f"{image_filepath}::2.$.BACK") == BACK


@pytest.mark.parametrize("filler", [0x00, 0xE5], ids=["zeros", "formatted"])
def test_a_blank_second_side_is_left_out(tmp_path, filler):
    image_filepath = _make(
        tmp_path / "front.dsd", ACORN_DFS_40T_DOUBLE_SIDED_INTERLEAVED, [(0, "FRONT", FRONT)]
    )
    data = bytearray(image_filepath.read_bytes())
    for track in range(40):
        start = (2 * track + 1) * _TRACK_BYTES
        data[start : start + _TRACK_BYTES] = bytes([filler]) * _TRACK_BYTES
    image_filepath.write_bytes(data)
    assert _cat(f"{image_filepath}:$.FRONT") == FRONT
    assert "$.FRONT" in _rows("find", f"{image_filepath}:*")


class TestSingleSidedImagesStaySo:
    def test_an_ordinary_80_track_disc(self, tmp_path):
        image_filepath = _make(
            tmp_path / "one.ssd", ACORN_DFS_80T_SINGLE_SIDED, [(0, "FRONT", FRONT)]
        )
        assert _cat(f"{image_filepath}:$.FRONT") == FRONT

    def test_a_40_track_disc_padded_to_80_track_length(self, tmp_path):
        image_filepath = _make(
            tmp_path / "padded.ssd", ACORN_DFS_40T_SINGLE_SIDED, [(0, "FRONT", FRONT)]
        )
        image_filepath.write_bytes(image_filepath.read_bytes().ljust(204800, b"\x00"))
        assert _cat(f"{image_filepath}:$.FRONT") == FRONT

    def test_a_disc_image_stored_as_a_file_where_side_2_would_begin(self, tmp_path):
        """Its catalogue is the file's, not a second side's."""
        inner = _make(tmp_path / "inner.ssd", ACORN_DFS_40T_SINGLE_SIDED, [(0, "X", b"x")])
        image_filepath = _make(
            tmp_path / "outer.ssd",
            ACORN_DFS_80T_SINGLE_SIDED,
            [(0, "FIRST", b"1" * 8 * 256), (0, "INNER", inner.read_bytes())],
        )
        assert image_filepath.read_bytes()[_TRACK_BYTES:][:1024] == inner.read_bytes()[:1024]
        assert _cat(f"{image_filepath}:$.INNER") == inner.read_bytes()
