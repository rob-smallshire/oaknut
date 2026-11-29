"""Acorn leaf names as host filenames, and back.

Acorn filing systems use ``.`` as the path separator, so a leaf name
never holds one; ``/`` is an ordinary character in a leaf (``README/txt``,
``METAL/2``) but the host's path separator. RISC OS's DOSFS swaps the two
when it presents names across that boundary, and oaknut does the same, so
an exported ``METAL/2`` is the host file ``METAL.2`` and a host
``README.TXT`` imports as ``README/TXT``. The mapping is its own inverse
and never collides, since no Acorn leaf holds a ``.``. An INF sidecar
still records the true Acorn name.
"""

from __future__ import annotations

__all__ = ["acorn_to_host_filename", "host_to_acorn_filename"]

_SWAP = str.maketrans({"/": ".", ".": "/"})


def acorn_to_host_filename(acorn_filename: str) -> str:
    """The host filename for the Acorn leaf *acorn_filename* (``/`` → ``.``)."""
    return acorn_filename.translate(_SWAP)


def host_to_acorn_filename(host_filename: str) -> str:
    """The Acorn leaf for the host filename *host_filename* (``.`` → ``/``)."""
    return host_filename.translate(_SWAP)
