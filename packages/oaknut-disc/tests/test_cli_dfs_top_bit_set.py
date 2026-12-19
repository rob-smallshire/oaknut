"""DFS discs with top-bit-set bytes in the title and in filenames.

The AMX Pagemaker Plus discs put teletext colour codes round the disc
title, and hide some files from ``*CAT`` by setting the top bit of the
first character of their names. See the README beside the images.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.disc.cli import cli

from tests.fixtures import REFERENCE_IMAGES_DIRPATH

_AMX_DIRPATH = REFERENCE_IMAGES_DIRPATH / "amx-pagemaker"
PROGRAM_FILEPATH = _AMX_DIRPATH / "amx-pagemaker-plus.ssd"
FONTS_FILEPATH = _AMX_DIRPATH / "amx-pagemaker-plus-fonts.ssd"

_names_not_matched = pytest.mark.xfail(
    strict=True, reason="oaknut keeps the top bit of a DFS filename character, which DFS ignores"
)


def _run(*args) -> str:
    result = CliRunner().invoke(cli, [str(arg) for arg in args])
    assert result.exit_code == 0, result.output
    return result.output


def _find(image_filepath: Path, pattern: str) -> set[str]:
    return set(_run("find", f"{image_filepath}:{pattern}", "--as", "tsv").splitlines()[1:])


class TestColouredTitle:
    @pytest.mark.parametrize(
        "image_filepath, title, num_files",
        [
            (PROGRAM_FILEPATH, "\x84PAGEMAKER+\x87", 28),
            (FONTS_FILEPATH, "\x81PAGEMAKER+\x87", 21),
        ],
        ids=["program", "fonts"],
    )
    def test_the_disc_is_recognised(self, image_filepath, title, num_files):
        assert "acorn-dfs" in _run("identify", image_filepath, "--as", "tsv").splitlines()[1]
        assert _run("title", image_filepath).rstrip("\n") == title
        files = [path for path in _find(image_filepath, "*") if "." in path]
        assert len(files) == num_files

    def test_the_disc_is_sound(self):
        for image_filepath in (PROGRAM_FILEPATH, FONTS_FILEPATH):
            _run("validate", image_filepath)
            _run("compare", image_filepath, image_filepath)

    def test_an_ordinary_file_is_read(self):
        assert len(_run("cat", f"{PROGRAM_FILEPATH}:$.CONTROL")) > 0


class TestHiddenFilenames:
    @_names_not_matched
    @pytest.mark.parametrize(
        "image_filepath, name",
        [
            (PROGRAM_FILEPATH, "$.!BOOT"),
            (PROGRAM_FILEPATH, "O.MODEC"),
            (FONTS_FILEPATH, "$.DEMPAGE"),
        ],
    )
    def test_a_hidden_file_is_found_by_its_plain_name(self, image_filepath, name):
        assert name in _find(image_filepath, "*")
        _run("stat", f"{image_filepath}:{name}")

    @_names_not_matched
    def test_the_boot_file_is_read(self):
        assert _run("cat", f"{PROGRAM_FILEPATH}:$.!BOOT").replace("\r", "\n") == 'CH."CONTROL"\n'

    @_names_not_matched
    def test_the_whole_disc_is_copied(self, tmp_path):
        copy_filepath = tmp_path / "copy.ssd"
        _run("create", copy_filepath, "--geometry", "40t-ss")
        _run("cp", "-r", f"{PROGRAM_FILEPATH}:", f"{copy_filepath}:")
