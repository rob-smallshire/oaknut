"""Empty files and the order of an Acorn DFS catalogue.

Acorn DFS keeps its catalogue in descending order of start sector, and finds
room for a new file by walking it, taking the gap between each file's end and
the start of the entry above. An empty file occupies no sectors, but it still
has a start sector and a place in that walk. Catalogued above a file that
begins where it does, it makes the gap after that file negative, and DFS will
then save over the files above it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from oaknut.dfs import DFS
from oaknut.dfs.formats import ACORN_DFS_80T_SINGLE_SIDED
from oaknut.filesystem import fix_of


def _slots(image_filepath: Path) -> list[tuple[str, int, int]]:
    """``(name, start sector, end sector)`` of each catalogue entry, in slot order."""
    data = image_filepath.read_bytes()
    sector0, sector1 = data[:256], data[256:512]
    slots = []
    for offset in range(8, 8 + (sector1[5] & 0xF8), 8):
        name = sector0[offset : offset + 7].decode("ascii").rstrip()
        length = sector1[offset + 4] | sector1[offset + 5] << 8
        length |= ((sector1[offset + 6] >> 4) & 0x03) << 16
        start = sector1[offset + 7] | (sector1[offset + 6] & 0x03) << 8
        slots.append((name, start, start + (length + 255) // 256))
    return slots


def _walk_is_sound(slots) -> bool:
    """Whether every entry starts at or after the end of the one below it."""
    return all(upper[1] >= lower[2] for upper, lower in zip(slots, slots[1:]))


@pytest.fixture
def image_filepath(tmp_path) -> Path:
    filepath = tmp_path / "disc.ssd"
    with DFS.create_file(filepath, ACORN_DFS_80T_SINGLE_SIDED, title="Empty"):
        pass
    return filepath


def _write(image_filepath: Path, *files: tuple[str, bytes]) -> None:
    with DFS.from_file(image_filepath, ACORN_DFS_80T_SINGLE_SIDED) as dfs:
        for name, data in files:
            (dfs.root / "$" / name).write_bytes(data)


def _delete(image_filepath: Path, name: str) -> None:
    with DFS.from_file(image_filepath, ACORN_DFS_80T_SINGLE_SIDED) as dfs:
        (dfs.root / "$" / name).unlink()


def test_an_empty_file_is_placed_as_acorn_dfs_places_it(image_filepath):
    """``*SAVE EMPTY 3000 +0`` between two saves, as DFS 0.90 and 2.26 do it.

    Measured in the Beebium emulator: the empty file takes the first gap,
    straight after the catalogue, and goes below the file starting there.
    """
    _write(image_filepath, ("A", b"a" * 300), ("EMPTY", b""), ("B", b"b" * 100))
    assert _slots(image_filepath) == [("B", 4, 5), ("A", 2, 4), ("EMPTY", 2, 2)]


def test_an_empty_file_can_be_saved_on_a_full_disc(image_filepath):
    """As on DFS, where only a file with contents needs room."""
    _write(image_filepath, ("FULL", b"f" * 798 * 256))
    _write(image_filepath, ("EMPTY", b""))
    assert _slots(image_filepath) == [("FULL", 2, 800), ("EMPTY", 2, 2)]


def test_the_catalogue_stays_sound_whatever_the_order_of_writing(image_filepath):
    _write(
        image_filepath,
        ("EMPTY1", b""),
        ("A", b"a" * 300),
        ("EMPTY2", b""),
        ("EMPTY3", b""),
        ("B", b"b" * 600),
        ("C", b"c"),
        ("EMPTY4", b""),
    )
    slots = _slots(image_filepath)
    assert _walk_is_sound(slots), slots


def test_a_new_file_never_spans_an_empty_files_start(image_filepath):
    """Else the empty file would be inside it, which no catalogue order can express."""
    _write(image_filepath, ("X", b"x" * 512), ("EMPTY", b""), ("Y", b"y"))
    empty_start = {name: start for name, start, _end in _slots(image_filepath)}["EMPTY"]
    _delete(image_filepath, "X")
    _write(image_filepath, ("Z", b"z" * 768))
    slots = _slots(image_filepath)
    _name, start, end = next(slot for slot in slots if slot[0] == "Z")
    assert not start < empty_start < end, slots
    assert _walk_is_sound(slots), slots


def _misorder(image_filepath: Path) -> None:
    """Swap the first two catalogue entries, as an older oaknut could leave them."""
    data = bytearray(image_filepath.read_bytes())
    for base in (0, 256):
        first, second = slice(base + 8, base + 16), slice(base + 16, base + 24)
        data[first], data[second] = data[second], data[first]
    image_filepath.write_bytes(data)


def test_validate_reports_a_catalogue_dfs_would_misread_and_repair_puts_it_right(
    image_filepath,
):
    _write(image_filepath, ("A", b"a" * 300), ("B", b"b" * 100), ("C", b"c" * 100))
    _misorder(image_filepath)
    assert not _walk_is_sound(_slots(image_filepath))

    with DFS.from_file(image_filepath, ACORN_DFS_80T_SINGLE_SIDED) as dfs:
        findings = dfs.validate()
        assert [str(finding) for finding in findings] == [
            "Catalogue out of order: $.B is listed above $.C, which ends after B "
            "starts, so DFS could save a file over them"
        ]
        fix_of(findings[0]).apply()
        assert dfs.validate() == []
    assert _walk_is_sound(_slots(image_filepath))
    with DFS.from_file(image_filepath, ACORN_DFS_80T_SINGLE_SIDED) as dfs:
        assert [(dfs.root / "$" / n).read_bytes() for n in "ABC"] == [
            b"a" * 300,
            b"b" * 100,
            b"c" * 100,
        ]
