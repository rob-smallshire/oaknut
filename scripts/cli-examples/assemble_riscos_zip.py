"""Assemble a RISC OS ZIP archive from a shelf of BBC Micro disc images.

Gathers two DFS cover discs into one ZIP, each under its own directory,
with every file's load and exec addresses carried in the SparkFS extra
field that RISC OS archivers read.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_example_helper import in_tmp_dir, section, show, silent  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MAGAZINES = REPO_ROOT / "tests" / "data" / "images" / "magazines"
SOURCES = [
    MAGAZINES / "micro-user" / "D-MU05_01.ssd",
    MAGAZINES / "a-and-b" / "aab-01.ssd",
]

with in_tmp_dir():
    silent("mkdir discs")
    for source in SOURCES:
        shutil.copy(source, "discs")

    section("gather")
    show("disc create shelf.zip")
    show("disc gather shelf.zip discs/D-MU05_01.ssd discs/aab-01.ssd")

    section("addresses")
    show("disc ls --detailed --metadata-lens addresses 'shelf.zip:$.aab-01'")
