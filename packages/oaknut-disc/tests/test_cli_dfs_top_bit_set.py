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

    def test_the_boot_file_is_read(self):
        assert _run("cat", f"{PROGRAM_FILEPATH}:$.!BOOT").replace("\r", "\n") == 'CH."CONTROL"\n'

    def test_the_whole_disc_is_copied(self, tmp_path):
        copy_filepath = tmp_path / "copy.ssd"
        _run("create", copy_filepath, "--geometry", "40t-ss")
        _run("cp", "-r", f"{PROGRAM_FILEPATH}:", f"{copy_filepath}:")
        hidden_paths = {"$.!BOOT", "O.MODEC"}
        assert hidden_paths <= _find(copy_filepath, "*")


def _name_bytes(image_filepath: Path) -> dict[str, int]:
    """The first stored byte of each file's name, by its plain path."""
    data = image_filepath.read_bytes()
    fields = [data[offset : offset + 8] for offset in range(8, 8 + data[0x105], 8)]
    return {
        f"{chr(field[7] & 0x7F)}.{bytes(b & 0x7F for b in field[:7]).decode().rstrip()}": field[0]
        for field in fields
    }


class TestHiddenMarksAreKept:
    """What DFS 0.90 and 2.26 do, as seen on both running in an emulator."""

    @pytest.fixture
    def image_filepath(self, tmp_path) -> Path:
        image_filepath = tmp_path / "disc.ssd"
        image_filepath.write_bytes(PROGRAM_FILEPATH.read_bytes())
        return image_filepath

    def test_deleting_another_file_only_closes_up_the_catalogue(self, image_filepath):
        before = image_filepath.read_bytes()
        _run("rm", f"{image_filepath}:D.STARS")
        after = image_filepath.read_bytes()

        offset = before.index(b"STARS  D")
        end = 8 + before[0x105]  # the slots beyond the last entry hold old bytes
        names = before[:offset] + before[offset + 8 : end]
        assert after[: len(names)] == names
        details = before[0x108 : 0x100 + offset] + before[0x108 + offset : 0x100 + end]
        assert after[0x108 : 0x108 + len(details)] == details
        assert after[0x100:0x104] == before[0x100:0x104]  # the title's last colour code

    @pytest.mark.parametrize(
        "command",
        [
            ("rm", "{}:D.STARS"),
            ("compact", "{}"),
            ("chmod", "{}:$.!BOOT", "L"),
            ("set-load", "{}:$.!BOOT", "0x1900"),
            ("mv", "{}:$.MENU", "$.OTHER"),
        ],
        ids=lambda command: command[0],
    )
    def test_a_rewritten_catalogue_keeps_them(self, image_filepath, command):
        _run("rm", f"{image_filepath}:$.4080")  # so that compact has a gap to close
        _run(*(word.format(image_filepath) for word in command))
        names = _name_bytes(image_filepath)
        assert names["$.!BOOT"] == 0xA1
        assert names["O.MODEC"] == 0xCD

    def test_renaming_the_file_clears_its_mark(self, image_filepath):
        _run("mv", f"{image_filepath}:$.!BOOT", "$.BOOTX")
        _run("mv", f"{image_filepath}:$.BOOTX", "$.!BOOT")
        names = _name_bytes(image_filepath)
        assert names["$.!BOOT"] == ord("!")
        assert names["O.MODEC"] == 0xCD
