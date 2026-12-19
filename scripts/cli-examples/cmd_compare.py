"""Example for ``disc compare`` — are two images equivalent?

The images are built in different orders, so their bytes differ, yet they
hold the same things: no output, and exit code 0. A change that someone
using the disc would notice is listed, and the exit code is 1.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_example_helper import in_tmp_dir, section, show, silent  # noqa: E402

with in_tmp_dir():
    Path("menu").write_bytes(b"MENU")
    Path("game").write_bytes(b"GAME")
    for image, names in (("old.adl", ("Menu", "Game")), ("new.adl", ("Game", "Menu"))):
        silent(f"disc create {image} --title Games")
        for name in names:
            silent(f"disc put '{image}:$.{name}' {name.lower()} --load 0x1900 --exec 0x8023")

    section("equivalent")
    show("cmp old.adl new.adl > /dev/null; echo cmp exit=$?")
    show("disc compare old.adl new.adl; echo exit=$?")

    section("different")
    silent("disc chmod 'new.adl:$.Game' LR/R")
    silent("disc rm 'new.adl:$.Menu'")
    show("disc compare old.adl new.adl --as display; echo exit=$?")
    show("disc compare old.adl new.adl --ignore access --as display; echo exit=$?")
