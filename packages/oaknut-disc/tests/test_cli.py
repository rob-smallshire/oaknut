"""Tests for the disc CLI commands.

Uses Click's CliRunner to drive each subcommand against in-memory
disc images created by the library fixtures.
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.cli.help import strip_rst
from oaknut.disc.cli import cli


def _trimmed_to_last_byte_ssd(tmp_path: Path) -> Path:
    """Write an SSD trimmed to the last byte of its last file.

    Reproduces the real ``hicomal.ssd`` from stardot p492650: an 80-track
    catalogue declaring 800 sectors, files laid down contiguously, and the
    backing file cut off at the last byte of the highest-placed file — so
    it is neither a whole number of sectors nor as long as the declared
    disc. Returns the trimmed image path.
    """
    from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

    full_filepath = tmp_path / "full.ssd"
    with DFS.create_file(full_filepath, ACORN_DFS_80T_SINGLE_SIDED, title="HICOMAL") as dfs:
        (dfs.root / "$.LOWROM").write_bytes(bytes((i * 7) & 0xFF for i in range(16384)))
        (dfs.root / "$.BIGFILE").write_bytes(bytes((i * 13 + 5) & 0xFF for i in range(16309)))

    raw = bytearray(full_filepath.read_bytes())
    with DFS.from_file(full_filepath, ACORN_DFS_80T_SINGLE_SIDED) as dfs:
        last_byte = max(f.start_sector * 256 + f.length for f in dfs.files)
    assert last_byte % 256 != 0, "test fixture should be ragged"

    trimmed_filepath = tmp_path / "hicomal.ssd"
    trimmed_filepath.write_bytes(raw[:last_byte])
    return trimmed_filepath


# ---------------------------------------------------------------------------
# Version and help
# ---------------------------------------------------------------------------


class TestCLIBasics:
    def test_version(self, runner: CliRunner) -> None:
        from oaknut.disc import __version__

        result = runner.invoke(cli, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "ls" in result.output
        assert "cat" in result.output
        assert "create" in result.output

    def test_star_alias_cat_lowercase(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["*cat", str(dfs_image_filepath)])
        assert result.exit_code == 0

    def test_star_alias_cat_uppercase(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["*CAT", str(dfs_image_filepath)])
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Inspection: ls
# ---------------------------------------------------------------------------


class TestLs:
    def test_ls_dfs_bare_lists_populated_directory_letters(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        """Bare ``disc ls IMAGE`` on DFS lists the populated directory
        letters — the children of the nameless root, matching the
        per-FS "default INNER_PATH = root" model. Drill into a letter
        with ``disc ls IMAGE:$`` (or ``:A``, etc.) for the files.
        """
        result = runner.invoke(cli, ["ls", "--as", "display", str(dfs_image_filepath)])
        assert result.exit_code == 0
        # The format is named by its extension key, not an ad-hoc label.
        assert "acorn-dfs" in result.output
        # The bare listing carries directory rows, not file rows.
        # $ is the populated letter in the standard fixture.
        assert "$" in result.output
        assert "dir" in result.output
        # The files in $ should NOT appear at this level.
        assert "Hello" not in result.output

    def test_ls_dfs_dollar_lists_files(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        """Drilling into ``$`` lists the files filed under it."""
        result = runner.invoke(cli, ["ls", "--as", "display", f"{dfs_image_filepath}:$"])
        assert result.exit_code == 0
        assert "Hello" in result.output
        assert "Data" in result.output

    def test_ls_adfs_root(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["ls", "--as", "display", str(adfs_image_filepath)])
        assert result.exit_code == 0
        assert "Hello" in result.output
        assert "Games" in result.output
        assert "adfs" in result.output

    def test_ls_adfs_subdirectory(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["ls", f"{adfs_image_filepath}:$.Games"])
        assert result.exit_code == 0
        assert "Elite" in result.output

    def test_ls_afs_prefix(self, runner: CliRunner, afs_image_filepath: Path) -> None:
        # The fixture is an ADFS-L (interleaved) floppy with an AFS tail
        # partition, so this also exercises geometry-aware de-interleaving
        # of the recursed region through the CLI.
        result = runner.invoke(cli, ["ls", "--as", "display", f"{afs_image_filepath}:afs:"])
        assert result.exit_code == 0
        assert "afs" in result.output
        assert "Greeting" in result.output

    def test_ls_nonexistent_path(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["ls", f"{dfs_image_filepath}:$.NOPE"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_ls_prefix_mismatch(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        # A prefix selects a *partition*, not a format. A DFS disc has no
        # ``adfs`` partition, so the selector is rejected — and the error
        # lists what partitions the disc actually does offer.
        result = runner.invoke(cli, ["ls", f"{dfs_image_filepath}:adfs:$"])
        assert result.exit_code != 0
        assert "no such partition 'adfs'" in result.output
        assert "acorn-dfs" in result.output

    def test_ls_machine_columns_are_numeric(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        """JSON: addresses are integers (base-free), length a decimal int."""
        import json as _json

        result = runner.invoke(cli, ["ls", "--as", "json", f"{dfs_image_filepath}:$"])
        assert result.exit_code == 0, result.output
        rows = _json.loads(result.output)["reports"]["entries"]["rows"]
        hello = next(r for r in rows if r["name"] == "Hello")
        assert hello["load"] == 0x1900
        assert hello["exec"] == 0x8023
        assert isinstance(hello["length"], int)

    def test_ls_display_addresses_are_hex(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        """Display: addresses keep the conventional ``0x`` hex form."""
        result = runner.invoke(
            cli, ["ls", "--as", "display", "--detailed", f"{dfs_image_filepath}:$"]
        )
        assert result.exit_code == 0, result.output
        assert "0x001900" in result.output
        assert "0x008023" in result.output

    def test_ls_display_elides_names_from_the_middle(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """A squeezed listing elides names rather than wrapping them.

        Every detailed column in 40 terminal columns leaves the Name
        column far less width than a full ADFS name needs. Wrapping would
        spill each entry over two rows, stranding the name from its data;
        eliding from the middle keeps one row per entry and keeps the
        tail, which is what tells these two names apart.

        Rendered without a header: Rich draws the light box style on
        Windows, where a column-label row opens with the same character
        as a body row and could not be told apart when counting rows.
        """
        from oaknut.adfs import ADFS, ADFS_L

        filepath = tmp_path / "long.adl"
        with ADFS.create_file(filepath, ADFS_L, title="Long") as adfs:
            (adfs.root / "Dircopy267").write_bytes(b"x" * 16)
            (adfs.root / "Dircopy254").write_bytes(b"x" * 16)

        result = runner.invoke(
            cli,
            ["ls", "--as", "display", "--detailed", "--no-header", f"{filepath}:$"],
            env={"COLUMNS": "40"},
        )
        assert result.exit_code == 0, result.output
        body_rows = [line for line in result.output.splitlines() if line.lstrip().startswith("│")]
        assert len(body_rows) == 2, result.output  # one row per entry, not one per line
        names = [row.split("│")[1].strip() for row in body_rows]
        assert all("…" in name for name in names), names
        # The discriminating tails survive; the shared head does not blur them.
        assert {name[-1] for name in names} == {"7", "4"}, names


class TestForceFilesystem:
    """``--filesystem`` / ``--geometry`` force the interpretation of an
    image that content-based identification cannot recognise — the
    escape hatch the unrecognised-image error advertises.
    """

    @staticmethod
    def _unidentifiable_ssd(tmp_path: Path) -> Path:
        # An all-zero 200K image: a blank surface that no installed
        # filesystem recognises (a wiped catalogue is not well-formed).
        filepath = tmp_path / "mystery.ssd"
        filepath.write_bytes(b"\x00" * 204800)
        return filepath

    def test_bare_ls_cannot_identify(self, runner: CliRunner, tmp_path: Path) -> None:
        result = runner.invoke(cli, ["ls", str(self._unidentifiable_ssd(tmp_path))])
        assert result.exit_code != 0
        assert "no installed filesystem recognises" in result.output

    def test_filesystem_flag_forces_the_read(self, runner: CliRunner, tmp_path: Path) -> None:
        result = runner.invoke(
            cli, ["ls", "--filesystem", "acorn-dfs", str(self._unidentifiable_ssd(tmp_path))]
        )
        assert result.exit_code == 0, result.output

    def test_filesystem_flag_on_cat(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        # Forcing the correct filesystem on a normal image reads as usual.
        result = runner.invoke(
            cli, ["cat", "--filesystem", "acorn-dfs", f"{dfs_image_filepath}:$.HELLO"]
        )
        assert result.exit_code == 0, result.output
        assert "Hello" in result.output

    def test_filesystem_flag_on_tree(self, runner: CliRunner, tmp_path: Path) -> None:
        # tree's whole-image view normally walks partition discovery
        # (which fails to identify); forcing bypasses it to one mount.
        result = runner.invoke(
            cli, ["tree", "--filesystem", "acorn-dfs", str(self._unidentifiable_ssd(tmp_path))]
        )
        assert result.exit_code == 0, result.output

    def test_filesystem_flag_on_stat(self, runner: CliRunner, tmp_path: Path) -> None:
        result = runner.invoke(
            cli, ["stat", "--filesystem", "acorn-dfs", str(self._unidentifiable_ssd(tmp_path))]
        )
        assert result.exit_code == 0, result.output

    def test_geometry_flag_pins_layout(self, runner: CliRunner, tmp_path: Path) -> None:
        # An explicit --geometry is honoured alongside --filesystem.
        result = runner.invoke(
            cli,
            [
                "ls",
                "--filesystem",
                "acorn-dfs",
                "--geometry",
                "80t-ss",
                str(self._unidentifiable_ssd(tmp_path)),
            ],
        )
        assert result.exit_code == 0, result.output

    def test_unknown_forced_filesystem_errors(self, runner: CliRunner, tmp_path: Path) -> None:
        result = runner.invoke(
            cli, ["ls", "--filesystem", "no-such-fs", str(self._unidentifiable_ssd(tmp_path))]
        )
        assert result.exit_code != 0


class TestControlCharacterRendering:
    """A disc title (or filename) carrying control characters must render
    safely for humans (Unicode Control Pictures) yet keep the raw bytes
    for machine formatters. The Oxford Pascal 80-track disc titles itself
    ``\\x0cPascal\\n\\r``.
    """

    @staticmethod
    def _control_titled_image(tmp_path: Path) -> Path:
        # A normal DFS image with a control-character disc title poked into
        # the catalogue (sector 0 bytes 0..7 + sector 1 bytes 0..3). The
        # doctored bytes are written to a *fresh* path: create_file leaves
        # the source memory-mapped (the caller still holds the DFS), and
        # on Windows you cannot reopen a mapped file for writing, so we
        # must not overwrite it in place.
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        base_filepath = tmp_path / "base.ssd"
        with DFS.create_file(base_filepath, ACORN_DFS_80T_SINGLE_SIDED, title="X") as dfs:
            (dfs.root / "$.HELLO").write_bytes(b"hi")
        raw = bytearray(base_filepath.read_bytes())
        title = b"\x0cPascal\n\r"  # form-feed, "Pascal", LF, CR
        raw[0 : len(title[:8])] = title[:8]
        raw[256 : 256 + len(title[8:])] = title[8:]
        ctrl_filepath = tmp_path / "ctrl.ssd"
        ctrl_filepath.write_bytes(raw)
        return ctrl_filepath

    def test_stat_display_uses_control_pictures(self, runner: CliRunner, tmp_path: Path) -> None:
        image_filepath = self._control_titled_image(tmp_path)
        result = runner.invoke(cli, ["stat", "--as", "display", str(image_filepath)])
        assert result.exit_code == 0, result.output
        # Humans see inert glyphs, never the raw cursor-driving controls.
        assert "␌Pascal␊␍" in result.output
        for raw_control in ("\x0c", "\x0a", "\x0d"):
            assert raw_control not in result.output.replace("\n", "")

    def test_stat_json_preserves_raw_bytes(self, runner: CliRunner, tmp_path: Path) -> None:
        import json as _json

        image_filepath = self._control_titled_image(tmp_path)
        result = runner.invoke(cli, ["stat", "--as", "json", str(image_filepath)])
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output)
        row = payload["reports"]["partition_1"]["rows"][0]
        assert row["title"] == "\x0cPascal\n\r"

    def test_stat_tsv_is_single_uncorrupted_record(self, runner: CliRunner, tmp_path: Path) -> None:
        image_filepath = self._control_titled_image(tmp_path)
        result = runner.invoke(cli, ["stat", "--as", "tsv", str(image_filepath)])
        assert result.exit_code == 0, result.output
        # The title's embedded newline must not split the Title record.
        # Split on the real record separator only (not str.splitlines(),
        # which itself breaks on the raw form-feed in the machine value):
        # exactly one record carries "Title", with its value intact.
        title_lines = [ln for ln in result.output.split("\n") if "Title" in ln]
        assert len(title_lines) == 1, result.output
        assert "Pascal" in title_lines[0], repr(result.output)

    def test_ls_display_heading_uses_control_pictures(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        # The disc title appears in the ls heading (the table title, not a
        # cell). Humans must see control pictures there too, never raw
        # cursor-driving controls.
        image_filepath = self._control_titled_image(tmp_path)
        result = runner.invoke(cli, ["ls", "--as", "display", str(image_filepath)])
        assert result.exit_code == 0, result.output
        assert "␌Pascal␊␍" in result.output
        for raw_control in ("\x0c", "\x0a", "\x0d"):
            assert raw_control not in result.output.replace("\n", "")

    def test_ls_json_heading_preserves_raw_bytes(self, runner: CliRunner, tmp_path: Path) -> None:
        import json as _json

        image_filepath = self._control_titled_image(tmp_path)
        result = runner.invoke(cli, ["ls", "--as", "json", str(image_filepath)])
        assert result.exit_code == 0, result.output
        title = _json.loads(result.output)["reports"]["entries"]["metadata"]["title"]
        assert "\x0cPascal\n\r" in title


# ---------------------------------------------------------------------------
# Issue #12 — disc ls and disc stat must format AFS access bytes using the
# on-disc AFS bit layout, not the wire-form Acorn byte layout.
# ---------------------------------------------------------------------------


class TestAccessBytesFormattedCorrectlyOnAFS:
    @pytest.mark.parametrize(
        "filename, expected_attr",
        [
            ("alpha", "WR/R"),
            ("bravo", "LWR/R"),
            ("charlie", "WR/WR"),
            ("delta", "/"),
        ],
    )
    def test_ls_afs_attributes_match_written_access(
        self,
        runner: CliRunner,
        afs_image_with_access_bytes: Path,
        filename: str,
        expected_attr: str,
    ) -> None:
        result = runner.invoke(cli, ["ls", f"{afs_image_with_access_bytes}:afs:$"])
        assert result.exit_code == 0, result.output
        # Find the row for this file and check the Attr column matches
        # the AFS-form string the file was written with.
        row = next(
            (line for line in result.output.splitlines() if filename in line),
            None,
        )
        assert row is not None, f"no row for {filename!r} in:\n{result.output}"
        assert expected_attr in row, (
            f"expected {expected_attr!r} in row for {filename!r}, got: {row!r}"
        )

    @pytest.mark.parametrize(
        "filename, expected_attr",
        [
            ("alpha", "WR/R"),
            ("bravo", "LWR/R"),
            ("charlie", "WR/WR"),
        ],
    )
    def test_stat_afs_attributes_match_written_access(
        self,
        runner: CliRunner,
        afs_image_with_access_bytes: Path,
        filename: str,
        expected_attr: str,
    ) -> None:
        result = runner.invoke(
            cli,
            ["stat", f"{afs_image_with_access_bytes}:afs:$.{filename}"],
        )
        assert result.exit_code == 0, result.output
        # Default piped output is TSV ("Attr\tWR/R"); display mode uses
        # a bordered table.  Match either by looking for Attr on a line
        # followed by the expected symbolic string.
        attr_line = next(ln for ln in result.output.splitlines() if "Attr" in ln)
        assert expected_attr in attr_line, attr_line

    def test_ls_afs_directory_marked_as_dir_in_type_column(
        self,
        runner: CliRunner,
        afs_image_with_access_bytes: Path,
    ) -> None:
        """A directory must render with ``type=dir``, not be
        misinterpreted as a file.
        """
        result = runner.invoke(cli, ["ls", f"{afs_image_with_access_bytes}:afs:$"])
        assert result.exit_code == 0, result.output
        # Directory rows carry the bare name, type=dir, and no
        # load/exec/attr. The Type column discriminates dir from file
        # so scripts don't have to parse a name marker.
        assert "Folder" in result.output
        # The TSV form has tab-separated fields; check the dir row's
        # Type value is "dir".
        assert "Folder\tdir" in result.output

    def test_ls_adfs_unchanged(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        """Regression: ADFS ls must still produce its wire-form
        Access rendering — the fix must not affect non-AFS paths.
        """
        result = runner.invoke(cli, ["ls", str(adfs_image_filepath)])
        assert result.exit_code == 0, result.output
        # ADFS files written without explicit access get default
        # owner R+W; rendered as "WR/" by format_access_text.
        assert "WR/" in result.output


class TestLsSorting:
    """``disc ls`` lists entries in natural, case-insensitive order."""

    def test_dfs_listing_is_natural_sorted(self, runner: CliRunner, tmp_path: Path) -> None:
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        image = tmp_path / "sorted.ssd"
        with DFS.create_file(image, ACORN_DFS_80T_SINGLE_SIDED, title="SORT") as dfs:
            # Written low-sector first, so the raw catalogue order (descending
            # sector) is the reverse; FILE2/FILE10 separate natural order from
            # plain lexicographic (where "10" sorts before "2").
            (dfs.root / "$.ALPHA").write_bytes(b"a")
            (dfs.root / "$.FILE2").write_bytes(b"b")
            (dfs.root / "$.FILE10").write_bytes(b"c")
        out = runner.invoke(cli, ["ls", f"{image}:$"]).output
        assert out.index("ALPHA") < out.index("FILE2") < out.index("FILE10")

    def test_adfs_listing_is_case_insensitive(self, runner: CliRunner, tmp_path: Path) -> None:
        from oaknut.adfs import ADFS, ADFS_L

        image = tmp_path / "ci.adl"
        with ADFS.create_file(image, ADFS_L, title="CI") as adfs:
            (adfs.root / "Banana").write_bytes(b"b")
            (adfs.root / "apple").write_bytes(b"a")
        out = runner.invoke(cli, ["ls", str(image)]).output
        # "apple" before "Banana" — case folded, not ASCII (where B < a).
        assert out.index("apple") < out.index("Banana")

    def test_tree_listing_is_natural_sorted(self, runner: CliRunner, tmp_path: Path) -> None:
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        image = tmp_path / "tree.ssd"
        with DFS.create_file(image, ACORN_DFS_80T_SINGLE_SIDED, title="TREE") as dfs:
            (dfs.root / "$.ALPHA").write_bytes(b"a")
            (dfs.root / "$.FILE2").write_bytes(b"b")
            (dfs.root / "$.FILE10").write_bytes(b"c")
        out = runner.invoke(cli, ["tree", str(image)]).output
        assert out.index("ALPHA") < out.index("FILE2") < out.index("FILE10")


# ---------------------------------------------------------------------------
# Issue #10 — disc ls --access-byte / -H shows the raw access byte as two
# hex digits alongside the symbolic column.
# ---------------------------------------------------------------------------


class TestLsAccessByteFlag:
    @pytest.mark.parametrize("flag", ["--access-byte", "-H"])
    def test_afs_access_byte_flag_shows_hex(
        self,
        runner: CliRunner,
        afs_image_with_access_bytes: Path,
        flag: str,
    ) -> None:
        """``--access-byte`` / ``-H`` adds a hex column for AFS files."""
        result = runner.invoke(cli, ["ls", flag, f"{afs_image_with_access_bytes}:afs:$"])
        assert result.exit_code == 0, result.output
        # WR/R on AFS, expressed as the canonical wire-form Access byte
        # the CLI uses everywhere: R (0x01) + W (0x02) + PR (0x10) = 0x13.
        # The "0x" prefix makes it unambiguously hex and directly
        # copy-pasteable into ``disc chmod``.
        row = next(line for line in result.output.splitlines() if "alpha" in line)
        assert "0x13" in row, f"expected 0x13 in row, got: {row!r}"
        assert "WR/R" in row, f"symbolic form must remain, got: {row!r}"

    def test_afs_access_byte_distinct_per_file(
        self,
        runner: CliRunner,
        afs_image_with_access_bytes: Path,
    ) -> None:
        result = runner.invoke(cli, ["ls", "-H", f"{afs_image_with_access_bytes}:afs:$"])
        assert result.exit_code == 0, result.output
        # Each file's hex byte appears on its own row, "0x"-prefixed.
        # Bytes are the canonical wire-form Access — see Access definition
        # in oaknut.file.access for the bit layout.
        expected = {
            "alpha": "0x13",  # WR/R  = R | W | PR
            "bravo": "0x1B",  # LWR/R = L | R | W | PR
            "charlie": "0x33",  # WR/WR = R | W | PR | PW
            "delta": "0x00",  # /
        }
        for name, hex_byte in expected.items():
            row = next(
                (line for line in result.output.splitlines() if name in line),
                None,
            )
            assert row is not None, f"no row for {name!r}"
            assert hex_byte in row, f"expected {hex_byte!r} in row for {name!r}, got: {row!r}"

    def test_adfs_access_byte_flag(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        """Flag also works on ADFS files."""
        result = runner.invoke(cli, ["ls", "-H", str(adfs_image_filepath)])
        assert result.exit_code == 0, result.output
        # ADFS default write_bytes access is WR/R = owner R+W + public R
        # = wire byte R(0x01) | W(0x02) | PR(0x10) = 0x13.
        row = next(line for line in result.output.splitlines() if "Hello" in line)
        assert "0x13" in row, f"expected 0x13 in row, got: {row!r}"
        assert "WR/" in row

    def test_dfs_access_byte_flag(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        """DFS files: unlocked (0x03 = R | W) and locked (0x0B = R | W | L)."""
        result = runner.invoke(cli, ["ls", "-H", f"{dfs_image_filepath}:$"])
        assert result.exit_code == 0, result.output
        # DFS files are implicitly owner-readable and owner-writable; the
        # canonical wire byte for an unlocked DFS file is 0x03 (R | W).
        assert "0x03" in result.output

    def test_access_byte_round_trips_to_chmod(
        self,
        runner: CliRunner,
        afs_image_with_access_bytes: Path,
    ) -> None:
        """The displayed hex string feeds straight back into chmod.

        Guards against accidentally dropping the ``0x`` prefix (which
        ``parse_access`` would still accept for most values but at a
        round trip through the letter-disambiguation branch, e.g.
        ``"WR"`` would be symbolic not hex).
        """
        from oaknut.file import parse_access

        # Parse "0x13" (canonical wire-form for WR/R) the way disc chmod
        # parses its argument. If the ls output format ever changed to a
        # bare "13", this would still work — but "WR" (also two valid hex
        # digits) wouldn't, so insist on the explicit prefix.
        result = runner.invoke(cli, ["ls", "-H", f"{afs_image_with_access_bytes}:afs:$"])
        assert result.exit_code == 0, result.output
        row = next(line for line in result.output.splitlines() if "alpha" in line)
        # The row has cells separated by tabs in the default TSV
        # output (CliRunner has no TTY).  Either tab or Rich-border
        # splits pick out the 0x-prefixed cell.
        separators = "\t│"
        import re as _re

        tokens = [t for t in _re.split(f"[{separators}]", row) if "0x" in t]
        assert tokens, f"no 0x-prefixed token in row: {row!r}"
        hex_token = tokens[-1].strip()
        assert hex_token.startswith("0x")
        # Round-trip: parse_access must accept the ls output unchanged.
        assert int(parse_access(hex_token)) == 0x13

    def test_chmod_bad_access_string_is_a_clean_error_not_a_traceback(
        self,
        runner: CliRunner,
        adfs_image_filepath: Path,
    ) -> None:
        """A malformed ACCESS argument must be reported cleanly.

        ``chmod`` used to let ``parse_access``'s ValueError escape the CLI
        error boundary, dumping a raw Python traceback at the user (e.g. the
        unsupported ``+L`` incremental syntax). It must exit non-zero with an
        informative message and no leaked exception instead.
        """
        result = runner.invoke(cli, ["chmod", f"{adfs_image_filepath}:$.Hello", "+Q"])
        assert result.exit_code != 0
        # Handled by the boundary — not an uncaught exception dumping a traceback.
        assert not isinstance(result.exception, ValueError)
        assert "access letter" in result.output.lower(), result.output

    def _attr(self, runner: CliRunner, target: str) -> str:
        # Default (non-TTY) output is TSV: an "Attr\t<value>" row.
        result = runner.invoke(cli, ["stat", target])
        assert result.exit_code == 0, result.output
        row = next(line for line in result.output.splitlines() if line.startswith("Attr"))
        return row.split("\t", 1)[1].strip()

    def test_chmod_plus_adds_a_flag_keeping_the_rest(
        self, runner: CliRunner, adfs_image_filepath: Path
    ) -> None:
        target = f"{adfs_image_filepath}:$.Hello"
        assert runner.invoke(cli, ["chmod", target, "WR/R"]).exit_code == 0
        assert self._attr(runner, target) == "WR/R"
        # +L adds the lock bit without disturbing the existing W, R, public R.
        assert runner.invoke(cli, ["chmod", target, "+L"]).exit_code == 0
        assert self._attr(runner, target) == "LWR/R"

    def test_chmod_minus_removes_a_flag_keeping_the_rest(
        self, runner: CliRunner, adfs_image_filepath: Path
    ) -> None:
        target = f"{adfs_image_filepath}:$.Hello"
        assert runner.invoke(cli, ["chmod", target, "LWR/R"]).exit_code == 0
        assert runner.invoke(cli, ["chmod", target, "-W"]).exit_code == 0
        assert self._attr(runner, target) == "LR/R"

    def test_chmod_combined_incremental_clauses(
        self, runner: CliRunner, adfs_image_filepath: Path
    ) -> None:
        target = f"{adfs_image_filepath}:$.Hello"
        assert runner.invoke(cli, ["chmod", target, "WR/"]).exit_code == 0
        # Add the lock and public read, drop owner write, in one argument.
        assert runner.invoke(cli, ["chmod", target, "+L-W+/R"]).exit_code == 0
        assert self._attr(runner, target) == "LR/R"

    def test_chmod_incremental_bad_flag_is_a_clean_error(
        self, runner: CliRunner, adfs_image_filepath: Path
    ) -> None:
        result = runner.invoke(cli, ["chmod", f"{adfs_image_filepath}:$.Hello", "+L"])
        assert result.exit_code == 0  # +L is valid; sanity that the good path works
        bad = runner.invoke(cli, ["chmod", f"{adfs_image_filepath}:$.Hello", "+Z"])
        assert bad.exit_code != 0
        assert not isinstance(bad.exception, ValueError)
        assert "access letter" in bad.output.lower()

    def test_default_ls_has_no_hex_column(
        self, runner: CliRunner, afs_image_with_access_bytes: Path
    ) -> None:
        """Without the flag the hex column is not added — a
        regression guard so the default ls output stays compact.
        """
        result = runner.invoke(cli, ["ls", f"{afs_image_with_access_bytes}:afs:$"])
        assert result.exit_code == 0, result.output
        # 0x-prefixed bytes must not leak into the default ls output.
        assert "0x0D" not in result.output
        assert "WR/R" in result.output


# ---------------------------------------------------------------------------
# Inspection: tree
# ---------------------------------------------------------------------------


class TestTree:
    def test_tree_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["tree", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert "Hello" in result.output

    def test_tree_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["tree", str(adfs_image_filepath)])
        assert result.exit_code == 0
        assert "Games" in result.output
        assert "Elite" in result.output

    def test_tree_json_preserves_hierarchy(self, runner: CliRunner, adfs_image_tree: Path) -> None:
        """--as json emits a nested document mirroring the tree."""
        import json as _json

        result = runner.invoke(cli, ["tree", "--as", "json", str(adfs_image_tree)])
        assert result.exit_code == 0, result.output
        doc = _json.loads(result.output)
        payload = next(iter(doc["reports"].values()))
        roots = payload["roots"]
        assert len(roots) == 1
        names = _collect_names(roots[0])
        # The tree fixture has $ -> Root1, $ -> Dir -> Inside, $ -> Dir -> Sub -> Deep.
        assert "Root1" in names
        assert "Dir" in names
        assert "Sub" in names
        assert "Deep" in names

    def test_tree_depth_1_shows_top_level_with_ellipsis(
        self, runner: CliRunner, adfs_image_tree: Path
    ) -> None:
        # Fixture: $ -> Root1, $ -> Dir -> Inside, $ -> Dir -> Sub -> Deep.
        result = runner.invoke(cli, ["tree", str(adfs_image_tree), "--depth", "1"])
        assert result.exit_code == 0, result.output
        assert "Root1" in result.output  # top-level entries shown
        assert "Dir" in result.output
        assert "…" in result.output  # Dir's contents elided
        assert "Inside" not in result.output  # second level not shown
        assert "Deep" not in result.output

    def test_tree_depth_2_expands_one_more_level(
        self, runner: CliRunner, adfs_image_tree: Path
    ) -> None:
        result = runner.invoke(cli, ["tree", str(adfs_image_tree), "--depth", "2"])
        assert result.exit_code == 0, result.output
        assert "Inside" in result.output  # second level now shown
        assert "…" in result.output  # Sub's contents (Deep) elided
        assert "Deep" not in result.output  # third level still hidden

    def test_tree_multi_partition_json(
        self,
        runner: CliRunner,
        partitioned_image_with_files: Path,
    ) -> None:
        import json as _json

        result = runner.invoke(
            cli,
            ["tree", "--as", "json", str(partitioned_image_with_files)],
        )
        assert result.exit_code == 0, result.output
        doc = _json.loads(result.output)
        payload = next(iter(doc["reports"].values()))
        # One root (the image filename) with the partitions labelled by
        # their selectors (what a prefix would address) beneath it.
        assert len(payload["roots"]) == 1
        image_root = payload["roots"][0]
        partition_labels = [c["values"]["name"] for c in image_root["children"]]
        assert "adfs" in partition_labels
        assert "afs" in partition_labels


def _collect_names(node: dict) -> list[str]:
    """Flatten a tree-JSON node to a list of every descendant's name."""
    out = [node["values"]["name"]]
    for child in node.get("children", []):
        out.extend(_collect_names(child))
    return out


# ---------------------------------------------------------------------------
# Issue #14 — disc find must reach the AFS partition and emit full paths.
# ---------------------------------------------------------------------------


class TestAcornWildcards:
    """On Acorn images the wildcards are ``*`` and ``#``; ``?`` is an
    ordinary filename character. The CLI defers to the filesystem, so
    ``find`` and ``cp`` agree (they once used different engines).
    """

    @staticmethod
    def _image_with_question_mark(tmp_path: Path) -> Path:
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        image = tmp_path / "q.ssd"
        with DFS.create_file(image, ACORN_DFS_80T_SINGLE_SIDED, title="Q") as dfs:
            (dfs.root / "$.AX").write_bytes(b"x")
            (dfs.root / "$.A?").write_bytes(b"q")  # ? is legal in a DFS name
        return image

    def test_find_question_mark_is_literal(self, runner: CliRunner, tmp_path: Path) -> None:
        image = self._image_with_question_mark(tmp_path)
        out = runner.invoke(cli, ["find", f"{image}:A?"]).output
        # ? matches only the literal A?, not AX (it is not a wildcard).
        assert "$.A?" in out
        assert "AX" not in out

    def test_find_hash_is_the_single_char_wildcard(self, runner: CliRunner, tmp_path: Path) -> None:
        image = self._image_with_question_mark(tmp_path)
        out = runner.invoke(cli, ["find", f"{image}:A#"]).output
        # # matches exactly one character, so both A-and-one-char names.
        assert "$.AX" in out
        assert "$.A?" in out

    def test_cp_question_mark_is_literal(
        self, runner: CliRunner, tmp_path: Path, dfs_empty_filepath: Path
    ) -> None:
        image = self._image_with_question_mark(tmp_path)
        result = runner.invoke(cli, ["cp", f"{image}:$.A?", f"{dfs_empty_filepath}:$.AQ"])
        assert result.exit_code == 0, result.output
        listed = runner.invoke(cli, ["ls", f"{dfs_empty_filepath}:$"]).output
        assert "AQ" in listed  # the single literal file copied, no glob expansion

    def test_no_match_error_names_the_wildcard_syntax(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        result = runner.invoke(cli, ["rm", f"{dfs_image_filepath}:$.NOPE*"])
        assert result.exit_code != 0
        assert "#" in result.output  # the filesystem's wildcards are reported

    def test_matcher_falls_back_to_unix(self) -> None:
        from oaknut.disc.cli import _matcher
        from oaknut.filesystem.wildcards import UNIX_MATCHER

        class Bare:  # a mount that declares no wildcard syntax
            pass

        assert _matcher(Bare()) is UNIX_MATCHER


class TestFindElision:
    """Deep ADFS paths squeezed into terminals too narrow to hold them.

    Every case renders with ``--no-header``: Rich draws the light box
    style on Windows and the heavy one elsewhere, so with a header the
    column-label row opens with the same character as a body row and the
    row counts below would come out one too high on one platform only.
    """

    @staticmethod
    def _deep_image(tmp_path: Path) -> Path:
        """``$.Utilities.Uncrunched.Compressor`` holding two files.

        Four levels down, so the leaf paths are long enough that no
        ordinary terminal can show one whole.
        """
        from oaknut.adfs import ADFS, ADFS_L

        filepath = tmp_path / "deep.adl"
        with ADFS.create_file(filepath, ADFS_L, title="Deep") as adfs:
            (adfs.root / "Utilities").mkdir()
            (adfs.root / "Utilities" / "Uncrunched").mkdir()
            (adfs.root / "Utilities" / "Uncrunched" / "Compressor").mkdir()
            for name in ("Copyfiles2", "Dircopy267"):
                (adfs.root / "Utilities" / "Uncrunched" / "Compressor" / name).write_bytes(b"x")
        return filepath

    @pytest.mark.parametrize("columns", ["18", "24", "30", "40", "200"])
    def test_find_keeps_one_row_per_match(
        self, runner: CliRunner, tmp_path: Path, columns: str
    ) -> None:
        """A match occupies exactly one row at any width."""
        filepath = self._deep_image(tmp_path)
        result = runner.invoke(
            cli,
            ["find", "--as", "display", "--no-header", f"{filepath}:*"],
            env={"COLUMNS": columns},
        )
        assert result.exit_code == 0, result.output
        body_rows = [line for line in result.output.splitlines() if line.lstrip().startswith("│")]
        assert len(body_rows) == 5, result.output  # three directories, two files

    def test_find_elides_the_middle_and_keeps_the_filename(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """The leaf name survives the squeeze; the shared parents give way.

        This is the whole argument for eliding from the middle rather
        than the end: these paths share every character up to the last
        component, so end-elision would render them indistinguishable.
        """
        filepath = self._deep_image(tmp_path)
        result = runner.invoke(
            cli,
            ["find", "--as", "display", "--no-header", f"{filepath}:*"],
            env={"COLUMNS": "30"},
        )
        assert result.exit_code == 0, result.output
        cells = [
            line.split("│")[1].strip()
            for line in result.output.splitlines()
            if line.lstrip().startswith("│")
        ]
        files = [cell for cell in cells if cell.endswith(("Copyfiles2", "Dircopy267"))]
        assert len(files) == 2, cells
        assert all("…" in cell for cell in files), files
        # Both ends survive: the root marker and the distinguishing leaf.
        assert all(cell.startswith("$.") for cell in files), files


class TestFind:
    def test_find_dfs_bare_paths(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        """Single-partition DFS image: output stays unprefixed for
        backward compatibility.
        """
        result = runner.invoke(cli, ["find", f"{dfs_image_filepath}:*"])
        assert result.exit_code == 0, result.output
        assert "$.Hello" in result.output
        assert "$.Data" in result.output
        assert "afs:" not in result.output
        assert "adfs:" not in result.output
        assert "dfs:" not in result.output

    def test_find_adfs_only_bare_paths(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        """Single-partition ADFS image: output stays unprefixed."""
        result = runner.invoke(cli, ["find", f"{adfs_image_filepath}:*"])
        assert result.exit_code == 0, result.output
        assert "$.Hello" in result.output
        assert "afs:" not in result.output
        assert "adfs:" not in result.output

    def test_find_afs_prefix_returns_afs_paths(
        self,
        runner: CliRunner,
        partitioned_image_with_files: Path,
    ) -> None:
        """Explicit ``afs:`` prefix scopes find to the AFS partition
        and returns full paths (currently a regression — AFS paths
        fall back to leaf names only because AFSPath has no ``.path``
        attribute).
        """
        result = runner.invoke(cli, ["find", f"{partitioned_image_with_files}:afs:*"])
        assert result.exit_code == 0, result.output
        assert "afs:$.afsA" in result.output
        assert "afs:$.GAMES.Elite" in result.output
        assert "afs:$.GAMES.Exile" in result.output
        # ADFS partition files must not leak into an afs-scoped search.
        assert "adfsA" not in result.output

    def test_find_adfs_prefix_returns_adfs_paths(
        self,
        runner: CliRunner,
        partitioned_image_with_files: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            ["find", f"{partitioned_image_with_files}:adfs:*"],
        )
        assert result.exit_code == 0, result.output
        assert "adfs:$.adfsA" in result.output
        assert "adfs:$.adfsB" in result.output
        assert "afs:" not in result.output

    def test_find_multi_partition_no_prefix_enumerates_both(
        self,
        runner: CliRunner,
        partitioned_image_with_files: Path,
    ) -> None:
        """With no prefix on a multi-partition image, find enumerates
        every partition and labels each result with its partition.
        """
        result = runner.invoke(cli, ["find", f"{partitioned_image_with_files}:*"])
        assert result.exit_code == 0, result.output
        assert "adfs:$.adfsA" in result.output
        assert "adfs:$.adfsB" in result.output
        assert "afs:$.afsA" in result.output
        assert "afs:$.GAMES.Elite" in result.output

    def test_find_afs_nested_pattern(
        self,
        runner: CliRunner,
        partitioned_image_with_files: Path,
    ) -> None:
        """Nested pattern like ``afs:$.GAMES.*`` must match files
        under ``$.GAMES``.
        """
        result = runner.invoke(
            cli,
            [
                "find",
                f"{partitioned_image_with_files}:afs:$.GAMES.*",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "afs:$.GAMES.Elite" in result.output
        assert "afs:$.GAMES.Exile" in result.output
        # afsA at AFS root must not match $.GAMES.*.
        assert "afsA" not in result.output

    def test_find_output_is_round_trippable(
        self,
        runner: CliRunner,
        partitioned_image_with_files: Path,
    ) -> None:
        """Each line of find output should feed straight back into
        another command that understands the prefix syntax — the
        whole point of emitting prefixed paths on partitioned images.
        """
        result = runner.invoke(cli, ["find", f"{partitioned_image_with_files}:afs:*"])
        assert result.exit_code == 0, result.output
        # Skip header and comment lines; pick the first data line that
        # starts with the partition prefix.
        line = next(ln for ln in result.output.splitlines() if ln.startswith("afs:$.GAMES.Elite"))
        cat = runner.invoke(cli, ["cat", f"{partitioned_image_with_files}:{line.strip()}"])
        assert cat.exit_code == 0, cat.output
        assert b"e" in cat.output_bytes


# ---------------------------------------------------------------------------
# Issue #8 — --as display|tsv|json via asyoulikeit.
# ---------------------------------------------------------------------------


class TestFindAsFormats:
    """disc find emits a TableContent; --as selects the renderer."""

    def test_find_tsv_header_and_rows(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["find", "--as", "tsv", f"{dfs_image_filepath}:*"])
        assert result.exit_code == 0, result.output
        lines = [ln for ln in result.output.splitlines() if ln]
        # TSV header is prefixed with "# " per asyoulikeit convention.
        assert lines[0].startswith("#"), f"header row missing: {lines[0]!r}"
        data_rows = [ln for ln in lines if not ln.startswith("#")]
        assert "$.Hello" in data_rows
        assert "$.Data" in data_rows

    def test_find_json_parses(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        import json as _json

        result = runner.invoke(cli, ["find", "--as", "json", f"{dfs_image_filepath}:*"])
        assert result.exit_code == 0, result.output
        doc = _json.loads(result.output)
        # asyoulikeit JSON top level: {"reports": {name: {..., rows: [...]}}}
        assert "reports" in doc
        report_name, payload = next(iter(doc["reports"].items()))
        paths = [row["path"] for row in payload["rows"]]
        assert "$.Hello" in paths
        assert "$.Data" in paths

    def test_find_display_is_rich_table(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        """display mode produces a bordered Rich table."""
        result = runner.invoke(cli, ["find", "--as", "display", f"{dfs_image_filepath}:*"])
        assert result.exit_code == 0, result.output
        # Rich tables draw box-drawing chars.  Any presence of "│" or "┃"
        # confirms the display renderer ran.
        assert any(ch in result.output for ch in ("│", "┃"))
        assert "$.Hello" in result.output

    def test_find_multi_partition_tsv_prefix(
        self,
        runner: CliRunner,
        partitioned_image_with_files: Path,
    ) -> None:
        """TSV rows carry the partition prefix on a multi-partition
        image so they round-trip into other commands unchanged.
        """
        result = runner.invoke(
            cli,
            [
                "find",
                "--as",
                "tsv",
                f"{partitioned_image_with_files}:*",
            ],
        )
        assert result.exit_code == 0, result.output
        data = [ln for ln in result.output.splitlines() if ln and not ln.startswith("#")]
        assert "adfs:$.adfsA" in data
        assert "afs:$.GAMES.Elite" in data


# ---------------------------------------------------------------------------
# Inspection: stat
# ---------------------------------------------------------------------------


class TestStat:
    def test_stat_disc_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["stat", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert "TestDFS" in result.output
        assert "DFS" in result.output

    def test_stat_disc_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["stat", str(adfs_image_filepath)])
        assert result.exit_code == 0
        assert "TestADFS" in result.output
        assert "ADFS" in result.output

    def test_stat_disc_afs(self, runner: CliRunner, afs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["stat", f"{afs_image_filepath}:afs:"])
        assert result.exit_code == 0
        assert "TestAFS" in result.output

    def test_stat_file(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["stat", "--as", "display", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0
        assert "Hello" in result.output
        # Addresses render as hex for humans.
        assert "0x001900" in result.output
        assert "0x008023" in result.output

    def test_stat_file_machine_addresses_are_integers(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        """JSON gives load/exec as integers and length as a decimal count."""
        import json as _json

        result = runner.invoke(cli, ["stat", "--as", "json", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0, result.output
        file_row = _json.loads(result.output)["reports"]["file"]["rows"][0]
        assert file_row["load"] == 0x1900
        assert file_row["exec"] == 0x8023
        assert isinstance(file_row["length"], int)

    def test_stat_nonexistent(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["stat", f"{dfs_image_filepath}:$.NOPE"])
        assert result.exit_code != 0

    def test_stat_trimmed_dfs_does_not_crash(self, runner: CliRunner, tmp_path: Path) -> None:
        """stat on the trimmed hicomal.ssd shape must not blow up computing
        free space (it used to raise ``capacity must be non-negative`` from a
        negative free count). Regression for stardot p492650.
        """
        trimmed = _trimmed_to_last_byte_ssd(tmp_path)
        result = runner.invoke(cli, ["stat", str(trimmed)])
        assert result.exit_code == 0, result.output
        assert "HICOMAL" in result.output

    def test_stat_trimmed_dfs_geometry_from_catalogue(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """The disc size is taken from the catalogue's declared sector count
        (800 → 200 KiB), not floored from the physical byte length. Free
        space is therefore non-negative.
        """
        from oaknut.disc.mount import resolve_mount

        trimmed = _trimmed_to_last_byte_ssd(tmp_path)
        with resolve_mount(str(trimmed)) as resolved:
            assert resolved.mount.size_bytes() == 800 * 256
            assert resolved.mount.free_bytes() >= 0


# ---------------------------------------------------------------------------
# Issue #7 — disc stat must show a disc-level summary followed by one block
# per filing-system partition, with self-consistent size figures.
# ---------------------------------------------------------------------------


def _stat_block_sizes(runner: CliRunner, outer_filepath: Path) -> dict[str, int]:
    """Map each stat block name to its ``Size`` in bytes, via ``--as json``.

    Size is now a single audience-aware value — friendly units for
    humans, a raw integer byte count for machines — so the self-
    consistency checks read the exact integers out of JSON rather than
    scraping a ``"X bytes (Y sectors)"`` string.
    """
    import json as _json

    result = runner.invoke(cli, ["stat", "--as", "json", str(outer_filepath)])
    assert result.exit_code == 0, result.output
    reports = _json.loads(result.output)["reports"]
    return {
        name: report["rows"][0]["size"]
        for name, report in reports.items()
        if "size" in report["rows"][0]
    }


class TestStatPartitionStructure:
    """Disc-level summary plus one block per partition."""

    def test_dfs_single_block(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        """DFS images emit a single ``DFS`` block — no separate ``Disc``
        envelope, since it would only duplicate the partition's Size.
        """
        result = runner.invoke(cli, ["stat", "--as", "display", str(dfs_image_filepath)])
        assert result.exit_code == 0, result.output
        # Single-partition shape: no "Disc" envelope, no "Partition 1:" prefix.
        assert "Partition 1: DFS" not in result.output
        # The block header is plain "DFS"; the title sits inside.
        assert "DFS" in result.output
        assert "TestDFS" in result.output

    def test_adfs_floppy_single_block(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        """Unpartitioned ADFS images emit a single ``ADFS`` block that
        carries the disc-level geometry too — no separate envelope.
        """
        result = runner.invoke(cli, ["stat", "--as", "display", str(adfs_image_filepath)])
        assert result.exit_code == 0, result.output
        assert "Partition 1: ADFS" not in result.output
        assert "ADFS" in result.output
        assert "TestADFS" in result.output
        # Geometry has been folded into the single block.
        assert "cylinders" in result.output

    def test_adfs_hard_no_afs_single_block(
        self, runner: CliRunner, adfs_hard_no_afs_filepath: Path
    ) -> None:
        """An ADFS hard disc with no AFS tail is still single-partition —
        same single-block shape as an ADFS floppy.
        """
        result = runner.invoke(cli, ["stat", "--as", "display", str(adfs_hard_no_afs_filepath)])
        assert result.exit_code == 0, result.output
        assert "Partition 1" not in result.output
        assert "Partition 2" not in result.output
        # Geometry must still appear (folded into the single block).
        assert "cylinders" in result.output

    def test_adfs_hard_with_afs_two_partitions(
        self, runner: CliRunner, adfs_hard_with_afs_filepath: Path
    ) -> None:
        result = runner.invoke(
            cli,
            ["stat", "--as", "display", str(adfs_hard_with_afs_filepath)],
        )
        assert result.exit_code == 0, result.output
        assert "Partition 1: ADFS" in result.output
        assert "Partition 2: AFS" in result.output
        # Disc-level geometry is a 296-cylinder SCSI hard disc.
        assert "296 cylinders" in result.output
        assert "Split" in result.output  # ADFS title
        assert "TwinFS" in result.output  # AFS disc name

    def test_adfs_hard_with_afs_partitions_sum_to_disc(
        self, runner: CliRunner, adfs_hard_with_afs_filepath: Path
    ) -> None:
        """ADFS partition size + AFS partition size must equal the disc
        size.  Detects the original symptom — a partition size that bears
        no relation to the physical disc (issue #7).
        """
        sizes = _stat_block_sizes(runner, adfs_hard_with_afs_filepath)
        # One Size per block: disc, then each partition.
        assert set(sizes) == {"disc", "partition_1", "partition_2"}, sizes
        assert all(isinstance(v, int) for v in sizes.values()), sizes
        assert sizes["partition_1"] + sizes["partition_2"] == sizes["disc"], sizes

    def test_adfs_hard_with_afs_omits_user_list(
        self, runner: CliRunner, adfs_hard_with_afs_filepath: Path
    ) -> None:
        """The disc summary is a whole-disc overview; an AFS user
        list belongs in ``disc afs-users``, not here.
        """
        result = runner.invoke(cli, ["stat", str(adfs_hard_with_afs_filepath)])
        assert result.exit_code == 0, result.output
        assert "holmes" not in result.output
        assert "Welcome" not in result.output

    def test_afs_prefix_stays_afs_scoped(
        self, runner: CliRunner, adfs_hard_with_afs_filepath: Path
    ) -> None:
        """``disc stat image.dat afs:`` scopes to the AFS partition —
        the ``afs:`` prefix explicitly asks for the AFS view, so the
        disc-level + multi-partition layout does not apply.
        """
        result = runner.invoke(cli, ["stat", f"{adfs_hard_with_afs_filepath}:afs:"])
        assert result.exit_code == 0, result.output
        # AFS-scoped view: disc name and AFS-specific fields, no
        # Partition N headings.
        assert "TwinFS" in result.output
        assert "Partition 1" not in result.output
        assert "Partition 2" not in result.output


# ---------------------------------------------------------------------------
# Inspection: cat
# ---------------------------------------------------------------------------


class TestCat:
    def test_cat_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0
        assert b"Hello world" in result.output_bytes

    def test_cat_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["cat", f"{adfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0
        assert b"Hello ADFS" in result.output_bytes

    def test_cat_afs(self, runner: CliRunner, afs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["cat", f"{afs_image_filepath}:afs:$.Greeting"])
        assert result.exit_code == 0
        assert b"Hello AFS" in result.output_bytes

    def test_cat_directory_errors(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["cat", f"{adfs_image_filepath}:$.Games"])
        assert result.exit_code != 0
        assert "directory" in result.output

    def test_cat_nonexistent(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.NOPE"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_type_alias(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        # *TYPE now maps to ``disc type`` (the text-aware command); the
        # bytes still appear because Hello has no line endings to translate.
        result = runner.invoke(cli, ["*type", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0
        assert b"Hello world" in result.output_bytes


# ---------------------------------------------------------------------------
# Display: type (text dump with line-ending translation)
# ---------------------------------------------------------------------------


@pytest.fixture
def adfs_with_acorn_text(tmp_path: Path) -> Path:
    """ADFS-L image carrying an Acorn-style text file with CR line endings.

    Mirrors the shape of a typical ``!BOOT``: lines terminated by ``\\r``
    only, with a trailing ``\\r`` after the last line.  Plus a couple
    of mixed-ending fixtures so we can exercise the regex normalisation.
    """
    from oaknut.adfs import ADFS, ADFS_L

    filepath = tmp_path / "text.adl"
    with ADFS.create_file(filepath, ADFS_L, title="TXT") as adfs:
        (adfs.root / "BOOT").write_bytes(b'*DIR $\r*LIB $.LIBRARY\rCHAIN"!MENU"\r')
        (adfs.root / "MIXED").write_bytes(b"acorn-line\rdos-line\r\nunix-line\nfinal\r")
        (adfs.root / "EMPTY").write_bytes(b"")
        (adfs.root / "Games").mkdir()
    return filepath


class TestType:
    """``disc type`` writes a file to stdout with line-ending translation.

    The default ``--line-endings host`` resolves to ``\\n`` on macOS/Linux,
    so the raw Acorn ``\\r`` terminators don't get the file overwritten
    by carriage returns on a Unix terminal.
    """

    def test_default_translates_cr_to_host_eol(
        self, runner: CliRunner, adfs_with_acorn_text: Path
    ) -> None:
        result = runner.invoke(cli, ["type", f"{adfs_with_acorn_text}:$.BOOT"])
        assert result.exit_code == 0, result.output
        # Every Acorn \r becomes the host's line separator: \n on
        # macOS/Linux, \r\n on Windows. Build the expected payload
        # from os.linesep so the test rides whatever platform CI is
        # running on.
        eol = os.linesep.encode()
        assert result.output_bytes == (
            b"*DIR $" + eol + b"*LIB $.LIBRARY" + eol + b'CHAIN"!MENU"' + eol
        )

    def test_lf_forces_lf(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        result = runner.invoke(
            cli,
            ["type", "--line-endings", "lf", f"{adfs_with_acorn_text}:$.MIXED"],
        )
        assert result.exit_code == 0
        # Mixed input: \r, \r\n, \n -> all become \n.
        assert result.output_bytes == b"acorn-line\ndos-line\nunix-line\nfinal\n"

    def test_crlf_forces_crlf(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        result = runner.invoke(
            cli,
            ["type", "--line-endings", "crlf", f"{adfs_with_acorn_text}:$.MIXED"],
        )
        assert result.exit_code == 0
        # Crucially: \r\n in the input must NOT be doubled to \r\r\n.
        assert result.output_bytes == (b"acorn-line\r\ndos-line\r\nunix-line\r\nfinal\r\n")

    def test_cr_forces_cr(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        result = runner.invoke(
            cli,
            ["type", "--line-endings", "cr", f"{adfs_with_acorn_text}:$.MIXED"],
        )
        assert result.exit_code == 0
        assert result.output_bytes == b"acorn-line\rdos-line\runix-line\rfinal\r"

    def test_keep_emits_raw_bytes(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        result = runner.invoke(
            cli,
            ["type", "--line-endings", "keep", f"{adfs_with_acorn_text}:$.MIXED"],
        )
        assert result.exit_code == 0
        # Identical to the on-disc bytes — equivalent to ``disc cat``.
        assert result.output_bytes == (b"acorn-line\rdos-line\r\nunix-line\nfinal\r")

    def test_short_option(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        result = runner.invoke(cli, ["type", "-l", "lf", f"{adfs_with_acorn_text}:$.BOOT"])
        assert result.exit_code == 0
        assert result.output_bytes == (b'*DIR $\n*LIB $.LIBRARY\nCHAIN"!MENU"\n')

    def test_empty_file(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        result = runner.invoke(cli, ["type", f"{adfs_with_acorn_text}:$.EMPTY"])
        assert result.exit_code == 0
        assert result.output_bytes == b""

    def test_directory_errors(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        result = runner.invoke(cli, ["type", f"{adfs_with_acorn_text}:$.Games"])
        assert result.exit_code != 0
        assert "directory" in result.output

    def test_path_not_found(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        result = runner.invoke(cli, ["type", f"{adfs_with_acorn_text}:$.MISSING"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_invalid_line_endings_choice(
        self, runner: CliRunner, adfs_with_acorn_text: Path
    ) -> None:
        result = runner.invoke(
            cli,
            ["type", "-l", "yolo", f"{adfs_with_acorn_text}:$.BOOT"],
        )
        assert result.exit_code != 0
        # Click shows the valid choices in the error.
        assert "host" in result.output

    def test_star_alias_routes_to_type(self, runner: CliRunner, adfs_with_acorn_text: Path) -> None:
        """*TYPE now invokes the text-aware command rather than raw cat,
        so Acorn line endings get translated by default."""
        result = runner.invoke(cli, ["*TYPE", f"{adfs_with_acorn_text}:$.BOOT"])
        assert result.exit_code == 0
        # Translation happened iff the host EOL sequence appears in
        # the output. The exact form (LF vs CRLF) is host-dependent
        # and exhaustively covered by the explicit --line-endings tests.
        assert os.linesep.encode() in result.output_bytes


class TestTranslateLineEndings:
    """Pure unit tests for the line-ending normalisation helper."""

    def test_cr_to_lf(self) -> None:
        from oaknut.disc.cli import _translate_line_endings

        assert _translate_line_endings(b"a\rb\rc\r", "lf") == b"a\nb\nc\n"

    def test_crlf_collapsed_not_doubled(self) -> None:
        """``\\r\\n`` in the input must match as one token, not two."""
        from oaknut.disc.cli import _translate_line_endings

        # If the regex matched \r and \n separately, we'd see \n\n here.
        assert _translate_line_endings(b"a\r\nb", "lf") == b"a\nb"

    def test_lf_to_crlf(self) -> None:
        from oaknut.disc.cli import _translate_line_endings

        assert _translate_line_endings(b"a\nb\n", "crlf") == b"a\r\nb\r\n"

    def test_keep_is_identity(self) -> None:
        from oaknut.disc.cli import _translate_line_endings

        raw = b"a\rb\r\nc\nd"
        assert (
            _translate_line_endings(raw, "keep") is raw
            or _translate_line_endings(raw, "keep") == raw
        )

    def test_host_resolves_to_os_default(self) -> None:
        """``host`` mode picks LF on POSIX, CRLF on Windows."""
        from oaknut.disc.cli import _translate_line_endings

        result = _translate_line_endings(b"a\rb", "host")
        if os.name == "nt":
            assert result == b"a\r\nb"
        else:
            assert result == b"a\nb"

    def test_empty_bytes(self) -> None:
        from oaknut.disc.cli import _translate_line_endings

        for mode in ("host", "lf", "crlf", "cr", "keep"):
            assert _translate_line_endings(b"", mode) == b""


# ---------------------------------------------------------------------------
# Inspection: validate
# ---------------------------------------------------------------------------


class TestTitleCapability:
    """The title capability matrix: disc titles work everywhere; directory
    titles are ADFS-only. EX_DATAERR (65) is the failure code."""

    # --- Disc-level titles: supported on all three filesystems ---

    def test_disc_title_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        set_result = runner.invoke(cli, ["title", str(dfs_image_filepath), "NewName"])
        assert set_result.exit_code == 0
        read_result = runner.invoke(cli, ["title", str(dfs_image_filepath)])
        assert read_result.exit_code == 0
        assert "NewName" in read_result.output

    def test_disc_title_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        set_result = runner.invoke(cli, ["title", str(adfs_image_filepath), "NewName"])
        assert set_result.exit_code == 0
        read_result = runner.invoke(cli, ["title", str(adfs_image_filepath)])
        assert read_result.exit_code == 0
        assert "NewName" in read_result.output

    def test_disc_title_afs(self, runner: CliRunner, partitioned_image_with_files: Path) -> None:
        # A hard-disc AFS partition is writable (an interleaved floppy
        # would refuse the write earlier).
        spec = f"{partitioned_image_with_files}:afs:"
        set_result = runner.invoke(cli, ["title", spec, "AfsRenamed"])
        assert set_result.exit_code == 0
        read_result = runner.invoke(cli, ["title", spec])
        assert read_result.exit_code == 0
        assert "AfsRenamed" in read_result.output

    # --- Directory titles: ADFS only ---

    def test_directory_title_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        runner.invoke(cli, ["mkdir", f"{adfs_image_filepath}:$.Games"])
        set_result = runner.invoke(
            cli, ["title", f"{adfs_image_filepath}:$.Games", "Game Collection"]
        )
        assert set_result.exit_code == 0
        read_result = runner.invoke(cli, ["title", f"{adfs_image_filepath}:$.Games"])
        assert read_result.exit_code == 0
        assert "Game Collection" in read_result.output

    def test_directory_title_dfs_rejected(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        result = runner.invoke(cli, ["title", f"{dfs_image_filepath}:$", "Nope"])
        assert result.exit_code == 65
        assert "title" in result.output.lower()

    def test_directory_title_afs_rejected(
        self, runner: CliRunner, partitioned_image_with_files: Path
    ) -> None:
        # A hard-disc AFS partition (writable) so the error is purely
        # about the title capability. $.GAMES exists in the fixture.
        result = runner.invoke(
            cli, ["title", f"{partitioned_image_with_files}:afs:$.GAMES", "Nope"]
        )
        assert result.exit_code == 65
        assert "title" in result.output.lower()

    # --- mkdir --title ---

    def test_mkdir_title_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(
            cli, ["mkdir", f"{adfs_image_filepath}:$.Docs", "--title", "Documents"]
        )
        assert result.exit_code == 0
        read_result = runner.invoke(cli, ["title", f"{adfs_image_filepath}:$.Docs"])
        assert "Documents" in read_result.output

    def test_mkdir_title_afs_rejected_without_orphan(
        self, runner: CliRunner, partitioned_image_with_files: Path
    ) -> None:
        # A hard-disc AFS partition (writable, unlike an interleaved
        # floppy), so the title rejection is what fires, not a write guard.
        result = runner.invoke(
            cli, ["mkdir", f"{partitioned_image_with_files}:afs:$.Lib", "--title", "Nope"]
        )
        assert result.exit_code == 65
        assert "title" in result.output.lower()
        # The directory must not have been created (atomic failure).
        listing = runner.invoke(cli, ["ls", f"{partitioned_image_with_files}:afs:$"])
        assert "Lib" not in listing.output


class TestValidate:
    def test_validate_clean_adfs_is_silent(
        self, runner: CliRunner, adfs_image_filepath: Path
    ) -> None:
        """A clean ADFS image: no output, exit 0 (silence is golden)."""
        result = runner.invoke(cli, ["validate", str(adfs_image_filepath)])
        assert result.exit_code == 0
        assert result.output == ""

    def test_validate_clean_dfs_is_silent(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        """DFS validation actually runs (was previously a stub); a clean image is silent."""
        result = runner.invoke(cli, ["validate", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert result.output == ""

    def test_validate_damaged_dfs_reports_errors(self, runner: CliRunner, tmp_path: Path) -> None:
        """A DFS image with two files at the same sector triggers an overlap report.

        Built by hand because the public API would refuse to create the
        overlap; we want a deliberately-broken catalogue.
        """
        buffer = bytearray(102400)
        buffer[0:8] = b"BROKEN  "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 16  # 2 files
        buffer[262] = 0x00
        buffer[263] = 200
        # File 1: $.A at sector 2, 100 bytes
        buffer[8:15] = b"A      "
        buffer[15] = ord("$")
        buffer[256 + 8 : 256 + 16] = bytes([0, 0, 0, 0, 100, 0, 0, 2])
        # File 2: $.B at sector 2 (overlaps A)
        buffer[16:23] = b"B      "
        buffer[23] = ord("$")
        buffer[256 + 16 : 256 + 24] = bytes([0, 0, 0, 0, 100, 0, 0, 2])

        bad = tmp_path / "bad.ssd"
        bad.write_bytes(bytes(buffer))

        result = runner.invoke(cli, ["validate", str(bad)])
        # sysexits.h EX_DATAERR
        assert result.exit_code == 65
        # Each problem reported on stderr with the Error: prefix
        assert "Error:" in result.output
        assert "Sector 2" in result.output
        # Summary line
        assert "1 error" in result.output or "error(s) found" in result.output.lower()

    def test_validate_trimmed_dfs_is_silent(self, runner: CliRunner, tmp_path: Path) -> None:
        """An image trimmed to the last file's last byte (the stardot
        hicomal.ssd shape) is well-formed against its declared geometry, so
        validation is silent — it must not read a bogus sector count from
        the physical file length. Regression for stardot p492650.
        """
        trimmed = _trimmed_to_last_byte_ssd(tmp_path)
        result = runner.invoke(cli, ["validate", str(trimmed)])
        assert result.exit_code == 0, result.output
        assert result.output == ""

    def test_validate_damaged_dfs_summary_uses_singular_for_one_error(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """One error → ``1 error found`` (singular). Many → ``N errors found``."""
        buffer = bytearray(102400)
        buffer[0:8] = b"BROKEN  "
        buffer[256:260] = b"    "
        buffer[260] = 0
        buffer[261] = 8  # 1 file
        buffer[262] = 0x01  # 400 sectors, the whole 40-track surface, so the
        buffer[263] = 0x90  # sector count is sound and the overflow is the one error
        buffer[8:15] = b"A      "
        buffer[15] = ord("$")
        # Single file claimed at sector 390 with length 5120 bytes (20 sectors).
        # end_sector = 390 + 20 = 410, but the 40T surface holds 400 sectors,
        # so the file overflows by 10. Encoding: length-low in bytes 4-5;
        # start_sector high bits in 0x03 of byte 6; start_sector low in byte 7.
        # 390 = 0x186 → low = 0x86, high = 0x01.
        buffer[256 + 8 : 256 + 16] = bytes([0, 0, 0, 0, 0x00, 0x14, 0x01, 0x86])

        bad = tmp_path / "bad.ssd"
        bad.write_bytes(bytes(buffer))

        result = runner.invoke(cli, ["validate", str(bad)])
        assert result.exit_code == 65
        assert "1 error found" in result.output


# ---------------------------------------------------------------------------
# File I/O: get
# ---------------------------------------------------------------------------


class TestGet:
    def test_get_to_file(self, runner: CliRunner, dfs_image_filepath: Path, tmp_path: Path) -> None:
        out = tmp_path / "hello.bin"
        result = runner.invoke(
            cli,
            [
                "get",
                f"{dfs_image_filepath}:$.Hello",
                str(out),
            ],
        )
        assert result.exit_code == 0
        assert out.read_bytes() == b"Hello world"

    def test_get_to_stdout(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "get",
                f"{dfs_image_filepath}:$.Hello",
                "-",
            ],
        )
        assert result.exit_code == 0
        assert b"Hello world" in result.output_bytes


# ---------------------------------------------------------------------------
# File I/O: put
# ---------------------------------------------------------------------------


class TestPut:
    def test_put_dfs(self, runner: CliRunner, dfs_image_filepath: Path, tmp_path: Path) -> None:
        src = tmp_path / "payload.bin"
        src.write_bytes(b"new file data")
        result = runner.invoke(
            cli,
            [
                "put",
                f"{dfs_image_filepath}:$.NewFile",
                str(src),
            ],
        )
        assert result.exit_code == 0

        # Verify the file was written.
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.NewFile"])
        assert result.exit_code == 0
        assert b"new file data" in result.output_bytes

    def test_put_adfs(self, runner: CliRunner, adfs_image_filepath: Path, tmp_path: Path) -> None:
        src = tmp_path / "payload.bin"
        src.write_bytes(b"adfs payload")
        result = runner.invoke(
            cli,
            [
                "put",
                f"{adfs_image_filepath}:$.NewFile",
                str(src),
            ],
        )
        assert result.exit_code == 0

        result = runner.invoke(cli, ["cat", f"{adfs_image_filepath}:$.NewFile"])
        assert result.exit_code == 0
        assert b"adfs payload" in result.output_bytes

    def test_put_reads_stdin_when_piped_without_dash(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        # Omitting HOST_PATH while stdin is piped reads the bytes from
        # stdin, so `... | disc put img:$.F` needs no trailing `-`.
        result = runner.invoke(
            cli,
            ["put", f"{dfs_image_filepath}:$.Piped"],
            input=b"piped bytes",
        )
        assert result.exit_code == 0

        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.Piped"])
        assert result.exit_code == 0
        assert b"piped bytes" in result.output_bytes

    def test_put_no_host_path_interactive_errors(
        self, runner: CliRunner, dfs_image_filepath: Path, monkeypatch
    ) -> None:
        # With no HOST_PATH and stdin attached to a terminal, there is
        # nothing to read; error clearly rather than hang on stdin.
        monkeypatch.setattr("oaknut.disc.cli._stdin_is_interactive", lambda: True)
        result = runner.invoke(cli, ["put", f"{dfs_image_filepath}:$.Nope"])
        assert result.exit_code != 0
        assert "HOST_PATH" in result.output

    def test_put_invalid_load_address_clean_error(
        self, runner: CliRunner, dfs_image_filepath: Path, tmp_path: Path
    ) -> None:
        src = tmp_path / "payload.bin"
        src.write_bytes(b"data")
        result = runner.invoke(
            cli,
            ["put", f"{dfs_image_filepath}:$.NewFile", str(src), "--load", "&1900"],
        )
        assert result.exit_code == 65
        assert "Traceback" not in result.output


# ---------------------------------------------------------------------------
# Modification: title, opt
# ---------------------------------------------------------------------------


class TestTitle:
    def test_read_title_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["title", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert "TestDFS" in result.output

    def test_set_title_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["title", str(dfs_image_filepath), "NewTitle"])
        assert result.exit_code == 0
        result = runner.invoke(cli, ["title", str(dfs_image_filepath)])
        assert "NewTitle" in result.output

    def test_read_title_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["title", str(adfs_image_filepath)])
        assert result.exit_code == 0
        assert "TestADFS" in result.output


class TestOpt:
    def test_read_opt_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert "OFF" in result.output

    def test_set_opt_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath), "3"])
        assert result.exit_code == 0
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath)])
        assert "EXEC" in result.output

    def test_set_opt_by_name_lowercase(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath), "run"])
        assert result.exit_code == 0
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath)])
        assert "RUN" in result.output

    def test_set_opt_by_name_uppercase(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath), "LOAD"])
        assert result.exit_code == 0
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath)])
        assert "LOAD" in result.output

    def test_set_opt_by_name_mixed_case(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath), "Exec"])
        assert result.exit_code == 0
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath)])
        assert "EXEC" in result.output

    def test_set_opt_invalid_integer(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath), "5"])
        assert result.exit_code != 0

    def test_set_opt_invalid_name(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["opt", str(dfs_image_filepath), "banana"])
        assert result.exit_code != 0


# ---------------------------------------------------------------------------
# Modification: rm, lock, unlock
# ---------------------------------------------------------------------------


class TestRm:
    def test_rm_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["rm", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code != 0

    def test_rm_nonexistent_no_force(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["rm", f"{dfs_image_filepath}:$.NOPE"])
        assert result.exit_code != 0

    def test_rm_nonexistent_force(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["rm", "-f", f"{dfs_image_filepath}:$.NOPE"])
        assert result.exit_code == 0

    def test_rm_dry_run(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["rm", "--dry-run", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0
        assert "would remove" in result.output
        # File should still exist.
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0


class TestLockUnlock:
    def test_lock_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["lock", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0

    def test_unlock_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        # Lock then unlock.
        runner.invoke(cli, ["lock", f"{dfs_image_filepath}:$.Hello"])
        result = runner.invoke(cli, ["unlock", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Modification: mv, cp
# ---------------------------------------------------------------------------


class TestMv:
    def test_mv_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "mv",
                f"{dfs_image_filepath}:$.Hello",
                f"{dfs_image_filepath}:$.Greet",
            ],
        )
        assert result.exit_code == 0
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.Greet"])
        assert result.exit_code == 0
        assert b"Hello world" in result.output_bytes


class TestCp:
    def test_cp_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_filepath}:$.Hello",
                f"{dfs_image_filepath}:$.Copy",
            ],
        )
        assert result.exit_code == 0
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.Copy"])
        assert result.exit_code == 0
        assert b"Hello world" in result.output_bytes
        # Original should still exist.
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0

    def test_cp_dfs_to_adfs(
        self,
        runner: CliRunner,
        dfs_image_filepath: Path,
        adfs_image_filepath: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_filepath}:$.HELLO",
                f"{adfs_image_filepath}:$.FromDFS",
            ],
        )
        assert result.exit_code == 0
        # Verify it arrived in the ADFS image.
        result = runner.invoke(cli, ["cat", f"{adfs_image_filepath}:$.FromDFS"])
        assert result.exit_code == 0
        assert b"Hello world" in result.output_bytes

    def test_cp_adfs_to_dfs(
        self,
        runner: CliRunner,
        dfs_image_filepath: Path,
        adfs_image_filepath: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{adfs_image_filepath}:$.Hello",
                f"{dfs_image_filepath}:$.FrmADF",
            ],
        )
        assert result.exit_code == 0
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.FrmADF"])
        assert result.exit_code == 0
        assert b"Hello ADFS" in result.output_bytes

    def test_cp_cross_preserves_load_exec(
        self,
        runner: CliRunner,
        dfs_image_filepath: Path,
        adfs_image_filepath: Path,
    ) -> None:
        runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_filepath}:$.HELLO",
                f"{adfs_image_filepath}:$.Copied",
            ],
        )
        result = runner.invoke(cli, ["stat", "--as", "display", f"{adfs_image_filepath}:$.Copied"])
        assert result.exit_code == 0
        # ADFS destination: 32-bit fields shown as eight hex digits.
        assert "0x00001900" in result.output  # load address preserved
        assert "0x00008023" in result.output  # exec address preserved


# ---------------------------------------------------------------------------
# Issue #6 — disc cp globbing and recursive copy.
# ---------------------------------------------------------------------------


class TestCpGlob:
    """Source paths may carry Acorn wildcards (``*``, ``#``) that
    expand to zero or more leaves under a literal parent directory.
    When expanded, the destination must denote a directory.
    """

    def test_glob_star_within_dfs(
        self,
        runner: CliRunner,
        dfs_image_many_files: Path,
        dfs_empty_filepath: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_many_files}:$.*",
                f"{dfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        for name in ("Hello", "Help", "Data"):
            listed = runner.invoke(cli, ["ls", f"{dfs_empty_filepath}:$"])
            assert name in listed.output, f"{name} missing from destination:\n{listed.output}"

    def test_glob_prefix_match_only(
        self,
        runner: CliRunner,
        dfs_image_many_files: Path,
        dfs_empty_filepath: Path,
    ) -> None:
        """``He*`` matches Hello and Help but not Data."""
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_many_files}:$.He*",
                f"{dfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        listed = runner.invoke(cli, ["ls", f"{dfs_empty_filepath}:$"])
        assert "Hello" in listed.output
        assert "Help" in listed.output
        assert "Data" not in listed.output

    def test_glob_hash_single_char(
        self,
        runner: CliRunner,
        dfs_image_many_files: Path,
        dfs_empty_filepath: Path,
    ) -> None:
        """Acorn ``#`` wildcard matches exactly one character."""
        # "Hel#" should match Help but not Hello.
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_many_files}:$.Hel#",
                f"{dfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        listed = runner.invoke(cli, ["ls", f"{dfs_empty_filepath}:$"])
        assert "Help" in listed.output
        assert "Hello" not in listed.output

    def test_glob_no_matches_errors(
        self,
        runner: CliRunner,
        dfs_image_many_files: Path,
        dfs_empty_filepath: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_many_files}:$.Xyz*",
                f"{dfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code != 0
        assert "no match" in result.output.lower() or "match" in result.output.lower()

    def test_glob_dst_must_be_directory(
        self,
        runner: CliRunner,
        dfs_image_many_files: Path,
        dfs_empty_filepath: Path,
    ) -> None:
        """When the glob expands to multiple files, the destination
        cannot be a single leaf path.
        """
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_many_files}:$.*",
                f"{dfs_empty_filepath}:$.Single",
            ],
        )
        assert result.exit_code != 0
        assert "directory" in result.output.lower()

    def test_glob_dfs_to_adfs(
        self,
        runner: CliRunner,
        dfs_image_many_files: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        """Glob crosses filing systems — DFS ``G.*`` lands under an
        ADFS subdirectory.
        """
        # Precreate destination directory.
        runner.invoke(cli, ["mkdir", f"{adfs_empty_filepath}:$.GBucket"])
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_many_files}:G.*",
                f"{adfs_empty_filepath}:$.GBucket/",
            ],
        )
        assert result.exit_code == 0, result.output
        listed = runner.invoke(cli, ["ls", f"{adfs_empty_filepath}:$.GBucket"])
        assert "FOO" in listed.output
        assert "BAR" in listed.output

    def test_glob_preserves_load_exec(
        self,
        runner: CliRunner,
        dfs_image_many_files: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        """Per-file load/exec addresses must survive glob copy."""
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{dfs_image_many_files}:$.Hello",
                f"{adfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        stat = runner.invoke(cli, ["stat", "--as", "display", f"{adfs_empty_filepath}:$.Hello"])
        assert "0x00001900" in stat.output  # load address (ADFS: eight hex digits)


class TestCpStorageOrder:
    """A multi-file copy reproduces the source's on-disc order.

    A real DFS stores its catalogue highest-sector-first, so following
    catalogue order during a copy lays the files back lowest-sector-first
    and reverses the physical layout — the boot files a user put in low
    sectors end up in high ones, slow to load on a seeking drive. The
    copy must honour the source's storage order instead.
    """

    @staticmethod
    def _physical_order(filepath: Path) -> list[str]:
        """File names in ascending start-sector (physical lay-down) order."""
        from oaknut.dfs import DFS

        with DFS.from_file(filepath) as dfs:
            placed = [(p.stat().start_sector, p.name) for p in dfs.path("$").iterdir()]
        return [name for _, name in sorted(placed)]

    def test_multi_file_copy_preserves_on_disc_order(
        self, runner: CliRunner, tmp_path: Path, dfs_empty_filepath: Path
    ) -> None:
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        source = tmp_path / "ordered.ssd"
        with DFS.create_file(source, ACORN_DFS_80T_SINGLE_SIDED, title="Ordered") as dfs:
            # Written low-sector first; on a real disc these load fastest.
            (dfs.root / "$.BOOT").write_bytes(b"b" * 400)
            (dfs.root / "$.LOADER").write_bytes(b"l" * 400)
            (dfs.root / "$.GAME").write_bytes(b"g" * 400)
        assert self._physical_order(source) == ["BOOT", "LOADER", "GAME"]

        # Precondition: the catalogue is stored highest-sector-first (as a
        # real DFS does), so enumeration order is the reverse of physical
        # order — exactly the situation that a naive copy reverses.
        with DFS.from_file(source) as dfs:
            assert [p.name for p in dfs.path("$").iterdir()] == ["GAME", "LOADER", "BOOT"]

        result = runner.invoke(cli, ["cp", f"{source}:$.*", f"{dfs_empty_filepath}:$/"])
        assert result.exit_code == 0, result.output

        # The destination's physical order matches the source's, rather
        # than being reversed by following catalogue order.
        assert self._physical_order(dfs_empty_filepath) == ["BOOT", "LOADER", "GAME"]

    @staticmethod
    def _global_physical_order(filepath: Path) -> list[str]:
        """Every file's path in ascending start-sector order, across all
        directory letters — the disc's true storage order."""
        from oaknut.dfs import DFS

        with DFS.from_file(filepath) as dfs:
            placed = [(f.start_sector, f.path) for f in dfs.files]
        return [path for _, path in sorted(placed)]

    def test_recursive_copy_preserves_order_across_directories(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        # Storage order is global across the whole disc, not per directory:
        # a recursive copy of a multi-directory disc must lay the files down
        # in their original sector order, not grouped (or reversed) by
        # directory letter. Regression for the v12.5.2 report.
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        source = tmp_path / "multi.ssd"
        with DFS.create_file(source, ACORN_DFS_80T_SINGLE_SIDED, title="Multi") as dfs:
            (dfs.root / "$.!BOOT").write_bytes(b"b" * 100)  # sector 2
            (dfs.root / "$.README").write_bytes(b"r" * 100)  # sector 3
            (dfs.root / "D.MOA").write_bytes(b"m" * 100)  # sector 4
            (dfs.root / "E.MAX").write_bytes(b"x" * 100)  # sector 5
            (dfs.root / "M.MUSIC1").write_bytes(b"u" * 100)  # sector 6
        source_order = ["$.!BOOT", "$.README", "D.MOA", "E.MAX", "M.MUSIC1"]
        assert self._global_physical_order(source) == source_order

        dst = tmp_path / "out.ssd"
        runner.invoke(cli, ["create", str(dst), "--title", "OUT"])
        result = runner.invoke(cli, ["cp", "-r", f"{source}:*", str(dst)])
        assert result.exit_code == 0, result.output

        assert self._global_physical_order(dst) == source_order

    @staticmethod
    def _cli_storage_order(runner: CliRunner, spec: str) -> list[str]:
        out = runner.invoke(cli, ["storage-order", spec]).output
        return [
            line.split("\t")[0].strip()
            for line in out.splitlines()
            if line.strip() and not line.startswith("#")
        ]

    def test_moxon_dsd_build_preserves_each_drive(self, runner: CliRunner, tmp_path: Path) -> None:
        """Mark Moxon's report (stardot p485425): assembling a DSD from two
        SSDs must preserve each source's storage order on its drive — drive
        0 as well as drive 2.
        """
        from tests.fixtures import REFERENCE_IMAGES_DIRPATH

        corpus = REFERENCE_IMAGES_DIRPATH / "storage-order"
        drive0 = corpus / "drive-0.ssd"
        drive2 = corpus / "drive-2.ssd"

        combined = tmp_path / "combined.dsd"
        assert runner.invoke(cli, ["create", str(combined)]).exit_code == 0
        assert runner.invoke(cli, ["cp", "-r", f"{drive0}:*", f"{combined}::0."]).exit_code == 0
        assert runner.invoke(cli, ["cp", "-r", f"{drive2}:*", f"{combined}::2."]).exit_code == 0

        # Each drive of the combined DSD matches its source SSD, file for file.
        assert self._cli_storage_order(runner, f"{combined}::0") == self._cli_storage_order(
            runner, str(drive0)
        )
        assert self._cli_storage_order(runner, f"{combined}::2.") == self._cli_storage_order(
            runner, str(drive2)
        )


class TestStorageOrderCommand:
    """``disc storage-order`` lists a partition's files in physical order,
    and errors on a filesystem with no defined storage order.
    """

    def test_lists_files_in_physical_order(self, runner: CliRunner, tmp_path: Path) -> None:
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        image = tmp_path / "d.ssd"
        with DFS.create_file(image, ACORN_DFS_80T_SINGLE_SIDED, title="D") as dfs:
            (dfs.root / "$.BOOT").write_bytes(b"b" * 100)  # lowest sectors
            (dfs.root / "$.LOADER").write_bytes(b"l" * 200)
            (dfs.root / "$.GAME").write_bytes(b"g" * 9000)  # highest sectors

        result = runner.invoke(cli, ["storage-order", str(image)])
        assert result.exit_code == 0, result.output
        out = result.output
        # Physical order, not the catalogue's descending order or alphabetical.
        assert out.index("$.BOOT") < out.index("$.LOADER") < out.index("$.GAME")
        # Size column carries the raw byte count for machine consumers.
        assert "9000" in out

    def test_size_column_is_human_readable_in_display(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        image = tmp_path / "big.ssd"
        with DFS.create_file(image, ACORN_DFS_80T_SINGLE_SIDED, title="BIG") as dfs:
            (dfs.root / "$.BIG").write_bytes(b"g" * 9000)
        out = runner.invoke(cli, ["storage-order", "--as", "display", str(image)]).output
        # The same size renders in friendly IEC units for humans.
        assert "KiB" in out

    def test_errors_on_filesystem_without_storage_order(
        self, runner: CliRunner, adfs_image_filepath: Path
    ) -> None:
        result = runner.invoke(cli, ["storage-order", str(adfs_image_filepath)])
        assert result.exit_code != 0
        assert "storage order" in result.output.lower()


class TestCpRecursive:
    """``-r`` / ``--recursive`` copies a source directory and its
    contents, creating intermediate destination directories as
    needed.
    """

    def test_recursive_copies_tree(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{adfs_image_tree}:$.Dir",
                f"{adfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        # Dir/Inside and Dir/Sub/Deep arrive under $.Dir on the dst.
        cat_inside = runner.invoke(cli, ["cat", f"{adfs_empty_filepath}:$.Dir.Inside"])
        assert cat_inside.exit_code == 0, cat_inside.output
        assert b"inside-data" in cat_inside.output_bytes
        cat_deep = runner.invoke(cli, ["cat", f"{adfs_empty_filepath}:$.Dir.Sub.Deep"])
        assert cat_deep.exit_code == 0, cat_deep.output
        assert b"deep-data" in cat_deep.output_bytes

    def test_recursive_rejects_directory_without_flag(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        """A plain cp on a directory source must error and point at
        the ``-r`` flag.
        """
        result = runner.invoke(
            cli,
            [
                "cp",
                f"{adfs_image_tree}:$.Dir",
                f"{adfs_empty_filepath}:$.DirCopy",
            ],
        )
        assert result.exit_code != 0
        assert "-r" in result.output or "recursive" in result.output.lower()

    def test_recursive_on_file_still_works(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        """``-r`` on a file source is a no-op — it still copies the
        single file.  Matches Unix ``cp -r`` tolerance.
        """
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{adfs_image_tree}:$.Root1",
                f"{adfs_empty_filepath}:$.Solo",
            ],
        )
        assert result.exit_code == 0, result.output
        cat = runner.invoke(cli, ["cat", f"{adfs_empty_filepath}:$.Solo"])
        assert b"root1-data" in cat.output_bytes

    def test_recursive_creates_intermediate_dirs(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        """Recursive copy into a destination parent that doesn't
        exist yet creates it on the way.
        """
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{adfs_image_tree}:$.Dir",
                f"{adfs_empty_filepath}:$.New.Nested/",
            ],
        )
        assert result.exit_code == 0, result.output
        cat = runner.invoke(
            cli,
            ["cat", f"{adfs_empty_filepath}:$.New.Nested.Dir.Sub.Deep"],
        )
        assert cat.exit_code == 0, cat.output
        assert b"deep-data" in cat.output_bytes

    def test_recursive_adfs_to_afs(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
        adfs_hard_with_afs_filepath: Path,
    ) -> None:
        """Recursive copy across filing systems."""
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{adfs_image_tree}:$.Dir",
                f"{adfs_hard_with_afs_filepath}:afs:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        cat = runner.invoke(
            cli,
            ["cat", f"{adfs_hard_with_afs_filepath}:afs:$.Dir.Sub.Deep"],
        )
        assert cat.exit_code == 0, cat.output
        assert b"deep-data" in cat.output_bytes

    def test_recursive_into_dfs_rejects_deeply_nested(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
        dfs_empty_filepath: Path,
    ) -> None:
        """An ADFS tree that can't be flattened to DFS's one-level
        directory model must error rather than truncate.
        """
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{adfs_image_tree}:$.Dir",
                f"{dfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code != 0
        assert (
            "dfs" in result.output.lower()
            or "flat" in result.output.lower()
            or "nest" in result.output.lower()
        )


class TestCpGlobRecursiveCombined:
    """Glob and ``-r`` compose — glob picks sources at the top level,
    each matched directory is recursed into.
    """

    def test_glob_with_recursive(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        runner.invoke(cli, ["mkdir", f"{adfs_empty_filepath}:$.Archive"])
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{adfs_image_tree}:$.*",
                f"{adfs_empty_filepath}:$.Archive/",
            ],
        )
        assert result.exit_code == 0, result.output
        # File at top level.
        cat_root = runner.invoke(cli, ["cat", f"{adfs_empty_filepath}:$.Archive.Root1"])
        assert cat_root.exit_code == 0
        assert b"root1-data" in cat_root.output_bytes
        # Directory recursed.
        cat_deep = runner.invoke(
            cli,
            ["cat", f"{adfs_empty_filepath}:$.Archive.Dir.Sub.Deep"],
        )
        assert cat_deep.exit_code == 0
        assert b"deep-data" in cat_deep.output_bytes


class TestCpDfsAdfsMapping:
    """Path mapping between DFS's flat-with-letter-prefix model and
    ADFS's hierarchical tree.

    Rule: ``D.F`` ↔ ``$.D.F``, with ``$.F`` ↔ ``$.F``.  Copying
    between filing systems applies the mapping so round-trips are
    lossless (see Rob's note on issue #6).
    """

    def test_dfs_dollar_is_transparent_into_adfs(
        self,
        runner: CliRunner,
        dfs_multi_dir_filepath: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        """Files under DFS ``$`` land directly under ADFS ``$`` —
        there must be no spurious ``$`` subdirectory.
        """
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{dfs_multi_dir_filepath}:$",
                f"{adfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        listed = runner.invoke(cli, ["ls", f"{adfs_empty_filepath}:$"])
        assert "HELLO" in listed.output
        assert "DATA" in listed.output
        # No "$" subdirectory spawned.
        assert "$/" not in listed.output

    def test_dfs_letter_dir_becomes_adfs_subdir(
        self,
        runner: CliRunner,
        dfs_multi_dir_filepath: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        """Copying DFS ``A`` into ADFS creates an ``A`` subdirectory."""
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{dfs_multi_dir_filepath}:A",
                f"{adfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        listed = runner.invoke(cli, ["ls", f"{adfs_empty_filepath}:$.A"])
        assert "GAME" in listed.output

    def test_dfs_whole_image_to_adfs(
        self,
        runner: CliRunner,
        dfs_multi_dir_filepath: Path,
        adfs_empty_filepath: Path,
    ) -> None:
        """Recursive copy of the DFS virtual root: ``$`` children go
        to ADFS root, other letter directories become subdirectories.
        """
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{dfs_multi_dir_filepath}:",
                f"{adfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        # $.HELLO, $.DATA at root; A/GAME, G/FOO, G/BAR in subdirs.
        for bare in ("$.HELLO", "$.DATA", "$.A.GAME", "$.G.FOO", "$.G.BAR"):
            stat = runner.invoke(cli, ["stat", f"{adfs_empty_filepath}:{bare}"])
            assert stat.exit_code == 0, f"{bare} missing on destination: {stat.output!r}"

    def test_adfs_one_level_tree_flattens_to_dfs(
        self,
        runner: CliRunner,
        dfs_multi_dir_filepath: Path,
        adfs_empty_filepath: Path,
        dfs_empty_filepath: Path,
    ) -> None:
        """After going DFS → ADFS, coming back: ADFS root files go
        to DFS ``$``; ADFS single-char subdirs become DFS letter
        directories.
        """
        # Round-trip stage 1: DFS → ADFS.
        assert (
            runner.invoke(
                cli,
                [
                    "cp",
                    "-r",
                    f"{dfs_multi_dir_filepath}:",
                    f"{adfs_empty_filepath}:$/",
                ],
            ).exit_code
            == 0
        )

        # Round-trip stage 2: ADFS → DFS.
        result = runner.invoke(
            cli,
            [
                "cp",
                "-r",
                f"{adfs_empty_filepath}:$",
                f"{dfs_empty_filepath}:$/",
            ],
        )
        assert result.exit_code == 0, result.output
        for bare in ("$.HELLO", "$.DATA", "A.GAME", "G.FOO", "G.BAR"):
            stat = runner.invoke(cli, ["stat", f"{dfs_empty_filepath}:{bare}"])
            assert stat.exit_code == 0, f"{bare} missing on DFS destination: {stat.output!r}"

    def test_full_roundtrip_preserves_bytes_and_metadata(
        self,
        runner: CliRunner,
        dfs_multi_dir_filepath: Path,
        adfs_empty_filepath: Path,
        dfs_empty_filepath: Path,
    ) -> None:
        """End-to-end DFS → ADFS → DFS round-trip.  Every source
        file must reappear with identical bytes, load address, exec
        address, and locked bit.
        """
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        # Snapshot the source.
        src_files: dict[str, dict] = {}
        with DFS.from_file(dfs_multi_dir_filepath, ACORN_DFS_80T_SINGLE_SIDED) as dfs:
            for entry in dfs.files:
                p = dfs.path(entry.path)
                st = p.stat()
                src_files[entry.path] = {
                    "bytes": p.read_bytes(),
                    "load": st.load_address,
                    "exec": st.exec_address,
                    "locked": st.locked,
                }

        # Round-trip.
        assert (
            runner.invoke(
                cli,
                [
                    "cp",
                    "-r",
                    f"{dfs_multi_dir_filepath}:",
                    f"{adfs_empty_filepath}:$/",
                ],
            ).exit_code
            == 0
        ), "DFS→ADFS leg failed"
        assert (
            runner.invoke(
                cli,
                [
                    "cp",
                    "-r",
                    f"{adfs_empty_filepath}:$",
                    f"{dfs_empty_filepath}:$/",
                ],
            ).exit_code
            == 0
        ), "ADFS→DFS leg failed"

        # Compare.
        with DFS.from_file(dfs_empty_filepath, ACORN_DFS_80T_SINGLE_SIDED) as dfs:
            dst_files = {entry.path for entry in dfs.files}
            assert dst_files == set(src_files), f"file set differs: {dst_files} vs {set(src_files)}"
            for path_str, expected in src_files.items():
                p = dfs.path(path_str)
                st = p.stat()
                assert p.read_bytes() == expected["bytes"], path_str
                assert st.load_address == expected["load"], (
                    f"{path_str}: load {st.load_address:#x} vs {expected['load']:#x}"
                )
                assert st.exec_address == expected["exec"], path_str
                assert st.locked == expected["locked"], (
                    f"{path_str}: locked {st.locked} vs {expected['locked']}"
                )


# ---------------------------------------------------------------------------
# Modification: mkdir
# ---------------------------------------------------------------------------


class TestChmod:
    def test_chmod_adfs_symbolic(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["chmod", f"{adfs_image_filepath}:$.Hello", "LWR/R"])
        assert result.exit_code == 0
        # Verify the access changed.
        result = runner.invoke(cli, ["stat", f"{adfs_image_filepath}:$.Hello"])
        assert result.exit_code == 0
        assert "L" in result.output

    def test_chmod_adfs_hex(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["chmod", f"{adfs_image_filepath}:$.Hello", "0x0B"])
        assert result.exit_code == 0

    def test_chmod_dfs_lock(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["chmod", f"{dfs_image_filepath}:$.HELLO", "L/"])
        assert result.exit_code == 0

    def test_chmod_star_alias(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["*access", f"{adfs_image_filepath}:$.Hello", "WR/"])
        assert result.exit_code == 0


class TestSetGetLoad:
    def test_set_load_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["set-load", f"{dfs_image_filepath}:$.HELLO", "0xFF00"])
        assert result.exit_code == 0
        result = runner.invoke(
            cli, ["get-load", "--as", "display", f"{dfs_image_filepath}:$.HELLO"]
        )
        assert result.exit_code == 0
        assert "0x00FF00" in result.output

    def test_set_load_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["set-load", f"{adfs_image_filepath}:$.Hello", "0xFFFF1234"])
        assert result.exit_code == 0
        result = runner.invoke(
            cli, ["get-load", "--as", "display", f"{adfs_image_filepath}:$.Hello"]
        )
        assert result.exit_code == 0
        assert "0xFFFF1234" in result.output

    def test_get_load_original(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(
            cli, ["get-load", "--as", "display", f"{dfs_image_filepath}:$.HELLO"]
        )
        assert result.exit_code == 0
        assert "0x001900" in result.output

    def test_get_load_machine_is_integer(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        """A piped get-load gives the raw integer, base-free for consumers."""
        result = runner.invoke(cli, ["get-load", "--as", "tsv", f"{dfs_image_filepath}:$.HELLO"])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == str(0x1900)

    def test_set_load_bare_number_is_decimal(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        """An unprefixed value is decimal: 256 stores as 0x100, not 0x256."""
        result = runner.invoke(cli, ["set-load", f"{dfs_image_filepath}:$.HELLO", "256"])
        assert result.exit_code == 0
        result = runner.invoke(
            cli, ["get-load", "--as", "display", f"{dfs_image_filepath}:$.HELLO"]
        )
        assert "0x000100" in result.output

    def test_set_load_invalid_address_clean_error(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        """A malformed address is a categorised data error, not a traceback."""
        result = runner.invoke(cli, ["set-load", f"{dfs_image_filepath}:$.HELLO", "&1900"])
        assert result.exit_code == 65
        assert "Traceback" not in result.output
        assert "0x" in result.output  # message points at the 0x form


class TestSetGetExec:
    def test_set_exec_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["set-exec", f"{dfs_image_filepath}:$.HELLO", "0xABCD"])
        assert result.exit_code == 0
        result = runner.invoke(
            cli, ["get-exec", "--as", "display", f"{dfs_image_filepath}:$.HELLO"]
        )
        assert result.exit_code == 0
        assert "0x00ABCD" in result.output

    def test_get_exec_original(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(
            cli, ["get-exec", "--as", "display", f"{dfs_image_filepath}:$.HELLO"]
        )
        assert result.exit_code == 0
        assert "0x008023" in result.output

    def test_get_exec_machine_is_integer(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["get-exec", "--as", "tsv", f"{dfs_image_filepath}:$.HELLO"])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == str(0x8023)

    def test_set_exec_invalid_address_clean_error(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        result = runner.invoke(cli, ["set-exec", f"{dfs_image_filepath}:$.HELLO", "notanumber"])
        assert result.exit_code == 65
        assert "Traceback" not in result.output


# ---------------------------------------------------------------------------
# Issue #13 — wildcards, -r, and --dry-run for attribute-mutating commands.
# ---------------------------------------------------------------------------


class TestBulkMutation:
    """chmod, lock, unlock, set-load, set-exec, rm all accept the
    Acorn wildcards and -r / --dry-run flags established by cp in
    10.3.0.  The heavy lifting is shared by a single target-
    enumeration helper so the flag set is uniform.
    """

    def test_chmod_glob_applies_to_every_match(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "chmod",
                f"{adfs_image_tree}:$.Dir.*",
                "LR/R",
            ],
        )
        assert result.exit_code == 0, result.output
        stat_inside = runner.invoke(cli, ["stat", f"{adfs_image_tree}:$.Dir.Inside"])
        assert "LR/R" in stat_inside.output

    def test_chmod_recursive_descends(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "chmod",
                "-r",
                f"{adfs_image_tree}:$.Dir",
                "LR/R",
            ],
        )
        assert result.exit_code == 0, result.output
        # Inside and Sub.Deep should both have the new access.
        for bare in ("$.Dir.Inside", "$.Dir.Sub.Deep"):
            st = runner.invoke(cli, ["stat", f"{adfs_image_tree}:{bare}"])
            assert "LR/R" in st.output, f"{bare} not chmod'd: {st.output}"

    def test_chmod_dry_run_makes_no_change(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        before = runner.invoke(cli, ["stat", f"{adfs_image_tree}:$.Root1"]).output
        result = runner.invoke(
            cli,
            [
                "chmod",
                "--dry-run",
                f"{adfs_image_tree}:$.Root1",
                "LR/R",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "would chmod" in result.output.lower() or "$.Root1" in result.output
        after = runner.invoke(cli, ["stat", f"{adfs_image_tree}:$.Root1"]).output
        assert before == after

    def test_chmod_glob_no_matches_errors(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            ["chmod", f"{adfs_image_tree}:$.Xyz*", "WR/"],
        )
        assert result.exit_code != 0
        assert "no match" in result.output.lower()

    def test_lock_glob(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            ["lock", f"{adfs_image_tree}:$.Dir.*"],
        )
        assert result.exit_code == 0, result.output
        st = runner.invoke(cli, ["stat", f"{adfs_image_tree}:$.Dir.Inside"])
        # Any "L"-bearing attr string indicates the lock took.
        assert "L" in st.output

    def test_unlock_recursive(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        # Lock recursively first.
        assert runner.invoke(cli, ["lock", "-r", f"{adfs_image_tree}:$.Dir"]).exit_code == 0
        # Now unlock recursively.
        result = runner.invoke(cli, ["unlock", "-r", f"{adfs_image_tree}:$.Dir"])
        assert result.exit_code == 0, result.output
        # Deeply nested file should be unlocked.
        st = runner.invoke(cli, ["stat", f"{adfs_image_tree}:$.Dir.Sub.Deep"])
        assert "LR/" not in st.output  # No L in the attr

    def test_set_load_glob_applies_to_files_only(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "set-load",
                "-r",
                f"{adfs_image_tree}:$.Dir",
                "0xCAFE",
            ],
        )
        assert result.exit_code == 0, result.output
        # Every file descendant should have load_address 0xCAFE (ADFS shows
        # the 32-bit field as eight hex digits).
        for bare in ("$.Dir.Inside", "$.Dir.Sub.Deep"):
            st = runner.invoke(cli, ["get-load", "--as", "display", f"{adfs_image_tree}:{bare}"])
            assert "0x0000CAFE" in st.output, f"{bare} not set: {st.output!r}"

    def test_set_exec_glob(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "set-exec",
                f"{adfs_image_tree}:$.Dir.*",
                "0xBEEF",
            ],
        )
        assert result.exit_code == 0, result.output
        st = runner.invoke(cli, ["get-exec", "--as", "display", f"{adfs_image_tree}:$.Dir.Inside"])
        assert "0x0000BEEF" in st.output

    def test_rm_glob(
        self,
        runner: CliRunner,
        dfs_image_many_files: Path,
    ) -> None:
        """``rm '$.He*'`` deletes Hello and Help, leaves Data."""
        result = runner.invoke(cli, ["rm", f"{dfs_image_many_files}:$.He*"])
        assert result.exit_code == 0, result.output
        listing = runner.invoke(cli, ["ls", f"{dfs_image_many_files}:$"])
        assert "Hello" not in listing.output
        assert "Help" not in listing.output
        assert "Data" in listing.output

    def test_rm_recursive_glob(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        """``rm -r '$.Dir'`` empties the Dir subtree."""
        result = runner.invoke(cli, ["rm", "-r", f"{adfs_image_tree}:$.Dir"])
        assert result.exit_code == 0, result.output
        tree = runner.invoke(cli, ["tree", str(adfs_image_tree)])
        assert "Dir" not in tree.output
        assert "Inside" not in tree.output
        assert "Deep" not in tree.output

    def test_dry_run_set_load_makes_no_change(
        self,
        runner: CliRunner,
        adfs_image_tree: Path,
    ) -> None:
        before = runner.invoke(cli, ["get-load", f"{adfs_image_tree}:$.Root1"]).output
        result = runner.invoke(
            cli,
            [
                "set-load",
                "--dry-run",
                f"{adfs_image_tree}:$.Root1",
                "0xDEAD",
            ],
        )
        assert result.exit_code == 0
        assert "would" in result.output.lower() or "$.Root1" in result.output
        after = runner.invoke(cli, ["get-load", f"{adfs_image_tree}:$.Root1"]).output
        assert before == after


class TestMkdir:
    def test_mkdir_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["mkdir", f"{adfs_image_filepath}:$.NewDir"])
        assert result.exit_code == 0

    def test_mkdir_dfs_errors(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["mkdir", f"{dfs_image_filepath}:$.Dir"])
        assert result.exit_code != 0
        # DFS is flat — it does not advertise hierarchical directories.
        assert "not supported for acorn-dfs" in result.output

    def test_mkdir_p_existing(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["mkdir", "-p", f"{adfs_image_filepath}:$.Games"])
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Whole-image: create
# ---------------------------------------------------------------------------


class TestCreate:
    def test_create_ssd_inferred(self, runner: CliRunner, tmp_path: Path) -> None:
        out = tmp_path / "new.ssd"
        result = runner.invoke(cli, ["create", str(out)])
        assert result.exit_code == 0
        assert out.exists()
        # `disc create` is silent on success (Unix convention); the
        # file appearing on disc is the success signal.
        assert result.output == ""
        # .ssd defaults to an 80-track single-sided floppy.
        assert out.stat().st_size == 204800

    def test_create_adfs_l_inferred(self, runner: CliRunner, tmp_path: Path) -> None:
        out = tmp_path / "new.adl"
        result = runner.invoke(cli, ["create", str(out)])
        assert result.exit_code == 0
        assert out.stat().st_size == 655360  # ADFS-L = 80 × 2 × 16 × 256

    def test_create_watford_via_filesystem_override(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        # Watford isn't a default creator; reach it with --filesystem.
        out = tmp_path / "wat.ssd"
        result = runner.invoke(cli, ["create", str(out), "--filesystem", "watford-dfs"])
        assert result.exit_code == 0
        assert out.exists()

    def test_create_adfs_hard_with_capacity_mib(self, runner: CliRunner, tmp_path: Path) -> None:
        out = tmp_path / "new.dat"
        result = runner.invoke(cli, ["create", str(out), "--geometry", "capacity=5MiB"])
        assert result.exit_code == 0
        # 5 MiB = 5,242,880 bytes; image rounds up to whole cylinders.
        assert out.stat().st_size >= 5 * 1024 * 1024

    def test_create_adfs_hard_with_capacity_bare_bytes(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        out = tmp_path / "new.dat"
        result = runner.invoke(cli, ["create", str(out), "--geometry", "capacity=1048576"])
        assert result.exit_code == 0
        assert out.exists()

    def test_create_adfs_hard_explicit_chs(self, runner: CliRunner, tmp_path: Path) -> None:
        out = tmp_path / "chs.dat"
        result = runner.invoke(
            cli, ["create", str(out), "--geometry", "cylinders=100,heads=4,spt=33"]
        )
        assert result.exit_code == 0
        assert out.stat().st_size == 100 * 4 * 33 * 256

    def test_create_hard_writes_dsc_by_default(self, runner: CliRunner, tmp_path: Path) -> None:
        out = tmp_path / "def.dat"
        result = runner.invoke(
            cli, ["create", str(out), "--geometry", "cylinders=50,heads=4,spt=33"]
        )
        assert result.exit_code == 0, result.output
        assert out.with_suffix(".dsc").exists()
        assert not out.with_suffix(".cfg").exists()

    def test_create_hard_sidecar_cfg_only(self, runner: CliRunner, tmp_path: Path) -> None:
        from oaknut.filesystem import geometry_from_cfg

        out = tmp_path / "cfg.dat"
        result = runner.invoke(
            cli,
            ["create", str(out), "--geometry", "cylinders=50,heads=4,spt=33", "--sidecar", "cfg"],
        )
        assert result.exit_code == 0, result.output
        assert out.with_suffix(".cfg").exists()
        assert not out.with_suffix(".dsc").exists()
        geom = geometry_from_cfg(out.with_suffix(".cfg").read_text())
        assert (geom.cylinders, geom.heads, geom.sectors_per_track) == (50, 4, 33)

    def test_create_hard_sidecar_repeatable(self, runner: CliRunner, tmp_path: Path) -> None:
        # --sidecar is repeatable: name each format to emit.
        out = tmp_path / "both.dat"
        result = runner.invoke(
            cli,
            [
                "create",
                str(out),
                "--geometry",
                "cylinders=50,heads=4,spt=33",
                "--sidecar",
                "dsc",
                "--sidecar",
                "cfg",
            ],
        )
        assert result.exit_code == 0, result.output
        assert out.with_suffix(".dsc").exists()
        assert out.with_suffix(".cfg").exists()

    def test_create_floppy_ignores_sidecar(self, runner: CliRunner, tmp_path: Path) -> None:
        # A floppy has no hard-disc geometry sidecar; --sidecar is accepted but inert.
        out = tmp_path / "flop.ssd"
        result = runner.invoke(cli, ["create", str(out), "--sidecar", "dsc", "--sidecar", "cfg"])
        assert result.exit_code == 0, result.output
        assert not out.with_suffix(".cfg").exists()

    def test_create_adfs_hard_requires_geometry(self, runner: CliRunner, tmp_path: Path) -> None:
        # A hard disc is open-ended — no default geometry.
        out = tmp_path / "new.dat"
        result = runner.invoke(cli, ["create", str(out)])
        assert result.exit_code != 0
        assert "geometry" in result.output.lower()
        # Discoverability: point at where the geometries are listed.
        assert "describe-filesystem" in result.output

    def test_create_ambiguous_extension_points_to_describe(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        out = tmp_path / "new.adf"  # ADFS-S or -M? ambiguous
        result = runner.invoke(cli, ["create", str(out)])
        assert result.exit_code != 0
        assert "describe-filesystem adfs" in result.output

    def test_create_bad_geometry_lists_what_is_accepted(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        out = tmp_path / "new.adf"
        result = runner.invoke(cli, ["create", str(out), "--geometry", "bogus"])
        assert result.exit_code != 0
        # Not a cryptic "key=value" complaint — the accepted forms.
        assert "accepts:" in result.output
        assert "presets d, e, e+, f, f+, g, g+, l, m, s" in result.output

    def test_help_is_plain_text_and_points_to_discovery(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["create", "--help"])
        assert result.exit_code == 0
        # RST markup is stripped for the terminal — no stray backticks.
        assert "`" not in result.output
        # Points at both discovery commands.
        assert "list-filesystems" in result.output
        assert "describe-filesystem" in result.output

    def test_create_ssd_40_track_geometry(self, runner: CliRunner, tmp_path: Path) -> None:
        out = tmp_path / "small.ssd"
        result = runner.invoke(cli, ["create", str(out), "--geometry", "40t-ss"])
        assert result.exit_code == 0
        assert out.stat().st_size == 102400  # 40 tracks × 10 sectors × 256 bytes

    def test_create_dsd_40_track_geometry(self, runner: CliRunner, tmp_path: Path) -> None:
        out = tmp_path / "small.dsd"
        result = runner.invoke(cli, ["create", str(out), "--geometry", "40t-ds"])
        assert result.exit_code == 0
        # 40T DSD: 2 sides × 40 tracks × 10 sectors × 256 bytes
        assert out.stat().st_size == 204800

    def test_create_unknown_extension_needs_filesystem(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        out = tmp_path / "mystery.bin"
        result = runner.invoke(cli, ["create", str(out)])
        assert result.exit_code != 0
        assert "--filesystem" in result.output

    def test_create_ads_infers_adfs_s(self, runner: CliRunner, tmp_path: Path) -> None:
        """`.ads` infers ADFS-S (640 sectors) without any options."""
        out = tmp_path / "small.ads"
        result = runner.invoke(cli, ["create", str(out)])
        assert result.exit_code == 0
        assert out.stat().st_size == 163840  # ADFS-S = 640 × 256

    def test_create_adm_infers_adfs_m(self, runner: CliRunner, tmp_path: Path) -> None:
        out = tmp_path / "medium.adm"
        result = runner.invoke(cli, ["create", str(out)])
        assert result.exit_code == 0
        assert out.stat().st_size == 327680  # ADFS-M = 1280 × 256

    def test_create_then_operate_round_trips_for_ads(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """Regression: an extension `disc create` accepts must also be
        recognised by the content-first identification the other commands use."""
        out = tmp_path / "small.ads"
        assert runner.invoke(cli, ["create", str(out)]).exit_code == 0
        result = runner.invoke(cli, ["freemap", str(out)])
        assert result.exit_code == 0
        assert "Traceback" not in result.output

    def test_create_adf_is_ambiguous(self, runner: CliRunner, tmp_path: Path) -> None:
        """`.adf` is ADFS, but S-vs-M is ambiguous, so creating one needs
        an explicit --geometry."""
        out = tmp_path / "amb.adf"
        result = runner.invoke(cli, ["create", str(out)])
        assert result.exit_code != 0
        assert "geometry" in result.output.lower()


# ---------------------------------------------------------------------------
# Whole-image: compact
# ---------------------------------------------------------------------------


class TestFreemap:
    @staticmethod
    def _matrix_cell_count(output: str) -> int:
        """Total sector glyphs across every matrix row in *output*.

        A matrix row is ``<offset> <glyphs>`` where the glyphs are only
        ``.`` (free) and ``█`` (used); counting them is independent of
        the terminal width the rows were wrapped to.
        """
        cells = 0
        for line in output.splitlines():
            parts = line.split(maxsplit=1)
            if len(parts) == 2 and parts[0].isdigit() and parts[1] and set(parts[1]) <= {".", "█"}:
                cells += len(parts[1])
        return cells

    def test_freemap_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["freemap", "--as", "display", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert "Free space" in result.output
        assert "█" in result.output or "." in result.output

    def test_freemap_dfs_matrix_covers_every_sector(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        """80T SSD = 800 sectors; the matrix renders one glyph per sector."""
        result = runner.invoke(cli, ["freemap", "--as", "display", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert self._matrix_cell_count(result.output) == 800

    def test_freemap_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["freemap", "--as", "display", str(adfs_image_filepath)])
        assert result.exit_code == 0
        assert "Free space" in result.output
        assert "Free regions" in result.output

    def test_freemap_adfs_matrix_covers_every_sector(
        self, runner: CliRunner, adfs_image_filepath: Path
    ) -> None:
        """ADFS-L = 80 × 2 × 16 = 2560 sectors, each a cell in the matrix."""
        result = runner.invoke(cli, ["freemap", "--as", "display", str(adfs_image_filepath)])
        assert result.exit_code == 0
        assert self._matrix_cell_count(result.output) == 2560

    def test_freemap_afs(self, runner: CliRunner, afs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["freemap", "--as", "display", f"{afs_image_filepath}:afs:"])
        assert result.exit_code == 0
        assert "Free space" in result.output
        # AFS renders the same sector matrix now — no per-cylinder shading.
        assert "█" in result.output or "." in result.output
        assert "░" not in result.output and "▒" not in result.output

    def test_freemap_dat_without_dsc_is_user_error(self, runner: CliRunner, tmp_path: Path) -> None:
        """An unrecognisable image yields a clean user-facing error, not an
        uncaught ``FileNotFoundError`` traceback."""
        dat_filepath = tmp_path / "orphan.dat"
        dat_filepath.write_bytes(b"\x00" * 4096)

        result = runner.invoke(cli, ["freemap", "--as", "display", str(dat_filepath)])
        assert result.exit_code != 0
        # No raw stdlib traceback should reach the user.
        assert "Traceback" not in result.output
        assert "FileNotFoundError" not in result.output
        # Content-first identification: an unrecognised image is reported
        # as such (rather than a format-specific .dsc hint).
        assert "no installed filesystem recognises" in result.output


class TestCompact:
    def test_compact_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["compact", str(adfs_image_filepath)])
        assert result.exit_code == 0
        assert result.output == ""

    def test_compact_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["compact", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert result.output == ""

    @staticmethod
    def _physical_order(filepath: Path) -> list[str]:
        from oaknut.dfs import DFS

        with DFS.from_file(filepath) as dfs:
            placed = [(p.stat().start_sector, p.name) for p in dfs.path("$").iterdir()]
        return [name for _, name in sorted(placed)]

    def test_compact_order_places_named_files_first(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        image = tmp_path / "game.ssd"
        with DFS.create_file(image, ACORN_DFS_80T_SINGLE_SIDED, title="Game") as dfs:
            (dfs.root / "$.GAME").write_bytes(b"g" * 400)
            (dfs.root / "$.LOADER").write_bytes(b"l" * 400)
            (dfs.root / "$.BOOT").write_bytes(b"b" * 400)
        assert self._physical_order(image) == ["GAME", "LOADER", "BOOT"]

        result = runner.invoke(cli, ["compact", str(image), "--order", "$.BOOT,$.LOADER"])
        assert result.exit_code == 0, result.output
        # BOOT and LOADER moved to the lowest sectors; GAME follows.
        assert self._physical_order(image) == ["BOOT", "LOADER", "GAME"]

    def test_compact_order_rejected_on_adfs(
        self, runner: CliRunner, adfs_image_filepath: Path
    ) -> None:
        result = runner.invoke(cli, ["compact", str(adfs_image_filepath), "--order", "$.Anything"])
        assert result.exit_code != 0
        assert "order" in result.output.lower()


# ---------------------------------------------------------------------------
# AFS-specific commands
# ---------------------------------------------------------------------------


class TestImport:
    def test_import_dfs(
        self,
        runner: CliRunner,
        dfs_image_filepath: Path,
        tmp_path: Path,
    ) -> None:
        # Create a host directory with files.
        src = tmp_path / "import_src"
        src.mkdir()
        (src / "NEW").write_bytes(b"imported file")
        result = runner.invoke(cli, ["import", str(dfs_image_filepath), str(src)])
        assert result.exit_code == 0
        # Verify the file was imported.
        result = runner.invoke(cli, ["cat", f"{dfs_image_filepath}:$.NEW"])
        assert result.exit_code == 0
        assert b"imported file" in result.output_bytes

    def test_import_adfs_with_subdir(
        self,
        runner: CliRunner,
        adfs_image_filepath: Path,
        tmp_path: Path,
    ) -> None:
        src = tmp_path / "import_src"
        src.mkdir()
        (src / "Docs").mkdir()
        (src / "Docs" / "README").write_bytes(b"readme data")
        result = runner.invoke(cli, ["import", str(adfs_image_filepath), str(src)])
        assert result.exit_code == 0
        result = runner.invoke(cli, ["cat", f"{adfs_image_filepath}:$.Docs.README"])
        assert result.exit_code == 0
        assert b"readme data" in result.output_bytes

    def test_import_verbose(
        self,
        runner: CliRunner,
        dfs_image_filepath: Path,
        tmp_path: Path,
    ) -> None:
        src = tmp_path / "import_src"
        src.mkdir()
        (src / "VER").write_bytes(b"verbose test")
        result = runner.invoke(cli, ["import", "-v", str(dfs_image_filepath), str(src)])
        assert result.exit_code == 0


class TestAfsPlan:
    def test_afs_plan_max(self, runner: CliRunner, adfs_no_afs_filepath: Path) -> None:
        # Display mode pins the report titles so the layout is
        # asserted as-is; TSV omits titles by design.
        result = runner.invoke(cli, ["afs", "plan", "--as", "display", str(adfs_no_afs_filepath)])
        assert result.exit_code == 0
        assert "Disc geometry" in result.output
        assert "cylinders" in result.output
        assert "Proposed AFS partition" in result.output
        assert "disc afs init" in result.output

    def test_afs_plan_explicit_cylinders(
        self,
        runner: CliRunner,
        adfs_no_afs_filepath: Path,
    ) -> None:
        result = runner.invoke(cli, ["afs", "plan", str(adfs_no_afs_filepath), "--cylinders", "10"])
        assert result.exit_code == 0
        assert "10 cylinders" in result.output

    def test_afs_plan_already_partitioned(
        self,
        runner: CliRunner,
        afs_image_filepath: Path,
    ) -> None:
        # The existing-partition case now surfaces as a dedicated
        # "Existing AFS partition" report rather than a free-text
        # message; pin --as display to see the title.
        result = runner.invoke(cli, ["afs", "plan", "--as", "display", str(afs_image_filepath)])
        assert result.exit_code == 0
        assert "Existing AFS partition" in result.output

    def test_afs_plan_too_large(
        self,
        runner: CliRunner,
        adfs_no_afs_filepath: Path,
    ) -> None:
        result = runner.invoke(
            cli, ["afs", "plan", str(adfs_no_afs_filepath), "--cylinders", "9999"]
        )
        assert result.exit_code != 0

    def test_afs_plan_as_json(
        self,
        runner: CliRunner,
        adfs_no_afs_filepath: Path,
    ) -> None:
        import json

        result = runner.invoke(cli, ["afs", "plan", str(adfs_no_afs_filepath), "--as", "json"])
        assert result.exit_code == 0
        doc = json.loads(result.output)
        reports = doc["reports"]
        # One report per section: disc geometry, adfs occupancy, plan.
        # (existing_afs is omitted when no partition is installed.)
        assert "geometry" in reports
        assert "adfs_state" in reports
        assert "plan" in reports
        assert "existing_afs" not in reports
        # Plan contents are in the single row of its transposed table.
        plan_row = reports["plan"]["rows"][0]
        assert plan_row["afs_region"]
        assert plan_row["start_cylinder"]
        assert plan_row["will_compact"] == "not required"
        assert plan_row["suggested_command"].startswith("disc afs init")

    def test_afs_plan_as_json_already_partitioned(
        self,
        runner: CliRunner,
        afs_image_filepath: Path,
    ) -> None:
        import json

        result = runner.invoke(cli, ["afs", "plan", str(afs_image_filepath), "--as", "json"])
        assert result.exit_code == 0
        doc = json.loads(result.output)
        reports = doc["reports"]
        # When a partition already exists, the existing_afs report
        # shows up and the plan report is suppressed.
        assert "existing_afs" in reports
        assert "plan" not in reports
        assert reports["existing_afs"]["rows"][0]["present"] == "yes"

    def test_afs_plan_rejects_unknown_format(
        self,
        runner: CliRunner,
        adfs_no_afs_filepath: Path,
    ) -> None:
        result = runner.invoke(cli, ["afs", "plan", str(adfs_no_afs_filepath), "--as", "xml"])
        assert result.exit_code != 0


class TestAfsInit:
    def test_afs_init(self, runner: CliRunner, adfs_no_afs_filepath: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "afs",
                "init",
                str(adfs_no_afs_filepath),
                "--disc-name",
                "NewAFS",
                "--cylinders",
                "10",
                "--user",
                "alice",
            ],
        )
        assert result.exit_code == 0
        assert result.output == ""


class TestAfsUsers:
    def test_afs_users(self, runner: CliRunner, afs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["afs", "users", str(afs_image_filepath)])
        assert result.exit_code == 0
        assert "Syst" in result.output

    def test_afs_users_display_shows_friendly_units(
        self, runner: CliRunner, afs_image_filepath: Path
    ) -> None:
        """The human display renders quotas in IEC units, not hex bytes."""
        add = runner.invoke(
            cli, ["afs", "useradd", str(afs_image_filepath), "ALICE", "--quota", "1048576"]
        )
        assert add.exit_code == 0, add.output
        # Pin --as display: under CliRunner there's no TTY to trigger the
        # display default, so the formatter would otherwise fall back to TSV.
        result = runner.invoke(cli, ["afs", "users", "--as", "display", str(afs_image_filepath)])
        assert result.exit_code == 0, result.output
        # ALICE's 1 MiB quota reads as a friendly unit, and the old
        # hex-bytes rendering is gone entirely.
        assert "1.0 MiB" in result.output
        assert "0x" not in result.output

    def test_afs_users_json_roundtrip(self, runner: CliRunner, afs_image_filepath: Path) -> None:
        """--as json emits a parseable document listing every user."""
        import json as _json

        result = runner.invoke(cli, ["afs", "users", "--as", "json", str(afs_image_filepath)])
        assert result.exit_code == 0, result.output
        doc = _json.loads(result.output)
        payload = next(iter(doc["reports"].values()))
        users = [row["user"] for row in payload["rows"]]
        assert "Syst" in users
        assert "Boot" in users
        assert "Welcome" in users
        # Syst is the one with the system flag set.
        syst_row = next(r for r in payload["rows"] if r["user"] == "Syst")
        assert syst_row["system"] == "yes"
        # The machine audience gets a raw numeric byte count, not a hex
        # string a consumer would have to re-parse.
        assert isinstance(syst_row["quota"], int)

    def test_afs_users_json_quota_is_exact_byte_count(
        self, runner: CliRunner, afs_image_filepath: Path
    ) -> None:
        """A known quota survives to JSON as its exact integer byte count."""
        import json as _json

        add = runner.invoke(
            cli, ["afs", "useradd", str(afs_image_filepath), "ALICE", "--quota", "1048576"]
        )
        assert add.exit_code == 0, add.output
        result = runner.invoke(cli, ["afs", "users", "--as", "json", str(afs_image_filepath)])
        assert result.exit_code == 0, result.output
        payload = next(iter(_json.loads(result.output)["reports"].values()))
        alice_row = next(r for r in payload["rows"] if r["user"] == "ALICE")
        assert alice_row["quota"] == 1048576

    def test_afs_users_tsv_columns(self, runner: CliRunner, afs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["afs", "users", "--as", "tsv", str(afs_image_filepath)])
        assert result.exit_code == 0, result.output
        lines = [ln for ln in result.output.splitlines() if ln]
        # First non-data line is the "# User..." header.
        assert lines[0].startswith("#")
        # Each data line has tab-separated user/system/quota.
        data = [ln for ln in lines if not ln.startswith("#")]
        syst_line = next(ln for ln in data if ln.startswith("Syst"))
        cells = syst_line.split("\t")
        assert len(cells) == 3
        assert cells[0] == "Syst"
        assert cells[1] == "yes"
        # TSV is a machine audience: a plain decimal byte count, ready
        # for cut/awk, not the old "0x..." hex string.
        assert cells[2].isdigit()


class TestAfsUserDel:
    def test_afs_userdel(self, runner: CliRunner, afs_image_with_spare_slot: Path) -> None:
        """Remove a pre-existing user (tombstone the slot)."""
        result = runner.invoke(
            cli,
            [
                "afs",
                "userdel",
                str(afs_image_with_spare_slot),
                "alice",
            ],
        )
        assert result.exit_code == 0
        assert result.output == ""


class TestAfsUserAdd:
    def test_afs_useradd_into_tombstoned_slot(
        self,
        runner: CliRunner,
        afs_image_with_spare_slot: Path,
    ) -> None:
        """Remove a user (tombstone), then add a new one into the freed slot."""
        # Tombstone alice first.
        result = runner.invoke(
            cli,
            [
                "afs",
                "userdel",
                str(afs_image_with_spare_slot),
                "alice",
            ],
        )
        assert result.exit_code == 0

        # Add bob into the freed slot.
        result = runner.invoke(
            cli,
            [
                "afs",
                "useradd",
                str(afs_image_with_spare_slot),
                "bob",
            ],
        )
        assert result.exit_code == 0
        assert result.output == ""

        result = runner.invoke(cli, ["afs", "users", str(afs_image_with_spare_slot)])
        assert "bob" in result.output


def _afs_user_password(image: Path, name: str) -> str:
    """Reopen *image* and return the on-disc password of user *name*."""
    from oaknut.adfs import ADFS

    with ADFS.from_file(image) as adfs, adfs.open_afs_partition() as afs:
        return afs.users.find(name).password


class TestAfsPasswd:
    def test_afs_passwd_changes_password(
        self, runner: CliRunner, afs_image_with_spare_slot: Path
    ) -> None:
        result = runner.invoke(
            cli,
            ["afs", "passwd", str(afs_image_with_spare_slot), "alice", "--password", "sw0rd"],
        )
        assert result.exit_code == 0, result.output
        assert _afs_user_password(afs_image_with_spare_slot, "alice") == "sw0rd"

    def test_afs_passwd_allows_colon_and_equals(
        self, runner: CliRunner, afs_image_with_spare_slot: Path
    ) -> None:
        """--password is its own option, so a ':'/'=' password is fine."""
        result = runner.invoke(
            cli,
            ["afs", "passwd", str(afs_image_with_spare_slot), "alice", "--password", "p:s=w"],
        )
        assert result.exit_code == 0, result.output
        assert _afs_user_password(afs_image_with_spare_slot, "alice") == "p:s=w"

    def test_afs_passwd_unknown_user(
        self, runner: CliRunner, afs_image_with_spare_slot: Path
    ) -> None:
        result = runner.invoke(
            cli,
            ["afs", "passwd", str(afs_image_with_spare_slot), "ghost", "--password", "x"],
        )
        assert result.exit_code != 0

    def test_afs_passwd_too_long(self, runner: CliRunner, afs_image_with_spare_slot: Path) -> None:
        result = runner.invoke(
            cli,
            ["afs", "passwd", str(afs_image_with_spare_slot), "alice", "--password", "toolong"],
        )
        assert result.exit_code != 0


class TestAfsInitPasswords:
    """afs-init --user-password NAME=VALUE, split once on the first '='."""

    def test_password_for_regular_user(self, runner: CliRunner, adfs_no_afs_filepath: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "afs",
                "init",
                str(adfs_no_afs_filepath),
                "--disc-name",
                "PwInit",
                "--cylinders",
                "10",
                "--user",
                "alice",
                "--user-password",
                "alice=secret",
            ],
        )
        assert result.exit_code == 0, result.output
        assert _afs_user_password(adfs_no_afs_filepath, "alice") == "secret"

    def test_password_keeps_colon_and_equals(
        self, runner: CliRunner, adfs_no_afs_filepath: Path
    ) -> None:
        """Split once on the first '=' — the rest is a verbatim password."""
        result = runner.invoke(
            cli,
            [
                "afs",
                "init",
                str(adfs_no_afs_filepath),
                "--disc-name",
                "PwColon",
                "--cylinders",
                "10",
                "--user",
                "alice",
                "--user-password",
                "alice=p:s=w",
            ],
        )
        assert result.exit_code == 0, result.output
        assert _afs_user_password(adfs_no_afs_filepath, "alice") == "p:s=w"

    def test_password_for_builtin(self, runner: CliRunner, adfs_no_afs_filepath: Path) -> None:
        """A built-in name needs no matching --user to take a password."""
        result = runner.invoke(
            cli,
            [
                "afs",
                "init",
                str(adfs_no_afs_filepath),
                "--disc-name",
                "PwBuilt",
                "--cylinders",
                "10",
                "--user-password",
                "Syst=admin",
            ],
        )
        assert result.exit_code == 0, result.output
        assert _afs_user_password(adfs_no_afs_filepath, "Syst") == "admin"

    def test_unmatched_name_is_error(self, runner: CliRunner, adfs_no_afs_filepath: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "afs",
                "init",
                str(adfs_no_afs_filepath),
                "--disc-name",
                "PwGhost",
                "--cylinders",
                "10",
                "--user-password",
                "ghost=x",
            ],
        )
        assert result.exit_code != 0
        assert "ghost" in result.output.lower()

    def test_missing_equals_is_error(self, runner: CliRunner, adfs_no_afs_filepath: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "afs",
                "init",
                str(adfs_no_afs_filepath),
                "--disc-name",
                "PwNoEq",
                "--cylinders",
                "10",
                "--user",
                "alice",
                "--user-password",
                "alice",
            ],
        )
        assert result.exit_code != 0

    def test_duplicate_password_is_error(
        self, runner: CliRunner, adfs_no_afs_filepath: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "afs",
                "init",
                str(adfs_no_afs_filepath),
                "--disc-name",
                "PwDup",
                "--cylinders",
                "10",
                "--user",
                "alice",
                "--user-password",
                "alice=a",
                "--user-password",
                "alice=b",
            ],
        )
        assert result.exit_code != 0


class TestAfsMerge:
    """Regression cover for the disc afs-merge CLI wrapper (issue #22)."""

    def _make_source_afs(self, dirpath: Path) -> Path:
        """Build a small AFS image with one identifiable entry under the root."""
        from oaknut.adfs import ADFS, ADFS_L
        from oaknut.afs.wfsinit import AFSSizeSpec, InitSpec, initialise

        filepath = dirpath / "source.adl"
        with ADFS.create_file(filepath, ADFS_L) as _adfs:
            pass
        with ADFS.from_file(filepath) as adfs:
            initialise(
                adfs,
                spec=InitSpec(
                    disc_name="SourceAFS",
                    size=AFSSizeSpec.cylinders(10),
                    users=[],
                ),
            )
        with ADFS.from_file(filepath) as adfs:
            afs = adfs.afs_partition
            (afs.root / "FromSource").write_bytes(
                b"Hello from source",
                load_address=0,
                exec_address=0,
            )
            afs.flush()
        return filepath

    def _make_source_afs_with_conflict(self, dirpath: Path) -> Path:
        """Source AFS whose root entry overlaps the target fixture's ``Greeting``."""
        from oaknut.adfs import ADFS, ADFS_L
        from oaknut.afs.wfsinit import AFSSizeSpec, InitSpec, initialise

        filepath = dirpath / "conflict.adl"
        with ADFS.create_file(filepath, ADFS_L) as _adfs:
            pass
        with ADFS.from_file(filepath) as adfs:
            initialise(
                adfs,
                spec=InitSpec(
                    disc_name="SourceAFS",
                    size=AFSSizeSpec.cylinders(10),
                    users=[],
                ),
            )
        with ADFS.from_file(filepath) as adfs:
            afs = adfs.afs_partition
            (afs.root / "Greeting").write_bytes(
                b"Replacement greeting",
                load_address=0,
                exec_address=0,
            )
            afs.flush()
        return filepath

    def test_afs_merge_brings_source_entries_into_target(
        self,
        runner: CliRunner,
        afs_image_filepath: Path,
        tmp_path: Path,
    ) -> None:
        from oaknut.adfs import ADFS

        source_filepath = self._make_source_afs(tmp_path)

        result = runner.invoke(
            cli,
            [
                "afs",
                "merge",
                str(afs_image_filepath),
                "--source",
                str(source_filepath),
            ],
        )
        assert result.exit_code == 0, result.output

        with ADFS.from_file(afs_image_filepath) as adfs:
            target = adfs.afs_partition
            assert (target.root / "FromSource").exists(), (
                "merged entry from source not present on target"
            )
            assert (target.root / "Greeting").exists(), (
                "target's original entry should survive a merge"
            )

    def test_afs_merge_datestamp_restamps(
        self,
        runner: CliRunner,
        afs_image_filepath: Path,
        tmp_path: Path,
    ) -> None:
        import datetime

        from oaknut.adfs import ADFS

        source_filepath = self._make_source_afs(tmp_path)
        result = runner.invoke(
            cli,
            [
                "afs",
                "merge",
                str(afs_image_filepath),
                "--source",
                str(source_filepath),
                "--datestamp",
                "2001-02-03",
            ],
        )
        assert result.exit_code == 0, result.output
        with ADFS.from_file(afs_image_filepath) as adfs:
            entry = adfs.afs_partition.root / "FromSource"
            assert entry.stat().date.date == datetime.date(2001, 2, 3)

    def test_afs_merge_conflict_error_default_aborts(
        self,
        runner: CliRunner,
        afs_image_filepath: Path,
        tmp_path: Path,
    ) -> None:
        from oaknut.adfs import ADFS

        source_filepath = self._make_source_afs_with_conflict(tmp_path)

        result = runner.invoke(
            cli,
            [
                "afs",
                "merge",
                str(afs_image_filepath),
                "--source",
                str(source_filepath),
            ],
        )
        assert result.exit_code != 0
        # Target's Greeting must still hold its original bytes —
        # the conflict happened before any write.
        with ADFS.from_file(afs_image_filepath) as adfs:
            target = adfs.afs_partition
            assert (target.root / "Greeting").read_bytes() == b"Hello AFS"

    def test_afs_merge_conflict_skip_preserves_target(
        self,
        runner: CliRunner,
        afs_image_filepath: Path,
        tmp_path: Path,
    ) -> None:
        from oaknut.adfs import ADFS

        source_filepath = self._make_source_afs_with_conflict(tmp_path)

        result = runner.invoke(
            cli,
            [
                "afs",
                "merge",
                str(afs_image_filepath),
                "--source",
                str(source_filepath),
                "--on-conflict",
                "skip",
            ],
        )
        assert result.exit_code == 0, result.output
        with ADFS.from_file(afs_image_filepath) as adfs:
            target = adfs.afs_partition
            assert (target.root / "Greeting").read_bytes() == b"Hello AFS"

    def test_afs_merge_conflict_overwrite_replaces_target(
        self,
        runner: CliRunner,
        afs_image_filepath: Path,
        tmp_path: Path,
    ) -> None:
        from oaknut.adfs import ADFS

        source_filepath = self._make_source_afs_with_conflict(tmp_path)

        result = runner.invoke(
            cli,
            [
                "afs",
                "merge",
                str(afs_image_filepath),
                "--source",
                str(source_filepath),
                "--on-conflict",
                "overwrite",
            ],
        )
        assert result.exit_code == 0, result.output
        with ADFS.from_file(afs_image_filepath) as adfs:
            target = adfs.afs_partition
            assert (target.root / "Greeting").read_bytes() == b"Replacement greeting"


class TestAfsPrefixErrors:
    """A prefix names a *partition*, not a format, so addressing one a disc
    does not have yields a uniform "no such partition" error that lists the
    partitions the disc actually offers — never a format-assertion message.
    """

    def test_afs_prefix_on_dfs(self, runner: CliRunner, dfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["ls", f"{dfs_image_filepath}:afs:$"])
        assert result.exit_code != 0
        assert "no such partition 'afs'" in result.output
        assert "acorn-dfs" in result.output

    def test_afs_on_disc_without_afs(self, runner: CliRunner, adfs_no_afs_filepath: Path) -> None:
        result = runner.invoke(cli, ["ls", f"{adfs_no_afs_filepath}:afs:$"])
        assert result.exit_code != 0
        assert "no such partition 'afs'" in result.output
        assert "adfs" in result.output

    def test_dfs_prefix_on_adfs(self, runner: CliRunner, adfs_image_filepath: Path) -> None:
        result = runner.invoke(cli, ["ls", f"{adfs_image_filepath}:dfs:$"])
        assert result.exit_code != 0
        assert "no such partition 'dfs'" in result.output
        assert "adfs" in result.output


# ---------------------------------------------------------------------------
# expand
# ---------------------------------------------------------------------------


class TestExpand:
    """Tests for the ``disc expand`` subcommand."""

    def _make_truncated_ssd(self, tmp_path: Path, num_sectors: int = 136) -> Path:
        """Create a truncated .ssd with a minimal DFS catalogue."""
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        # Create a full image, then truncate it
        full_filepath = tmp_path / "full.ssd"
        with DFS.create_file(full_filepath, ACORN_DFS_80T_SINGLE_SIDED, title="Trunc"):
            pass
        data = full_filepath.read_bytes()
        truncated_filepath = tmp_path / "truncated.ssd"
        truncated_filepath.write_bytes(data[: num_sectors * 256])
        return truncated_filepath

    def test_expand_truncated_ssd(self, runner: CliRunner, tmp_path: Path) -> None:
        filepath = self._make_truncated_ssd(tmp_path)
        result = runner.invoke(cli, ["dfs", "expand", str(filepath)])
        assert result.exit_code == 0
        assert filepath.stat().st_size == 204800
        assert result.output == ""

    def test_expand_with_explicit_format(self, runner: CliRunner, tmp_path: Path) -> None:
        filepath = self._make_truncated_ssd(tmp_path, num_sectors=20)
        result = runner.invoke(cli, ["dfs", "expand", str(filepath), "--format", "ssd"])
        assert result.exit_code == 0
        assert filepath.stat().st_size == 204800

    def test_expand_already_full_size_is_a_silent_noop(
        self, runner: CliRunner, dfs_image_filepath: Path
    ) -> None:
        original_size = dfs_image_filepath.stat().st_size
        result = runner.invoke(cli, ["dfs", "expand", str(dfs_image_filepath)])
        assert result.exit_code == 0
        assert result.output == ""
        assert dfs_image_filepath.stat().st_size == original_size

    def test_expand_not_sector_aligned_is_padded(self, runner: CliRunner, tmp_path: Path) -> None:
        # A ragged (non-sector-multiple) image trimmed to the last file's
        # last byte is the very case expand repairs: it pads up to the full
        # canonical size, absorbing and zero-filling the partial final
        # sector, rather than rejecting. Regression for stardot p492650.
        filepath = self._make_truncated_ssd(tmp_path)
        raw = filepath.read_bytes()
        filepath.write_bytes(raw[:-100])  # trim into the final sector
        result = runner.invoke(cli, ["dfs", "expand", str(filepath)])
        assert result.exit_code == 0, result.output
        assert filepath.stat().st_size == 204800

    def test_expand_nonexistent_file(self, runner: CliRunner, tmp_path: Path) -> None:
        filepath = tmp_path / "nonexistent.ssd"
        result = runner.invoke(cli, ["dfs", "expand", str(filepath)])
        assert result.exit_code != 0

    def test_expand_dsd(self, runner: CliRunner, tmp_path: Path) -> None:
        from oaknut.dfs import ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED, DFS

        full_filepath = tmp_path / "full.dsd"
        with DFS.create_file(full_filepath, ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED, title="DSD"):
            pass
        data = full_filepath.read_bytes()
        truncated_filepath = tmp_path / "truncated.dsd"
        truncated_filepath.write_bytes(data[:20480])
        result = runner.invoke(cli, ["dfs", "expand", str(truncated_filepath)])
        assert result.exit_code == 0
        assert truncated_filepath.stat().st_size == 409600


# ---------------------------------------------------------------------------
# generate-dsc
# ---------------------------------------------------------------------------


def _make_cfbackup_style_dat(src_dat: Path, dst_dat: Path) -> None:
    """Reproduce the cfbackup ``.dat`` shape: truncate to first-free × 256
    and discard the ``.dsc`` sidecar.

    The source must be an ADFS hard-disc ``.dat`` produced by ``ADFS.create_file``
    with at least one allocated file (so first_free > the FSM region).
    """
    data = src_dat.read_bytes()
    first_free_sector = data[0] | (data[1] << 8) | (data[2] << 16)
    dst_dat.write_bytes(data[: first_free_sector * 256])


class TestGenerateDsc:
    """``disc generate-dsc`` synthesises a 22-byte .dsc geometry sidecar
    so cfbackup-style images (no .dsc) can be opened by the rest of the
    CLI via ``ADFS.from_file``.
    """

    def test_writes_dsc_sidecar(
        self,
        runner: CliRunner,
        tmp_path: Path,
        adfs_hard_no_afs_filepath: Path,
    ) -> None:
        # Reshape the 10 MB hard-disc fixture into the cfbackup form:
        # truncate to first-free × 256 and remove the .dsc.
        src = adfs_hard_no_afs_filepath
        cf_dat = tmp_path / "cf_test.dat"
        _make_cfbackup_style_dat(src, cf_dat)

        # Content-first ls no longer needs the .dsc: identification reads
        # the linear image directly. generate-dsc still synthesises the
        # sidecar for ADFS.from_file consumers that do want explicit CHS.
        cf_dsc = cf_dat.with_suffix(".dsc")
        assert not cf_dsc.exists()
        ls_before = runner.invoke(cli, ["ls", str(cf_dat)])
        assert ls_before.exit_code == 0, ls_before.output

        # Generate the .dsc.  The fixture is built with the SCSI default
        # geometry (heads=4, spt=33), so reuse that to ensure the FSM
        # total divides cleanly into cylinders.
        heads, spt = 4, 33

        result = runner.invoke(
            cli,
            [
                "adfs",
                "generate-dsc",
                str(cf_dat),
                "--heads",
                str(heads),
                "--sectors-per-track",
                str(spt),
            ],
        )
        assert result.exit_code == 0, result.output
        assert cf_dsc.exists()
        assert cf_dsc.stat().st_size == 22

        # Now ls works.
        ls_after = runner.invoke(cli, ["ls", str(cf_dat)])
        assert ls_after.exit_code == 0, ls_after.output

    def test_default_geometry_for_data_centre_image(
        self,
        runner: CliRunner,
        tmp_path: Path,
    ) -> None:
        """The default 4×64 geometry succeeds when the FSM total divides
        cleanly into 256-sector cylinders — the common cfbackup case."""
        from oaknut.adfs import ADFS

        # Build a 20-cylinder Data Centre disc: 4 × 64 × 20 × 256 = 1,310,720 bytes.
        src = tmp_path / "src.dat"
        with ADFS.create_file(
            src,
            cylinders=20,
            heads=4,
            sectors_per_track=64,
            title="DC",
        ):
            pass

        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(src, cf_dat)

        result = runner.invoke(cli, ["adfs", "generate-dsc", str(cf_dat)])
        assert result.exit_code == 0, result.output
        assert (cf_dat.with_suffix(".dsc")).exists()
        # The note about truncation should appear on stderr.
        assert "truncated" in result.output or "truncated" in (result.stderr or "")

    def test_refuses_to_overwrite_without_force(
        self,
        runner: CliRunner,
        tmp_path: Path,
        adfs_hard_no_afs_filepath: Path,
    ) -> None:
        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(adfs_hard_no_afs_filepath, cf_dat)
        # Plant a .dsc so the second generate-dsc must overwrite.
        cf_dsc = cf_dat.with_suffix(".dsc")
        cf_dsc.write_bytes(b"\x00" * 22)
        result = runner.invoke(
            cli,
            ["adfs", "generate-dsc", str(cf_dat), "--heads", "4", "--sectors-per-track", "33"],
        )
        assert result.exit_code != 0
        assert "refusing to overwrite" in result.output

    def test_force_overwrites(
        self,
        runner: CliRunner,
        tmp_path: Path,
        adfs_hard_no_afs_filepath: Path,
    ) -> None:
        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(adfs_hard_no_afs_filepath, cf_dat)
        cf_dsc = cf_dat.with_suffix(".dsc")
        cf_dsc.write_bytes(b"\x00" * 22)
        result = runner.invoke(
            cli,
            [
                "adfs",
                "generate-dsc",
                str(cf_dat),
                "--heads",
                "4",
                "--sectors-per-track",
                "33",
                "--force",
            ],
        )
        assert result.exit_code == 0, result.output
        # Sidecar replaced — first byte 0x08 (speed class) is now non-zero.
        assert cf_dsc.read_bytes()[3] == 0x08

    def test_rejects_non_dat_extension(
        self,
        runner: CliRunner,
        tmp_path: Path,
    ) -> None:
        bogus = tmp_path / "wrong.bin"
        bogus.write_bytes(b"\x00" * 1024)
        result = runner.invoke(cli, ["adfs", "generate-dsc", str(bogus)])
        assert result.exit_code != 0
        assert ".dat" in result.output


class TestGenerateCfg:
    """``disc adfs generate-cfg`` synthesises a BeebSCSI/Pi1MHz .cfg sidecar
    that records sectors-per-track, so a .dat drops onto a Pi1MHz SD card
    with its true geometry.
    """

    def test_writes_cfg_sidecar_readable_back(
        self,
        runner: CliRunner,
        tmp_path: Path,
        adfs_hard_no_afs_filepath: Path,
    ) -> None:
        from oaknut.filesystem import geometry_from_cfg

        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(adfs_hard_no_afs_filepath, cf_dat)
        cf_cfg = cf_dat.with_suffix(".cfg")
        assert not cf_cfg.exists()

        # BeebSCSI-native default: spt=33, heads derived.
        result = runner.invoke(cli, ["adfs", "generate-cfg", str(cf_dat)])
        assert result.exit_code == 0, result.output
        assert cf_cfg.exists()

        geom = geometry_from_cfg(cf_cfg.read_text())
        assert geom.sectors_per_track == 33
        # ls opens the image via the .cfg-resolved geometry.
        assert runner.invoke(cli, ["ls", str(cf_dat)]).exit_code == 0

    def test_records_non_default_spt(
        self,
        runner: CliRunner,
        tmp_path: Path,
    ) -> None:
        """A 4×64 IDE geometry is recorded faithfully — the case a .dsc
        would misreport as 33."""
        from oaknut.adfs import ADFS
        from oaknut.filesystem import geometry_from_cfg

        src = tmp_path / "src.dat"
        with ADFS.create_file(src, cylinders=20, heads=4, sectors_per_track=64, title="DC"):
            pass
        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(src, cf_dat)

        result = runner.invoke(
            cli,
            ["adfs", "generate-cfg", str(cf_dat), "--heads", "4", "--sectors-per-track", "64"],
        )
        assert result.exit_code == 0, result.output
        geom = geometry_from_cfg(cf_dat.with_suffix(".cfg").read_text())
        assert geom.heads == 4
        assert geom.sectors_per_track == 64

    def test_title_recorded(
        self,
        runner: CliRunner,
        tmp_path: Path,
        adfs_hard_no_afs_filepath: Path,
    ) -> None:
        from oaknut.filesystem import BeebScsiConfig

        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(adfs_hard_no_afs_filepath, cf_dat)
        result = runner.invoke(cli, ["adfs", "generate-cfg", str(cf_dat), "--title", "MyDisc"])
        assert result.exit_code == 0, result.output
        cfg = BeebScsiConfig.parse(cf_dat.with_suffix(".cfg").read_text())
        assert cfg.title == "MyDisc"

    def test_refuses_to_overwrite_without_force(
        self,
        runner: CliRunner,
        tmp_path: Path,
        adfs_hard_no_afs_filepath: Path,
    ) -> None:
        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(adfs_hard_no_afs_filepath, cf_dat)
        cf_dat.with_suffix(".cfg").write_text("Title=existing\n")
        result = runner.invoke(cli, ["adfs", "generate-cfg", str(cf_dat)])
        assert result.exit_code != 0
        assert "refusing to overwrite" in result.output

    def test_rejects_non_dat_extension(
        self,
        runner: CliRunner,
        tmp_path: Path,
    ) -> None:
        bogus = tmp_path / "wrong.bin"
        bogus.write_bytes(b"\x00" * 1024)
        result = runner.invoke(cli, ["adfs", "generate-cfg", str(bogus)])
        assert result.exit_code != 0
        assert ".dat" in result.output

    def test_rejects_unaligned_size(
        self,
        runner: CliRunner,
        tmp_path: Path,
    ) -> None:
        bad = tmp_path / "odd.dat"
        bad.write_bytes(b"\x00" * 1023)
        result = runner.invoke(cli, ["adfs", "generate-dsc", str(bad)])
        assert result.exit_code != 0
        assert "256" in result.output

    def test_rejects_geometry_that_doesnt_divide(
        self,
        runner: CliRunner,
        tmp_path: Path,
        adfs_hard_no_afs_filepath: Path,
    ) -> None:
        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(adfs_hard_no_afs_filepath, cf_dat)
        # Pick a coprime SPT that won't divide the FSM total.
        from oaknut.adfs import ADFS

        with ADFS.from_file(adfs_hard_no_afs_filepath) as adfs:
            total = adfs._fsm.total_sectors
        # Find an SPT that doesn't divide total cleanly with heads=4.
        bad_spt = None
        for candidate in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31):
            if (total % (4 * candidate)) != 0 and candidate <= 255:
                bad_spt = candidate
                break
        if bad_spt is None:
            pytest.skip("couldn't find an SPT that fails to divide the fixture's total")
        result = runner.invoke(
            cli,
            [
                "adfs",
                "generate-dsc",
                str(cf_dat),
                "--heads",
                "4",
                "--sectors-per-track",
                str(bad_spt),
            ],
        )
        assert result.exit_code != 0
        assert "not a multiple" in result.output

    def test_rejects_bad_old_map(
        self,
        runner: CliRunner,
        tmp_path: Path,
    ) -> None:
        bad = tmp_path / "junk.dat"
        bad.write_bytes(b"\x00" * 4096)  # checksums won't validate
        result = runner.invoke(cli, ["adfs", "generate-dsc", str(bad)])
        assert result.exit_code != 0
        assert "ADFS Old Map" in result.output

    def test_tree_traverses_directories_past_cylinder_boundary(
        self,
        runner: CliRunner,
        tmp_path: Path,
    ) -> None:
        """Regression: ``disc tree`` after ``generate-dsc`` on a
        cfbackup-style image once raised
        ``ValueError: Sector range [...] exceeds disc bounds`` when
        descending into directories whose sectors fell beyond the
        last full cylinder.  The fix flattens the hard-disc surface
        spec so every sector in the file is addressable, regardless
        of how the geometry would group them.
        """
        from oaknut.adfs import ADFS

        # Build a Data Centre 4×64 disc and put a directory at a
        # sector that falls past a 33-SPT cylinder boundary if anyone
        # ever recomputes geometry via the parsed (default) SPT.
        src = tmp_path / "src.dat"
        with ADFS.create_file(
            src,
            cylinders=20,
            heads=4,
            sectors_per_track=64,
            title="DC",
        ) as adfs:
            (adfs.root / "Deep").mkdir()
            # Add enough files to push the directory's allocation
            # well into the disc.
            for i in range(40):
                (adfs.root / "Deep" / f"F{i:02d}").write_bytes(b"X" * 4096)

        cf_dat = tmp_path / "cf.dat"
        _make_cfbackup_style_dat(src, cf_dat)

        # Sanity: the truncated file should hold the full Deep tree.
        # generate-dsc + tree should walk it cleanly.
        result_gen = runner.invoke(cli, ["adfs", "generate-dsc", str(cf_dat)])
        assert result_gen.exit_code == 0, result_gen.output

        result_tree = runner.invoke(cli, ["tree", str(cf_dat)])
        assert result_tree.exit_code == 0, result_tree.output
        # Every Deep child must show in the tree output.
        for i in range(40):
            assert f"F{i:02d}" in result_tree.output, result_tree.output

        # And listing the deep directory directly must succeed.
        result_ls = runner.invoke(cli, ["ls", f"{cf_dat}:$.Deep"])
        assert result_ls.exit_code == 0, result_ls.output
        for i in range(40):
            assert f"F{i:02d}" in result_ls.output


# ---------------------------------------------------------------------------
# Help formatting
# ---------------------------------------------------------------------------


def _walk_commands(command, path=()):
    """Yield ``(argv, command)`` for every command and sub-command."""
    yield list(path), command
    for name, child in getattr(command, "commands", {}).items():
        yield from _walk_commands(child, (*path, name))


def _no_rewrap_lines(help_text: str | None) -> list[str]:
    """Return the stripped lines of a docstring's ``\\b`` no-rewrap blocks."""
    if not help_text:
        return []
    marked: list[str] = []
    in_block = False
    for line in inspect.cleandoc(help_text).splitlines():
        if line.strip() == "\b":
            in_block = True
        elif not line.strip():
            in_block = False
        elif in_block:
            # The asyoulikeit reports epilog is a \b block of prose that
            # the help formatter deliberately re-wraps.
            if line.strip() == "Produces reports:":
                in_block = False
                continue
            marked.append(line.strip())
    return marked


_ALL_COMMANDS = [pytest.param(argv, id=" ".join(argv) or "disc") for argv, _ in _walk_commands(cli)]


class TestHelpFormatting:
    """Example blocks in command docstrings must survive Click's rewrapper.

    Click reflows every paragraph of a docstring unless it is preceded
    by a ``\\b`` no-rewrap marker. Without one, a block of example
    command lines is run together into a single paragraph and re-broken
    at arbitrary points, which reads as two commands spliced together.
    """

    @pytest.mark.parametrize("argv", _ALL_COMMANDS)
    def test_docstring_example_lines_survive_verbatim(
        self, runner: CliRunner, argv: list[str]
    ) -> None:
        command = cli
        for name in argv:
            command = command.commands[name]
        expected = _no_rewrap_lines(command.help)
        if not expected:
            pytest.skip("no example block in this command's docstring")
        result = runner.invoke(cli, [*argv, "--help"])
        assert result.exit_code == 0
        # The disc help formatter reduces RST literal spans to plain
        # text, so compare with the backticks taken out of both sides.
        rendered = {strip_rst(line.strip()) for line in result.output.splitlines()}
        for line in map(strip_rst, expected):
            assert line in rendered, (
                f"example line reflowed away in `{' '.join(argv)} --help`: {line!r}"
            )

    @pytest.mark.parametrize("argv", _ALL_COMMANDS)
    def test_no_rst_literal_block_markers_leak(self, runner: CliRunner, argv: list[str]) -> None:
        result = runner.invoke(cli, [*argv, "--help"])
        assert result.exit_code == 0
        assert " ::" not in result.output
