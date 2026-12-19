"""A ``.dsc`` or ``.cfg`` describes a hard disc, not whatever shares its name.

Writing first grows a trimmed image to its full size, and an image that does
not give its own geometry takes it from such a sidecar. An archive beside a
hard disc's sidecar was grown to the size of the disc, and so ruined.
"""

from __future__ import annotations

import zipfile

import pytest
from click.testing import CliRunner
from oaknut.disc.cli import cli


def _run(*args):
    result = CliRunner().invoke(cli, [str(a) for a in args])
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture(params=["dsc", "cfg"])
def stem(request, tmp_path):
    """``things``, with a hard disc and its sidecar already called that."""
    _run(
        "create", tmp_path / "things.dat", "--geometry", "capacity=10MB", "--sidecar", request.param
    )
    assert (tmp_path / f"things.{request.param}").is_file()
    return tmp_path / "things"


def test_writing_to_a_zip_does_not_grow_it(stem, tmp_path):
    zip_filepath = stem.with_suffix(".zip")
    with zipfile.ZipFile(zip_filepath, "w") as archive:
        archive.writestr("Old", b"old")
    source_filepath = tmp_path / "source"
    source_filepath.write_bytes(b"new")
    _run("put", f"{zip_filepath}:New", source_filepath)
    assert zip_filepath.stat().st_size < 10_000
    with zipfile.ZipFile(zip_filepath) as archive:
        assert archive.read("Old") == b"old"
        assert archive.read("New") == b"new"


def test_a_failed_write_leaves_a_zip_alone(stem):
    zip_filepath = stem.with_suffix(".zip")
    with zipfile.ZipFile(zip_filepath, "w") as archive:
        archive.writestr("Old", b"old")
    before = zip_filepath.read_bytes()
    CliRunner().invoke(cli, ["rm", f"{zip_filepath}:Missing"])
    assert zip_filepath.read_bytes() == before


def test_writing_to_a_rom_image_does_not_grow_it(stem, tmp_path):
    rom_filepath = stem.with_suffix(".rom")
    _run("create", rom_filepath, "--filesystem", "acorn-romfs")
    size = rom_filepath.stat().st_size
    source_filepath = tmp_path / "source"
    source_filepath.write_bytes(b"new")
    _run("put", f"{rom_filepath}:New", source_filepath)
    assert rom_filepath.stat().st_size == size


def test_a_trimmed_hard_disc_is_still_grown_to_the_sidecar_geometry(stem, tmp_path):
    disc_filepath = stem.with_suffix(".dat")
    full_size = disc_filepath.stat().st_size
    with open(disc_filepath, "r+b") as disc_file:
        disc_file.truncate(0x1000)
    source_filepath = tmp_path / "source"
    source_filepath.write_bytes(b"new")
    _run("put", f"{disc_filepath}:$.New", source_filepath)
    assert disc_filepath.stat().st_size == full_size
