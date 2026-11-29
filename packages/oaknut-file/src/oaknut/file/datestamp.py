"""The RISC OS load/exec datestamp codec.

When the top twelve bits of a file's load address are ``0xFFF`` the
load/exec pair no longer holds a real address: bits 8–19 of the load
address carry a 12-bit filetype, and the remaining bits hold a 40-bit
datestamp — a count of centiseconds since 1900-01-01 00:00:00. The
most significant byte of that count is the low byte of the load
address; the low four bytes are the exec address.

There is a single datestamp per file (RISC OS keeps no separate
creation / modification / access times), and it carries no timezone, so
this module works in naive local time throughout.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from oaknut.file.exceptions import DatestampRangeError

#: The RISC OS datestamp epoch — naive, no timezone.
RISCOS_EPOCH = datetime(1900, 1, 1)

#: A datestamped load address has all of its top twelve bits set.
_FILETYPE_MARKER = 0xFFF00000

#: The datestamp is a 40-bit centisecond count.
_MAX_CENTISECONDS = (1 << 40) - 1

#: One centisecond expressed in microseconds, the unit ``timedelta`` keeps.
_MICROSECONDS_PER_CENTISECOND = 10_000


def is_datestamped(load_address: int, exec_address: int | None) -> bool:
    """True if a load/exec pair carries a RISC OS filetype and datestamp.

    Two conditions must hold, both taken from RISC OS FileSwitch (which
    is what the Filer itself applies):

    1. The top twelve bits of the load address are ``0xFFF`` — the marker.
    2. The load and exec addresses differ. An equal pair is a plain
       load/exec address even when the marker is set: a BBC
       ``&FFFF0900/&FFFF0900``, a module load address like
       ``&FFFFFA00/&FFFFFA00``, or the ``&FFFFFFFF/&FFFFFFFF`` command
       file. This is the case whose raw centisecond arithmetic would
       otherwise invent a date in the first months of 1900–1901.

    *exec_address* may be ``None`` when it is unknown, in which case only
    the marker (condition 1) can be checked.
    """
    if (load_address & _FILETYPE_MARKER) != _FILETYPE_MARKER:
        return False
    return exec_address is None or load_address != exec_address


def decode_datestamp(load_address: int, exec_address: int) -> datetime | None:
    """The datestamp encoded in a load/exec pair, or None if unstamped.

    Returns a naive local :class:`~datetime.datetime` at the field's
    centisecond resolution, or ``None`` when the load address holds a
    real address rather than a filetype/datestamp.
    """
    if not is_datestamped(load_address, exec_address):
        return None
    centiseconds = ((load_address & 0xFF) << 32) | (exec_address & 0xFFFFFFFF)
    return RISCOS_EPOCH + timedelta(microseconds=centiseconds * _MICROSECONDS_PER_CENTISECOND)


def encode_datestamp(when: datetime) -> tuple[int, int]:
    """Encode a naive local datetime as ``(load_high_byte, exec_word)``.

    The returned high byte occupies bits 0–7 of the load address (the
    caller ORs in the ``0xFFF`` marker and the filetype); the exec word
    is the low four bytes. Sub-centisecond resolution is truncated. An
    instant outside the 40-bit field's range raises
    :class:`~oaknut.file.exceptions.DatestampRangeError`.
    """
    delta = when - RISCOS_EPOCH
    centiseconds = (
        delta.days * 8_640_000
        + delta.seconds * 100
        + delta.microseconds // _MICROSECONDS_PER_CENTISECOND
    )
    if not 0 <= centiseconds <= _MAX_CENTISECONDS:
        raise DatestampRangeError(
            f"{when.isoformat()} is outside the RISC OS datestamp range "
            "(1900-01-01 to the 40-bit centisecond overflow)"
        )
    return (centiseconds >> 32) & 0xFF, centiseconds & 0xFFFFFFFF


# -- The host boundary -------------------------------------------------------
#
# An Acorn datestamp records no timezone (see docs/dev/risc-os-datestamps.md),
# whereas a host modification time is an absolute instant. Crossing between
# them reads the naive value as UTC: nothing is shifted, so the digits a disc
# shows are the digits the host shows in UTC, and a round trip is exact.


def host_datestamp(host_path: str | os.PathLike) -> datetime:
    """The modification time of the host file or directory at *host_path*.

    Returned as a naive datetime, the UTC reading of the host's instant,
    to match the naive datestamps Acorn filesystems keep.
    """
    mtime_ns = os.stat(host_path).st_mtime_ns
    seconds, nanoseconds = divmod(mtime_ns, 1_000_000_000)
    instant = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return instant.replace(tzinfo=None, microsecond=nanoseconds // 1_000)


def set_host_datestamp(host_path: str | os.PathLike, when: datetime) -> None:
    """Set the modification time of the host object at *host_path* to *when*.

    *when* is a naive datestamp, read as UTC. The access time is kept.
    """
    delta = when.replace(tzinfo=timezone.utc) - _UNIX_EPOCH
    mtime_ns = (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000
    atime_ns = os.stat(host_path).st_atime_ns
    os.utime(host_path, ns=(atime_ns, mtime_ns))


_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
