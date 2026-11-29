"""Acorn leaf names <-> host filenames, RISC OS DOSFS-style (#101).

Acorn uses ``.`` as its path separator, so a leaf never holds one; a ``/``
is an ordinary character there but the host's separator. RISC OS swaps
the two when it presents names across that boundary, and so does oaknut.
"""

from __future__ import annotations

import pytest
from oaknut.file import acorn_to_host_filename, host_to_acorn_filename


@pytest.mark.parametrize(
    "acorn_filename, host_filename",
    [
        ("METAL/2", "METAL.2"),
        ("README/txt", "README.txt"),
        ("a/b/c", "a.b.c"),
        ("PLAIN", "PLAIN"),
        ("!BOOT", "!BOOT"),
    ],
)
def test_swaps_slash_and_dot_both_ways(acorn_filename, host_filename):
    assert acorn_to_host_filename(acorn_filename) == host_filename
    assert host_to_acorn_filename(host_filename) == acorn_filename


def test_host_name_never_holds_the_host_separator():
    assert "/" not in acorn_to_host_filename("x/y/z")
