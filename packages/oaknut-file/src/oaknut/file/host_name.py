"""Acorn leaf names as host filenames, and back.

Acorn filing systems use ``.`` as the path separator, so a leaf name
never holds one; ``/`` is an ordinary character in a leaf (``README/txt``,
``METAL/2``) but the host's path separator. RISC OS's DOSFS swaps the two
when it presents names across that boundary, and oaknut does the same, so
an exported ``METAL/2`` is the host file ``METAL.2`` and a host
``README.TXT`` imports as ``README/TXT``. The mapping is its own inverse
and never collides, since no Acorn leaf holds a ``.``. An INF sidecar
still records the true Acorn name.

A host filename must also stay inside the directory it is written into,
so a leaf whose host name could leave it is refused: one made only of
slashes (``.``, ``..``, or ``...``, which Windows reads as ``.``), or one
holding a backslash, colon or NUL, which some host reads as a directory
separator, a drive (``C:x``) or the end of the name. Such leaves occur
only on crafted or damaged discs and archives.
"""

from __future__ import annotations

__all__ = ["acorn_to_host_filename", "host_to_acorn_filename"]

_SWAP = str.maketrans({"/": ".", ".": "/"})

#: Characters some host reads as a separator, a drive or the end of a name.
_HOST_UNSAFE = frozenset("/\\:\0")


def acorn_to_host_filename(acorn_filename: str) -> str:
    """The host filename for the Acorn leaf *acorn_filename* (``/`` → ``.``).

    Raises :class:`~oaknut.file.UnsafeHostFilenameError` for a leaf whose
    host filename could name something outside the directory it is
    written into.
    """
    from oaknut.file.exceptions import UnsafeHostFilenameError

    host_filename = acorn_filename.translate(_SWAP)
    if not host_filename.strip(".") or _HOST_UNSAFE.intersection(host_filename):
        raise UnsafeHostFilenameError(
            f"{acorn_filename!r} has no safe host filename "
            f"({host_filename!r} could reach outside its directory)"
        )
    return host_filename


def host_to_acorn_filename(host_filename: str) -> str:
    """The Acorn leaf for the host filename *host_filename* (``.`` → ``/``)."""
    return host_filename.translate(_SWAP)
