"""Setting the boot option on New Map discs.

FileCore's ``WriteBootOption`` (s/FileCore60) stores the option in zone 0's
disc record only — ``ZoneHead + DiscRecord_BootOpt`` — then marks zone 0
(recomputing its check byte) and writes the map, both copies. The boot
block's partial disc record is left alone.
"""

from __future__ import annotations

import pytest
from oaknut.adfs.adfs import ADFS, ADFS_E, ADFS_E_PLUS, ADFS_F, ADFS_F_PLUS, ADFS_G
from oaknut.adfs.new_map import DiscRecord, calculate_zone_check, compute_bootmap
from oaknut.file import BootOption

_FLOPPIES = [ADFS_E, ADFS_E_PLUS, ADFS_F, ADFS_F_PLUS, ADFS_G]
_FLOPPY_IDS = ["E", "E+", "F", "F+", "G"]


def _raw(adfs) -> bytes:
    return bytes(adfs._disc.sector_range(0, adfs._disc.num_sectors))


def _map_offset(dr: DiscRecord) -> int:
    """Where the map starts: sector 0 on one zone, mid-disc (bootmap) on several."""
    return 0 if dr.nzones == 1 else compute_bootmap(dr)


@pytest.mark.parametrize("fmt", _FLOPPIES, ids=_FLOPPY_IDS)
@pytest.mark.parametrize("option", list(BootOption))
def test_floppy_boot_option_is_set_and_the_map_stays_valid(fmt, option, tmp_path):
    image = tmp_path / "disc.adf"
    with ADFS.create_file(image, fmt, title="Boot") as adfs:
        adfs.boot_option = option
        assert adfs.boot_option == option
    with ADFS.from_file(image) as adfs:
        assert adfs.boot_option == option
        assert adfs.validate() == []
        assert adfs.disc_name == "Boot"


def test_hard_disc_boot_option_is_set_and_the_map_stays_valid():
    adfs = ADFS.create_new_map_hard_disc("20MB", title="Hard")
    try:
        adfs.boot_option = BootOption.EXEC
        raw = bytes(adfs._disc.sector_range(0, adfs._disc.num_sectors))
    finally:
        adfs.close()
    reopened = ADFS.from_buffer(memoryview(bytearray(raw)))
    try:
        assert reopened.boot_option == BootOption.EXEC
        assert reopened.validate() == []
    finally:
        reopened.close()


@pytest.mark.parametrize("fmt", [ADFS_E, ADFS_F], ids=["E", "F"])
def test_only_zone_zero_of_the_map_changes(fmt):
    adfs = ADFS.create(fmt, title="Boot")
    try:
        before = _raw(adfs)
        adfs.boot_option = BootOption.RUN
        after = _raw(adfs)
        dr = adfs._map.disc_record
    finally:
        adfs.close()
    start = _map_offset(dr)
    secsize = dr.sector_size
    changed = {i for i in range(len(after)) if before[i] != after[i]}
    zone0 = set(range(start, start + secsize))
    copy0 = set(range(start + dr.nzones * secsize, start + (dr.nzones + 1) * secsize))
    assert changed and changed <= zone0 | copy0
    # The disc record's BootOpt byte, and zone 0's check byte, both copies.
    assert after[start + 0x04 + 0x07] == BootOption.RUN
    zone = after[start : start + secsize]
    assert calculate_zone_check(zone, 0, dr.log2_sector_size) == zone[0]
    assert after[start + dr.nzones * secsize : start + (dr.nzones + 1) * secsize] == zone


def test_setting_the_same_option_changes_nothing():
    adfs = ADFS.create(ADFS_E, title="Boot")
    try:
        before = _raw(adfs)
        adfs.boot_option = BootOption.OFF
        assert _raw(adfs) == before
    finally:
        adfs.close()
