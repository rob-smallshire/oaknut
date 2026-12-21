"""Tests for advanced DFS operations (free space, validation, compaction)."""

import pytest
from oaknut.dfs.dfs import DFS
from oaknut.dfs.formats import (
    ACORN_DFS_40T_SINGLE_SIDED,
)
from oaknut.file import Access


class TestFreeSpace:
    """Tests for free_sectors, get_free_map(), and info property."""

    def test_free_sectors_empty_disk(self):
        """Test free_sectors on empty disk."""
        buffer = bytearray(102400)

        # Empty catalog
        buffer[0:8] = b"EMPTY   "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        # 400 total sectors - 2 catalog sectors = 398 free
        assert dfs.free_sectors == 398

    def test_free_sectors_with_files(self):
        """Test free_sectors with files taking up space."""
        buffer = bytearray(102400)

        # Empty catalog
        buffer[0:8] = b"DISK    "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        # Add a 100-byte file (takes 1 sector)
        (dfs.root / "$" / "FILE1").write_bytes(b"X" * 100)
        assert dfs.free_sectors == 397  # 398 - 1

        # Add a 300-byte file (takes 2 sectors)
        (dfs.root / "$" / "FILE2").write_bytes(b"Y" * 300)
        assert dfs.free_sectors == 395  # 397 - 2

    def test_get_free_map_empty_disk(self):
        """Test get_free_map on empty disk."""
        buffer = bytearray(102400)

        buffer[0:8] = b"EMPTY   "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        free_map = dfs._catalogued_surface.get_free_map()

        # Should be one contiguous region from sector 2 to end
        assert len(free_map) == 1
        assert free_map[0] == (2, 398)  # Start at sector 2, length 398

    def test_get_free_map_with_gaps(self):
        """Test get_free_map with fragmented free space."""
        buffer = bytearray(102400)

        buffer[0:8] = b"DISK    "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        # Add files to create gaps
        (dfs.root / "$" / "FILE1").write_bytes(b"X" * 256)  # 1 sector at sector 2
        (dfs.root / "$" / "FILE2").write_bytes(b"Y" * 256)  # 1 sector at sector 3

        # Delete first file to create gap
        (dfs.root / "$" / "FILE1").unlink()

        free_map = dfs._catalogued_surface.get_free_map()

        # Should have a gap at sector 2, then free space from sector 4 onward
        assert len(free_map) == 2
        assert free_map[0] == (2, 1)  # Gap at sector 2
        assert free_map[1][0] == 4  # Free space starts at sector 4

    def test_info_property(self):
        """Test info property returns complete disk information."""
        buffer = bytearray(102400)

        buffer[0:8] = b"TESTINFO"
        buffer[256:260] = b"    "
        buffer[260] = 5  # Cycle number
        buffer[261] = 0
        buffer[262] = 0x21  # Boot option 2; 400 sectors
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        info = dfs.info

        assert info["title"] == "TESTINFO"
        assert info["num_files"] == 0
        assert info["total_sectors"] == 400
        assert info["free_sectors"] == 398  # 400 - 2 catalog
        assert info["boot_option"] == 2


class TestFileInfo:
    """Tests for get_file_info()."""

    def test_get_file_info(self):
        """Test getting detailed file information."""
        buffer = bytearray(102400)

        buffer[0:8] = b"DISK    "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        # Save a file
        (dfs.root / "$" / "HELLO").write_bytes(
            b"Test content", load_address=0x1900, exec_address=0x8023
        )

        # Get file info
        st = (dfs.root / "$" / "HELLO").stat()

        assert not st.locked
        assert st.load_address == 0x1900
        assert st.exec_address == 0x8023
        assert st.length == 12
        assert st.start_sector == 2

    def test_get_file_info_not_found(self):
        """Test get_file_info for nonexistent file."""
        buffer = bytearray(102400)

        buffer[0:8] = b"DISK    "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        with pytest.raises(FileNotFoundError):
            (dfs.root / "$" / "NOSUCHFILE").stat()


class TestValidation:
    """Tests for validate()."""

    def test_validate_clean_disk(self):
        """Test validate on clean disk returns no errors."""
        buffer = bytearray(102400)

        buffer[0:8] = b"CLEAN   "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        # Add some files
        (dfs.root / "$" / "FILE1").write_bytes(b"data1")
        (dfs.root / "$" / "FILE2").write_bytes(b"data2")

        errors = dfs.validate()
        assert errors == []

    def test_validate_duplicate_names(self):
        """Test validate detects duplicate filenames."""
        buffer = bytearray(102400)

        # Manually create catalog with duplicate names
        buffer[0:8] = b"DISK    "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 16  # 2 files
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        # File 1: $.TEST at sector 4, listed first as the higher
        buffer[8:15] = b"TEST   "
        buffer[15] = ord("$")
        buffer[256 + 8 : 256 + 16] = bytes([0, 0, 0, 0, 100, 0, 0, 4])

        # File 2: $.TEST at sector 2 (duplicate!)
        buffer[16:23] = b"TEST   "
        buffer[23] = ord("$")
        buffer[256 + 16 : 256 + 24] = bytes([0, 0, 0, 0, 100, 0, 0, 2])

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        errors = dfs.validate()
        assert len(errors) == 1
        assert "Duplicate" in str(errors[0])
        assert "$.TEST" in str(errors[0])


class TestCompaction:
    """Tests for compact()."""

    def test_compact_fragmented_disk(self):
        """Test compacting a fragmented disk."""
        buffer = bytearray(102400)

        buffer[0:8] = b"DISK    "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        # Create fragmentation
        (dfs.root / "$" / "FILE1").write_bytes(b"A" * 256)  # Sector 2
        (dfs.root / "$" / "FILE2").write_bytes(b"B" * 256)  # Sector 3
        (dfs.root / "$" / "FILE3").write_bytes(b"C" * 256)  # Sector 4

        # Delete middle file
        (dfs.root / "$" / "FILE2").unlink()

        # Now we have: FILE1 at 2, gap at 3, FILE3 at 4

        # Compact
        moved = dfs.compact()

        # Should move FILE3 to fill the gap
        assert moved == 2  # Both files rewritten

        # Verify files are sequential now (no gap); catalogue slot order is
        # by descending start sector, so compare the sector set, not slots.
        files = dfs.files
        assert sorted(f.start_sector for f in files) == [2, 3]

        # Verify data is intact
        assert (dfs.root / "$" / "FILE1").read_bytes() == b"A" * 256
        assert (dfs.root / "$" / "FILE3").read_bytes() == b"C" * 256

    def test_compact_moves_locked_files_and_keeps_them_locked(self):
        """Compaction relocates a locked file and leaves it locked.

        The lock bit is logical delete/overwrite protection, not a
        constraint on physical placement — a real ``*COMPACT`` moves locked
        files — so compaction must not refuse them.
        """
        buffer = bytearray(102400)
        buffer[0:8] = b"DISK    "
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)
        (dfs.root / "$" / "FIRST").write_bytes(b"A" * 256)  # sector 2
        (dfs.root / "$" / "LOCKED").write_bytes(b"B" * 256, access=Access.LWR)  # sector 3
        (dfs.root / "$" / "FIRST").unlink()  # leave a gap at sector 2

        dfs.compact()

        locked_entry = next(f for f in dfs.files if f.filename == "LOCKED")
        assert locked_entry.start_sector == 2  # moved down to fill the gap
        assert locked_entry.locked  # and still locked
        assert (dfs.root / "$" / "LOCKED").read_bytes() == b"B" * 256

    def test_compact_order_promotes_a_locked_file(self):
        """``--order`` works through locked files too (e.g. a locked !BOOT)."""
        buffer = bytearray(102400)
        buffer[0:8] = b"DISK    "
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)
        (dfs.root / "$" / "GAME").write_bytes(b"g" * 300)
        (dfs.root / "$" / "BOOT").write_bytes(b"b" * 300, access=Access.LWR)  # locked

        dfs.compact(order=["$.BOOT"])

        boot = next(f for f in dfs.files if f.filename == "BOOT")
        assert boot.start_sector == 2  # promoted to the lowest sector
        assert boot.locked

    def test_compact_already_compact(self):
        """Test compact on already compact disk."""
        buffer = bytearray(102400)

        buffer[0:8] = b"DISK    "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        # Add files sequentially
        (dfs.root / "$" / "FILE1").write_bytes(b"A" * 100)
        (dfs.root / "$" / "FILE2").write_bytes(b"B" * 100)

        # Already compact
        moved = dfs.compact()
        assert moved == 2  # All files rewritten

    def test_compact_empty_disk(self):
        """Test compact on empty disk."""
        buffer = bytearray(102400)

        buffer[0:8] = b"EMPTY   "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        moved = dfs.compact()
        assert moved == 0

    def test_compact_preserves_metadata(self):
        """Test compact preserves file metadata."""
        buffer = bytearray(102400)

        buffer[0:8] = b"DISK    "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 0
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90

        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

        # Add file with specific metadata
        (dfs.root / "$" / "PROG").write_bytes(b"X" * 500, load_address=0x1900, exec_address=0x8023)

        # Add another file then delete it to create fragmentation
        (dfs.root / "$" / "TEMP").write_bytes(b"Y" * 100)
        (dfs.root / "$" / "TEMP").unlink()

        # Compact
        dfs.compact()

        # Verify metadata preserved
        st = (dfs.root / "$" / "PROG").stat()
        assert st.load_address == 0x1900
        assert st.exec_address == 0x8023
        assert st.length == 500

    def _three_file_disc(self):
        buffer = bytearray(102400)
        buffer[0:8] = b"DISK    "
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90
        dfs = DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)
        (dfs.root / "$" / "GAME").write_bytes(b"g" * 300)
        (dfs.root / "$" / "LOADER").write_bytes(b"l" * 300)
        (dfs.root / "$" / "BOOT").write_bytes(b"b" * 300)
        return dfs

    def test_compact_with_order_lays_listed_files_first(self):
        """An explicit order places the named files in the lowest sectors."""
        dfs = self._three_file_disc()
        dfs.compact(order=["$.BOOT", "$.LOADER"])
        placed = sorted(dfs.files, key=lambda f: f.start_sector)
        # BOOT then LOADER first (lowest sectors), GAME — unlisted — follows.
        assert [f.path for f in placed] == ["$.BOOT", "$.LOADER", "$.GAME"]
        assert placed[0].start_sector == 2
        assert (dfs.root / "$" / "BOOT").read_bytes() == b"b" * 300

    def test_compact_order_is_a_partial_prefix(self):
        """Only the prefix is positioned; the rest keep their current order."""
        dfs = self._three_file_disc()
        dfs.compact(order=["$.BOOT"])
        placed = sorted(dfs.files, key=lambda f: f.start_sector)
        # BOOT first; GAME and LOADER follow in their existing catalogue order.
        assert [f.path for f in placed] == ["$.BOOT", "$.GAME", "$.LOADER"]

    def test_compact_order_unknown_path_raises(self):
        dfs = self._three_file_disc()
        with pytest.raises(FileNotFoundError, match="NOPE"):
            dfs.compact(order=["$.NOPE"])

    def test_compact_order_accepts_bare_filename(self):
        """A bare name resolves against the default $ directory."""
        dfs = self._three_file_disc()
        dfs.compact(order=["BOOT"])
        placed = sorted(dfs.files, key=lambda f: f.start_sector)
        assert placed[0].path == "$.BOOT"


class TestCatalogueOrdering:
    """Real Acorn DFS stores catalogue entries in descending start-sector
    order: entry 0 is the highest sector, and the file in the lowest
    sectors (often ``!BOOT``) is the last entry. oaknut matches it so the
    bytes it writes are those a real machine would.
    """

    def _disc(self):
        buffer = bytearray(102400)
        buffer[0:8] = b"DISK    "
        buffer[262] = 0x01  # 400 sectors: a 40-track side
        buffer[263] = 0x90
        return DFS.from_buffer(memoryview(buffer), ACORN_DFS_40T_SINGLE_SIDED)

    def test_entries_descending_by_start_sector(self):
        dfs = self._disc()
        (dfs.root / "$" / "BOOT").write_bytes(b"b" * 100)  # sector 2
        (dfs.root / "$" / "LOADER").write_bytes(b"l" * 100)  # sector 3
        (dfs.root / "$" / "GAME").write_bytes(b"g" * 100)  # sector 4
        sectors = [f.start_sector for f in dfs.files]
        assert sectors == sorted(sectors, reverse=True)
        # The first-written, lowest-sector file is the last catalogue entry.
        assert dfs.files[0].path == "$.GAME"
        assert dfs.files[-1].path == "$.BOOT"

    def test_order_stays_descending_after_remove(self):
        dfs = self._disc()
        for name in ("A", "B", "C", "D"):
            (dfs.root / "$" / name).write_bytes(name.encode() * 100)
        (dfs.root / "$" / "B").unlink()
        sectors = [f.start_sector for f in dfs.files]
        assert sectors == sorted(sectors, reverse=True)

    def test_order_stays_descending_after_compact(self):
        dfs = self._disc()
        (dfs.root / "$" / "A").write_bytes(b"a" * 100)
        (dfs.root / "$" / "B").write_bytes(b"b" * 100)
        (dfs.root / "$" / "C").write_bytes(b"c" * 100)
        (dfs.root / "$" / "B").unlink()
        dfs.compact()
        sectors = [f.start_sector for f in dfs.files]
        assert sectors == sorted(sectors, reverse=True)

    def test_high_load_address_survives_catalogue_rebuild(self):
        # Bits 16-17 of the load address live in the entry's extra byte; a
        # rebuild (here triggered by a delete) must preserve them.
        dfs = self._disc()
        (dfs.root / "$" / "PROG").write_bytes(b"p" * 100, load_address=0x30000)
        (dfs.root / "$" / "TEMP").write_bytes(b"t" * 100)
        (dfs.root / "$" / "TEMP").unlink()
        # Both top bits set marks a host address; it reads back as the OSFILE
        # value, with the high word set to FFFF.
        assert (dfs.root / "$" / "PROG").stat().load_address == 0xFFFF0000
