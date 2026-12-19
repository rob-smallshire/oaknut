"""Opening an archive, allowing for a known fault in its extra fields.

Some tool gives each ``ARC0`` field a length that counts the field's own
four-byte header, so the last field of an entry claims four bytes more than
there are (#102). :mod:`zipfile` refuses the whole archive. What was meant is
unambiguous, so the length is corrected in memory and the archive reopened;
the file itself is never changed.
"""

from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

from .models import SPARKFS_HEADER_ID, SPARKFS_SIGNATURE

_END_RECORD = struct.Struct("<4s4H2IH")
_END_SIGNATURE = b"PK\x05\x06"
_CENTRAL_HEADER = struct.Struct("<4s6H3I5H2I")
_CENTRAL_SIGNATURE = b"PK\x01\x02"
_FIELD_HEADER = struct.Struct("<HH")


def open_archive(source: Path | bytes) -> zipfile.ZipFile:
    """Open *source* for reading, correcting over-long ``ARC0`` lengths.

    Raises:
        zipfile.BadZipFile: If the archive has any other fault.
    """
    try:
        return zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source)
    except zipfile.BadZipFile:
        corrected = _with_arc0_lengths_corrected(
            source if isinstance(source, bytes) else source.read_bytes()
        )
        if corrected is None:
            raise
    return zipfile.ZipFile(io.BytesIO(corrected))


def _with_arc0_lengths_corrected(data: bytes) -> bytes | None:
    """*data* with its ``ARC0`` lengths corrected, or ``None`` if none were wrong.

    Only the central directory is corrected: :mod:`zipfile` skips over the
    copy of each field in the local headers without reading it.
    """
    corrected = bytearray(data)
    found = False
    for start, end in _central_extra_ranges(data):
        offset = start
        while offset + _FIELD_HEADER.size <= end:
            header_id, length = _FIELD_HEADER.unpack_from(data, offset)
            body = offset + _FIELD_HEADER.size
            if (
                header_id == SPARKFS_HEADER_ID
                and data.startswith(SPARKFS_SIGNATURE, body)
                and offset + length == end
            ):
                _FIELD_HEADER.pack_into(corrected, offset, header_id, end - body)
                found = True
            offset = body + length
    return bytes(corrected) if found else None


def _central_extra_ranges(data: bytes):
    """Yield the ``(start, end)`` of each central directory entry's extra fields."""
    end_offset = data.rfind(_END_SIGNATURE)
    if end_offset < 0 or end_offset + _END_RECORD.size > len(data):
        return
    _, _, _, _, count, directory_size, _, _ = _END_RECORD.unpack_from(data, end_offset)
    # As zipfile does, place the directory by where it ends, so that data
    # prepended to the archive does not matter.
    offset = end_offset - directory_size
    if offset < 0:
        return
    for _ in range(count):
        if offset + _CENTRAL_HEADER.size > end_offset or not data.startswith(
            _CENTRAL_SIGNATURE, offset
        ):
            return
        fields = _CENTRAL_HEADER.unpack_from(data, offset)
        name_length, extra_length, comment_length = fields[10:13]
        start = offset + _CENTRAL_HEADER.size + name_length
        yield start, start + extra_length
        offset = start + extra_length + comment_length
