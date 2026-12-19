"""Round-trip every real BBC BASIC program in the disc-image corpus.

The strongest possible check on the :mod:`oaknut.basic` codec: take
genuine tokenised programs produced by real BBC machines (the ones
shipped inside this repo's DFS and ADFS test images), de-tokenise each to
a listing, re-tokenise it, and require the bytes to come back identical.
A program counts as round-tripping under either dialect it may be in:
BBC BASIC II, or BBC BASIC V for the Archimedes and RISC OS programs.

This is a cross-cutting test — it needs DFS *and* ADFS to read the images
and ``oaknut.basic`` to round-trip — so it lives with the other
cross-cutting image suites in ``oaknut-dfs``.

The programs known not to round-trip byte-exactly are listed in
:data:`KNOWN_LIMITATIONS` with the reason. Every *other* program found
must round-trip, so a regression in a currently-passing program fails
here even though the known limitations are tolerated.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip("oaknut.adfs")
pytest.importorskip("oaknut.basic")

from oaknut.basic import BASIC_II, BASIC_V, detokenise, tokenise  # noqa: E402

_WORKSPACE_ROOT = Path(__file__).resolve().parents[3]

# Programs that do not round-trip byte-exactly. None is an oaknut.basic
# defect: each is a property of how the particular program was tokenised,
# not of our BASIC II codec (whose crunch is verified vector-for-vector
# against the ROM in oaknut-basic's test_crunch_rules.py). The causes:
#
#   * foreign tokeniser — the program contains keyword tokens *interior*
#     to a name run (e.g. G[DIV]40, =[TRUE][ELSE]=), which BASIC II never
#     produces (a keyword matches only at a run start). These were
#     tokenised by a different BASIC — note most are on MasterWelcome.adl,
#     a BBC Master disc (BASIC IV) — so re-crunching under BASIC II rules
#     correctly yields the literal form.
#   * non-canonical line-number encoding — the &8D codec is many-to-one;
#     these were written (by RENUMBER or a tool) with a non-canonical
#     encoding that decodes correctly but re-encodes to the canonical form.
#   * tokens-after-REM — the program stores keyword tokens after a REM,
#     which the ROM crunch (and ours) never produces from text.
#   * BASIC V programs that no listing re-crunches to, on the 8BS Archimedes
#     disc arc-01 (the Arthur and RISC OS 3 programs round-trip under BASIC V,
#     #45): !Billion stores adjacent tokens (TRUE then ELSE) that only a
#     space-squeezing pass such as BASIC V's CRUNCH produces — the crunch
#     reads TRUEELSE as a name; !CustomVDU carries line 630 twice; and
#     !Deskfonts, !Multi and !Packdir keep bytes of &80 and above after REM
#     (a (c) sign, a rule of &AB), which list as keywords.
#   * packed programs — a packer has squeezed out the spaces that BASIC II
#     needs between a keyword and what follows it (ENDPROC then ELSE, TO
#     then a digit), so the listing crunches differently.
KNOWN_LIMITATIONS: frozenset[str] = frozenset(
    {
        "arc-01.640.adf:$.!Billion.!RunImage",
        "arc-01.640.adf:$.!CustomVDU.!RunImage",
        "arc-01.640.adf:$.!Deskfonts.!RunImage",
        "arc-01.640.adf:$.!Multi.!RunImage",
        "arc-01.640.adf:$.!Packdir.!RunImage",
        "Disc999-SphinxAdventureFIN.ssd:$.SPHINX",
        "L3-Utils.dsd:U.Init",
        "L3FS-ISW.adl:$.COPYF",
        "L3FS-ISW.adl:$.Utils.CopyFiles",
        "L3FS-ISW.adl:$.Utils.DirCopy",
        "Level_3_FS_Utilities_Disc_v106.dsd:U.Copyf",
        "MasterWelcome.adl:$.ADFS_Tutor",
        "MasterWelcome.adl:$.AdventInfo",
        "MasterWelcome.adl:$.Chardes",
        "MasterWelcome.adl:$.Copyfiles",
        "MasterWelcome.adl:$.DbaseInfo",
        "MasterWelcome.adl:$.Dircopy",
        "MasterWelcome.adl:$.EnvelInfo",
        "MasterWelcome.adl:$.Envelope",
        "MasterWelcome.adl:$.Modes",
        "MasterWelcome.adl:$.Pfill",
        "MasterWelcome.adl:$.TimPaint",
        "MasterWelcome.adl:$.TurtleInfo",
        # Packed programs from AMX Pagemaker Plus.
        "amx-pagemaker-plus.ssd:$.DEFINE",
        "amx-pagemaker-plus.ssd:$.DRAWSC",
        "amx-pagemaker-plus.ssd:$.MENU",
        "amx-pagemaker-plus.ssd:$.PREV2",
        "amx-pagemaker-plus.ssd:$.PREVIEW",
        "amx-pagemaker-plus.ssd:$.SETUP",
        # A crunched ("PACKED") Acorn User cover-disc program.
        "Tau87-a.adl:$.FEB87.PUSH",
        "l3server.adl:$.CopyF",
        "l3server.adl:$.WFSInit",
    }
)

# The corpus is large enough that a sharp drop signals images failing to
# open (rather than a genuinely empty sweep).
_MIN_PROGRAMS_EXPECTED = 120


def _looks_like_tokenised_basic(data: bytes) -> bool:
    """True for a well-formed program: 0D hi lo len ... records to 0D FF."""
    n = len(data)
    if n < 2 or data[0] != 0x0D:
        return False
    i = 0
    while i < n:
        if data[i] != 0x0D or i + 1 >= n:
            return False
        if data[i + 1] == 0xFF:
            return i + 2 == n
        if i + 4 > n:
            return False
        length = data[i + 3]
        if length < 4 or i + length > n:
            return False
        i += length
    return False


def _walk(path) -> Iterator[tuple[str, bytes]]:
    for entry in path.iterdir():
        if entry.is_dir():
            yield from _walk(entry)
        else:
            try:
                yield str(entry), entry.read_bytes()
            except Exception:  # noqa: BLE001 - unreadable entry; skip
                continue


def _programs() -> Iterator[tuple[str, bytes]]:
    """Yield (label, bytes) for every tokenised BASIC program in the corpus."""
    images = (
        sorted(_WORKSPACE_ROOT.glob("tests/**/*.ssd"))
        + sorted(_WORKSPACE_ROOT.glob("tests/**/*.dsd"))
        + sorted(_WORKSPACE_ROOT.glob("tests/**/*.adl"))
        + sorted(_WORKSPACE_ROOT.glob("tests/**/*.adf"))
    )
    for image in images:
        suffix = image.suffix.lower()
        # Open every committed image read-only: this sweep only reads, and a
        # read-only mapping guarantees the corpus files on disc cannot be
        # mutated (a stray write raises rather than silently persisting).
        try:
            if suffix in (".ssd", ".dsd"):
                from oaknut.dfs import DFS

                with DFS.from_file(image, read_only=True) as disc:
                    files = list(_walk(disc.root))
            else:
                from oaknut.adfs import ADFS

                with ADFS.from_file(image, read_only=True) as disc:
                    files = list(_walk(disc.root))
        except Exception:  # noqa: BLE001 - image that won't open; skip
            continue
        for name, data in files:
            if _looks_like_tokenised_basic(data):
                yield f"{image.name}:{name}", data


def _round_trips(data: bytes, dialect) -> bool:
    try:
        return tokenise(detokenise(data, dialect=dialect), dialect=dialect) == data
    except Exception:  # noqa: BLE001 - any codec failure counts as not round-tripping
        return False


def test_real_programs_round_trip_byte_exactly():
    checked = 0
    regressions: list[str] = []
    fixed: list[str] = []
    for label, data in _programs():
        checked += 1
        round_trips = any(_round_trips(data, dialect) for dialect in (BASIC_II, BASIC_V))
        if round_trips and label in KNOWN_LIMITATIONS:
            fixed.append(label)
        elif not round_trips and label not in KNOWN_LIMITATIONS:
            regressions.append(label)

    assert checked >= _MIN_PROGRAMS_EXPECTED, (
        f"only {checked} programs found; expected >= {_MIN_PROGRAMS_EXPECTED} "
        f"(are the disc images present and opening?)"
    )
    assert not regressions, "programs that used to round-trip now do not:\n  " + "\n  ".join(
        sorted(regressions)
    )
    # Not a failure, but flag known limitations that now pass so the list
    # can be trimmed (e.g. after a crunch fix lands).
    if fixed:
        print("\nKNOWN_LIMITATIONS entries that now round-trip (remove them):")
        for label in sorted(fixed):
            print(f"  {label}")
