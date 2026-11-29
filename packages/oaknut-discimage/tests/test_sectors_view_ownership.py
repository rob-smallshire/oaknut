"""Sector views pin nothing: the buffer's owner can always close it (#38)."""

from __future__ import annotations

import mmap

import pytest
from oaknut.discimage import DiscImage, SurfaceSpec, UnifiedDisc
from oaknut.discimage.sectors_view import SectorsView

_SPEC = SurfaceSpec(
    num_tracks=4,
    sectors_per_track=4,
    bytes_per_sector=256,
    track_zero_offset_bytes=0,
    track_stride_bytes=1024,
)


@pytest.fixture
def mapping(tmp_path):
    image_filepath = tmp_path / "image.img"
    image_filepath.write_bytes(bytes(range(256)) * 16)
    with open(image_filepath, "r+b") as handle:
        mapped = mmap.mmap(handle.fileno(), 0)
        yield mapped
        if not mapped.closed:
            mapped.close()


def test_retained_views_do_not_stop_the_mapping_closing(mapping):
    root = memoryview(mapping)
    disc = UnifiedDisc(DiscImage(root, [_SPEC]))
    kept = [disc.sector_range(0, 2), disc.sector_range(3, 9)]
    assert kept[0][1] == 1
    kept[1][0:2] = b"\xaa\xbb"
    assert kept[1][0:4] == b"\xaa\xbb\x02\x03"
    root.release()
    mapping.close()
    assert mapping.closed


def test_a_view_of_a_released_buffer_refuses_access(mapping):
    root = memoryview(mapping)
    view = UnifiedDisc(DiscImage(root, [_SPEC])).sector_range(0, 1)
    root.release()
    with pytest.raises(ValueError):
        view[0]
    with pytest.raises(ValueError):
        view[0:4]
    with pytest.raises(ValueError):
        view[0:1] = b"x"


def test_spanning_reads_and_writes_across_ranges():
    buffer = memoryview(bytearray(range(16)))
    view = SectorsView.spanning(buffer, [(2, 4), (10, 13)])
    assert len(view) == 5
    assert view.tobytes() == bytes([2, 3, 10, 11, 12])
    assert (view[0], view[2], view[-1]) == (2, 10, 12)
    view[1:4] = b"\xf0\xf1\xf2"
    assert bytes(buffer[2:4]) == b"\x02\xf0"
    assert bytes(buffer[10:13]) == b"\xf1\xf2\x0c"
    view[4] = 0xFF
    assert buffer[12] == 0xFF
    with pytest.raises(IndexError):
        view[5]
