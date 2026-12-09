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


# A host filename that could reach outside the directory it is written into
# is refused, whatever leaf produced it: a crafted disc or archive can hold
# a leaf of slashes, which the swap turns into "." or "..".


@pytest.mark.parametrize(
    "acorn_filename",
    [
        "",  # no name at all
        "/",  # "." — the directory itself
        "//",  # ".." — its parent
        "///",  # "..." — Windows strips the trailing dots, leaving "."
        "a\\b",  # a Windows directory separator
        "//\\x",  # "..\x" on Windows
        "C:x",  # drive-relative on Windows: discards the target directory
        "a\0b",  # NUL ends the name at the operating system
    ],
)
def test_refuses_a_leaf_whose_host_name_could_escape(acorn_filename):
    from oaknut.file import UnsafeHostFilenameError

    with pytest.raises(UnsafeHostFilenameError):
        acorn_to_host_filename(acorn_filename)


def test_unsafe_host_filename_is_a_data_error_not_an_os_error():
    from oaknut.exception import DataError
    from oaknut.file import UnsafeHostFilenameError

    assert issubclass(UnsafeHostFilenameError, DataError)
    assert not issubclass(UnsafeHostFilenameError, OSError)


@pytest.mark.parametrize("acorn_filename", ["/x", "x/", "a//b", "!BOOT", "$", "^"])
def test_dots_alongside_other_characters_are_safe(acorn_filename):
    assert acorn_to_host_filename(acorn_filename)
