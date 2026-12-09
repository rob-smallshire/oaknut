"""The SparkFS / Info-ZIP ``ARC0`` extra field, written as RISC OS writes it."""

from __future__ import annotations

import zipfile
from pathlib import Path

from oaknut.file import AcornMeta
from oaknut.zip import build_sparkfs_extra, parse_sparkfs_extra

_FIXTURES_DIRPATH = Path(__file__).parent / "fixtures"


class TestBuildSparkfsExtra:
    def test_matches_the_field_risc_os_wrote(self):
        # testdir-ro.zip was made on RISC OS (create_system 13): rebuilding
        # each member's field from the metadata it carries gives the same bytes.
        with zipfile.ZipFile(_FIXTURES_DIRPATH / "testdir-ro.zip") as archive:
            for info in archive.infolist():
                meta = parse_sparkfs_extra(info.extra)
                assert build_sparkfs_extra(meta) == info.extra, info.filename

    def test_carries_bbc_addresses_unchanged(self):
        meta = AcornMeta(load_address=0xFFFF1900, exec_address=0xFFFF8023, access=0x0B)
        extra = build_sparkfs_extra(meta)
        assert extra[:4] == b"AC\x14\x00"
        assert extra[4:8] == b"ARC0"
        back = parse_sparkfs_extra(extra)
        assert (back.load_address, back.exec_address, back.access) == (
            0xFFFF1900,
            0xFFFF8023,
            0x0B,
        )

    def test_unknown_fields_are_written_as_zero(self):
        extra = build_sparkfs_extra(AcornMeta(load_address=0x1900))
        back = parse_sparkfs_extra(extra)
        assert (back.load_address, back.exec_address, back.access) == (0x1900, 0, 0)
