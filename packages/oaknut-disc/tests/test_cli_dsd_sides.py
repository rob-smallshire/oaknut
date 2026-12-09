"""End-to-end CLI tests for addressing both sides of a double-sided DFS image.

These mirror the user workflow that surfaced the feature: assembling a
double-sided ``.dsd`` from two single-sided ``.ssd`` images, and the
reverse — splitting a ``.dsd`` back into two ``.ssd`` images. The second
side is reached with verbatim Acorn drive syntax, ``image::2.$``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.dfs import ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED as DSD
from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED as SSD
from oaknut.dfs import DFS
from oaknut.disc.cli import cli


def _make_ssd(filepath: Path, title: str, files: dict[str, bytes]) -> Path:
    with DFS.create_file(filepath, SSD, title=title) as dfs:
        for name, data in files.items():
            (dfs.root / f"$.{name}").write_bytes(data)
    return filepath


def _make_dsd(filepath: Path, side0: dict[str, bytes], side2: dict[str, bytes]) -> Path:
    with DFS.create_file(filepath, DSD, title="FRONT") as s0:
        for name, data in side0.items():
            (s0.root / f"$.{name}").write_bytes(data)
    with DFS.from_file(filepath, DSD, side=1) as s2:
        s2.title = "REAR"
        for name, data in side2.items():
            (s2.root / f"$.{name}").write_bytes(data)
    return filepath


def _names_on(runner: CliRunner, compound_path: str) -> set[str]:
    result = runner.invoke(cli, ["ls", "--as", "display", compound_path])
    assert result.exit_code == 0, result.output
    return {tok for line in result.output.splitlines() for tok in line.split()}


class TestAcornDirectoryMarker:
    """A glob copy into an empty directory accepts the Acorn separator ``.``
    as the directory marker, not only the Unix ``/`` — so the destination
    reads as a native Acorn path."""

    def test_dot_marks_directory_target_on_empty_side(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        src = _make_ssd(tmp_path / "src.ssd", "SRC", {"A": b"a", "B": b"b"})
        dsd = tmp_path / "out.dsd"
        assert runner.invoke(cli, ["create", str(dsd)]).exit_code == 0
        # `$.` — trailing Acorn separator — marks the (as-yet empty) root
        # directory as the copy target. No Unix `/` required.
        result = runner.invoke(cli, ["cp", f"{src}:$.*", f"{dsd}::2.$."])
        assert result.exit_code == 0, result.output
        assert {"A", "B"} <= _names_on(runner, f"{dsd}::2.$")


class TestBuildDsdFromTwoSsds:
    """The headline workflow: two SSDs → one DSD, a side each."""

    def test_assemble_and_each_side_holds_its_own(self, runner: CliRunner, tmp_path: Path) -> None:
        drive0 = _make_ssd(
            tmp_path / "drive-0.ssd", "ZERO", {"PROG0": b"prog zero", "DATA0": b"00"}
        )
        drive2 = _make_ssd(tmp_path / "drive-2.ssd", "TWO", {"PROG2": b"prog two", "DATA2": b"22"})
        compendium = tmp_path / "compendium.dsd"

        created = runner.invoke(cli, ["create", str(compendium), "--title", "Compendium E"])
        assert created.exit_code == 0, created.output

        # Mark's workflow: copy each SSD's catalogue onto its own side.
        cp0 = runner.invoke(cli, ["cp", f"{drive0}:$.*", f"{compendium}::0.$/"])
        assert cp0.exit_code == 0, cp0.output
        cp2 = runner.invoke(cli, ["cp", f"{drive2}:$.*", f"{compendium}::2.$/"])
        assert cp2.exit_code == 0, cp2.output

        side0 = _names_on(runner, f"{compendium}::0.$")
        side2 = _names_on(runner, f"{compendium}::2.$")
        assert {"PROG0", "DATA0"} <= side0
        assert {"PROG2", "DATA2"} <= side2
        # The two sides are independent volumes — neither carries the other's.
        assert not ({"PROG2", "DATA2"} & side0)
        assert not ({"PROG0", "DATA0"} & side2)

    def test_file_content_round_trips_on_second_side(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        drive2 = _make_ssd(tmp_path / "drive-2.ssd", "TWO", {"ELITE": b"\x10\x20 game image"})
        compendium = tmp_path / "compendium.dsd"
        assert runner.invoke(cli, ["create", str(compendium)]).exit_code == 0
        assert (
            runner.invoke(cli, ["cp", f"{drive2}:$.ELITE", f"{compendium}::2.$.ELITE"]).exit_code
            == 0
        )
        got = runner.invoke(cli, ["cat", f"{compendium}::2.$.ELITE"])
        assert got.exit_code == 0, got.output
        assert got.stdout_bytes == b"\x10\x20 game image"


class TestSplitDsdIntoTwoSsds:
    """The reverse: one DSD → two SSDs, one per side."""

    def test_extract_each_side_to_its_own_ssd(self, runner: CliRunner, tmp_path: Path) -> None:
        source = _make_dsd(
            tmp_path / "compendium.dsd",
            side0={"FRONTA": b"front a", "FRONTB": b"front b"},
            side2={"REARA": b"rear a", "REARB": b"rear b"},
        )
        out0 = tmp_path / "out-0.ssd"
        out2 = tmp_path / "out-2.ssd"
        assert runner.invoke(cli, ["create", str(out0)]).exit_code == 0
        assert runner.invoke(cli, ["create", str(out2)]).exit_code == 0

        ex0 = runner.invoke(cli, ["cp", f"{source}::0.$.*", f"{out0}:$/"])
        assert ex0.exit_code == 0, ex0.output
        ex2 = runner.invoke(cli, ["cp", f"{source}::2.$.*", f"{out2}:$/"])
        assert ex2.exit_code == 0, ex2.output

        assert {"FRONTA", "FRONTB"} <= _names_on(runner, f"{out0}:$")
        assert {"REARA", "REARB"} <= _names_on(runner, f"{out2}:$")
        # Each extracted SSD carries only its own side's files.
        assert not ({"REARA", "REARB"} & _names_on(runner, f"{out0}:$"))
        assert not ({"FRONTA", "FRONTB"} & _names_on(runner, f"{out2}:$"))


class TestStatListsVolumes:
    """``disc stat`` on a DSD lists both sides under their designations."""

    def test_stat_shows_both_drives(self, runner: CliRunner, tmp_path: Path) -> None:
        dsd = _make_dsd(
            tmp_path / "two.dsd", side0={"FRONTF": b"f"}, side2={"REARF": b"r", "REARG": b"g"}
        )
        result = runner.invoke(cli, ["stat", "--as", "display", str(dsd)])
        assert result.exit_code == 0, result.output
        # Each side appears under the designation that addresses it.
        assert "Drive :0" in result.output
        assert "Drive :2" in result.output
        # Each side's own title is reported (independent volumes).
        assert "FRONT" in result.output
        assert "REAR" in result.output

    def test_stat_single_sided_is_flat(self, runner: CliRunner, tmp_path: Path) -> None:
        ssd = _make_ssd(tmp_path / "one.ssd", "SOLO", {"X": b"x"})
        result = runner.invoke(cli, ["stat", str(ssd)])
        assert result.exit_code == 0, result.output
        # No drive designations for a single, undesignated volume.
        assert ":0" not in result.output
        assert "Drive" not in result.output
        assert "SOLO" in result.output


class TestDriveSideErrors:
    """Addressing a side that is not there fails cleanly, by designation."""

    def test_drive_two_on_single_sided_is_clean(self, runner: CliRunner, tmp_path: Path) -> None:
        ssd = _make_ssd(tmp_path / "single.ssd", "ONE", {"ONLY": b"x"})
        result = runner.invoke(cli, ["ls", f"{ssd}::2.$"])
        assert result.exit_code != 0
        assert "Traceback" not in result.output
        assert ":2" in result.output
        assert "surface" not in result.output.lower()


class TestEveryCommandReachesSideTwo:
    """Commands address side 2 with the same ``image::2`` syntax as ``ls``
    (#100, #101)."""

    def _dsd(self, tmp_path: Path) -> Path:
        return _make_dsd(
            tmp_path / "issue.dsd", {"FRONT0": b"front"}, {"AMPLINX": b"amplinx", "OTHER": b"o"}
        )

    def test_stat_side_two_file(self, runner: CliRunner, tmp_path: Path) -> None:
        result = runner.invoke(
            cli, ["stat", "--as", "display", f"{self._dsd(tmp_path)}::2.$.AMPLINX"]
        )
        assert result.exit_code == 0, result.output
        assert "AMPLINX" in result.output

    def test_stat_side_two_root(self, runner: CliRunner, tmp_path: Path) -> None:
        result = runner.invoke(cli, ["stat", "--as", "display", f"{self._dsd(tmp_path)}::2.$"])
        assert result.exit_code == 0, result.output

    def test_stat_side_two_summary_is_that_side_alone(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        result = runner.invoke(cli, ["stat", "--as", "display", f"{self._dsd(tmp_path)}::2"])
        assert result.exit_code == 0, result.output
        assert "REAR" in result.output
        assert "FRONT" not in result.output

    def test_opt_reads_and_sets_side_two_alone(self, runner: CliRunner, tmp_path: Path) -> None:
        dsd = self._dsd(tmp_path)
        result = runner.invoke(cli, ["opt", f"{dsd}::2.$", "3"])
        assert result.exit_code == 0, result.output
        side2 = runner.invoke(cli, ["opt", "--as", "display", f"{dsd}::2"])
        assert "3" in side2.output, side2.output
        side0 = runner.invoke(cli, ["opt", "--as", "display", f"{dsd}::0"])
        assert "0" in side0.output and "3" not in side0.output, side0.output

    def test_export_side_two_alone(self, runner: CliRunner, tmp_path: Path) -> None:
        out_dirpath = tmp_path / "out"
        result = runner.invoke(cli, ["export", f"{self._dsd(tmp_path)}::2", str(out_dirpath)])
        assert result.exit_code == 0, result.output
        exported = {p.name for p in out_dirpath.rglob("*") if p.is_file()}
        assert "AMPLINX" in exported
        assert "FRONT0" not in exported

    def test_import_onto_side_two(self, runner: CliRunner, tmp_path: Path) -> None:
        dsd = self._dsd(tmp_path)
        host_dirpath = tmp_path / "host"
        host_dirpath.mkdir()
        (host_dirpath / "NEWFILE").write_bytes(b"new")
        result = runner.invoke(cli, ["import", f"{dsd}::2", str(host_dirpath)])
        assert result.exit_code == 0, result.output
        assert "NEWFILE" in _names_on(runner, f"{dsd}::2.$")
        assert "NEWFILE" not in _names_on(runner, f"{dsd}::0.$")

    def test_rm_side_two_file(self, runner: CliRunner, tmp_path: Path) -> None:
        dsd = self._dsd(tmp_path)
        result = runner.invoke(cli, ["rm", f"{dsd}::2.$.OTHER"])
        assert result.exit_code == 0, result.output
        assert "OTHER" not in _names_on(runner, f"{dsd}::2.$")
        assert "AMPLINX" in _names_on(runner, f"{dsd}::2.$")
        assert "FRONT0" in _names_on(runner, f"{dsd}::0.$")

    def test_rm_side_zero_file(self, runner: CliRunner, tmp_path: Path) -> None:
        dsd = self._dsd(tmp_path)
        result = runner.invoke(cli, ["rm", f"{dsd}::0.$.FRONT0"])
        assert result.exit_code == 0, result.output
        assert runner.invoke(cli, ["stat", f"{dsd}::0.$.FRONT0"]).exit_code != 0
        assert "OTHER" in _names_on(runner, f"{dsd}::2.$")

    def test_rm_paths_on_both_sides(self, runner: CliRunner, tmp_path: Path) -> None:
        dsd = self._dsd(tmp_path)
        result = runner.invoke(cli, ["rm", f"{dsd}::0.$.FRONT0", ":2.$.OTHER"])
        assert result.exit_code == 0, result.output
        assert runner.invoke(cli, ["stat", f"{dsd}::0.$.FRONT0"]).exit_code != 0
        assert "OTHER" not in _names_on(runner, f"{dsd}::2.$")

    def test_compact_side_two(self, runner: CliRunner, tmp_path: Path) -> None:
        dsd = self._dsd(tmp_path)
        result = runner.invoke(cli, ["compact", f"{dsd}::2"])
        assert result.exit_code == 0, result.output
        assert {"AMPLINX", "OTHER"} <= _names_on(runner, f"{dsd}::2.$")

    @pytest.mark.parametrize("command", ["validate", "repair"])
    def test_validate_and_repair_accept_side_two(
        self, runner: CliRunner, tmp_path: Path, command: str
    ) -> None:
        result = runner.invoke(cli, [command, f"{self._dsd(tmp_path)}::2"])
        assert result.exit_code == 0, result.output


def _blank_back_dsd(filepath: Path, side0: dict[str, bytes]) -> Path:
    """A double-sided image of a single-sided disc: side 2 never formatted."""
    _make_dsd(filepath, side0, {})
    image = filepath.read_bytes()
    # Side 2's catalogue is the first track of the second surface.
    filepath.write_bytes(image[:2560] + bytes(2560) + image[5120:])
    return filepath


def _tsv_rows(output: str) -> list[list[str]]:
    return [line.split("\t") for line in output.splitlines() if line and not line.startswith("#")]


class TestWholeImageCoversEverySide:
    """With no side named, a command that acts on the whole image visits
    every formatted side, labelling each by the designation that reaches it;
    a named side restricts it to that side."""

    def _two(self, tmp_path: Path) -> Path:
        return _make_dsd(tmp_path / "two.dsd", {"FRONTF": b"front"}, {"REARF": b"rear"})

    def test_stat_of_a_blank_back_side_reports_the_front(self, runner, tmp_path):
        dsd = _blank_back_dsd(tmp_path / "front.dsd", {"FRONTF": b"front"})
        result = runner.invoke(cli, ["stat", "--as", "display", str(dsd)])
        assert result.exit_code == 0, result.output
        assert "FRONT" in result.output
        assert "Drive :2" not in result.output

    def test_tree_shows_both_sides(self, runner, tmp_path):
        result = runner.invoke(cli, ["tree", "--as", "tsv", str(self._two(tmp_path))])
        assert result.exit_code == 0, result.output
        rows = _tsv_rows(result.output)
        names = {row[0] for row in rows}
        assert {":0", ":2", "FRONTF", "REARF"} <= names
        rear = next(row for row in rows if row[0] == "REARF")
        assert ":2" in rear

    def test_tree_of_a_blank_back_side_is_flat(self, runner, tmp_path):
        dsd = _blank_back_dsd(tmp_path / "front.dsd", {"FRONTF": b"front"})
        result = runner.invoke(cli, ["tree", "--as", "tsv", str(dsd)])
        assert result.exit_code == 0, result.output
        names = {row[0] for row in _tsv_rows(result.output)}
        assert "FRONTF" in names
        assert ":0" not in names

    def test_find_searches_both_sides(self, runner, tmp_path):
        result = runner.invoke(cli, ["find", "--as", "tsv", f"{self._two(tmp_path)}:*F"])
        assert result.exit_code == 0, result.output
        paths = {row[0] for row in _tsv_rows(result.output)}
        assert paths == {":0.$.FRONTF", ":2.$.REARF"}

    def test_find_on_a_named_side_searches_it_alone(self, runner, tmp_path):
        result = runner.invoke(cli, ["find", "--as", "tsv", f"{self._two(tmp_path)}::2.*F"])
        assert result.exit_code == 0, result.output
        assert {row[0] for row in _tsv_rows(result.output)} == {":2.$.REARF"}

    def test_find_results_address_their_files(self, runner, tmp_path):
        dsd = self._two(tmp_path)
        result = runner.invoke(cli, ["find", "--as", "tsv", f"{dsd}:*F"])
        for (path,) in _tsv_rows(result.output):
            assert runner.invoke(cli, ["cat", f"{dsd}:{path}"]).exit_code == 0, path

    def test_for_each_visits_both_sides(self, runner, tmp_path):
        dsd = self._two(tmp_path)
        result = runner.invoke(
            cli, ["for-each", "--as", "tsv", "--mode", "compound-path", f"{dsd}:*F", "--", "echo"]
        )
        assert result.exit_code == 0, result.output
        outputs = dict(_tsv_rows(result.output))
        assert set(outputs) == {":0.$.FRONTF", ":2.$.REARF"}
        # TSV escapes the backslashes of a Windows host path, so only the
        # image name and the in-image part are compared.
        assert outputs[":2.$.REARF"].endswith(f"{dsd.name}::2.$.REARF")

    def test_export_writes_a_directory_per_side(self, runner, tmp_path):
        out = tmp_path / "out"
        result = runner.invoke(cli, ["export", str(self._two(tmp_path)), str(out)])
        assert result.exit_code == 0, result.output
        assert (out / "0" / "$" / "FRONTF").read_bytes() == b"front"
        assert (out / "2" / "$" / "REARF").read_bytes() == b"rear"
        # Each side's drive attribute file sits beside its directory.
        assert "FRONT" in (out / "0.inf").read_text()
        assert "REAR" in (out / "2.inf").read_text()

    def test_export_of_a_named_side_is_flat(self, runner, tmp_path):
        out = tmp_path / "out"
        result = runner.invoke(cli, ["export", f"{self._two(tmp_path)}::2", str(out)])
        assert result.exit_code == 0, result.output
        assert (out / "$" / "REARF").read_bytes() == b"rear"

    def test_gather_keeps_both_sides(self, runner, tmp_path):
        archive = tmp_path / "archive.dat"
        assert (
            runner.invoke(cli, ["create", str(archive), "--geometry", "capacity=1MB"]).exit_code
            == 0
        )
        result = runner.invoke(cli, ["gather", str(archive), str(self._two(tmp_path))])
        assert result.exit_code == 0, result.output
        assert _names_on(runner, f"{archive}:$.two.0") >= {"FRONTF"}
        assert _names_on(runner, f"{archive}:$.two.2") >= {"REARF"}

    def test_gather_of_a_named_side(self, runner, tmp_path):
        archive = tmp_path / "archive.dat"
        runner.invoke(cli, ["create", str(archive), "--geometry", "capacity=1MB"])
        result = runner.invoke(cli, ["gather", str(archive), f"{self._two(tmp_path)}::2"])
        assert result.exit_code == 0, result.output
        assert _names_on(runner, f"{archive}:$.two") >= {"REARF"}

    def test_gather_of_a_blank_back_side_is_flat(self, runner, tmp_path):
        archive = tmp_path / "archive.dat"
        runner.invoke(cli, ["create", str(archive), "--geometry", "capacity=1MB"])
        dsd = _blank_back_dsd(tmp_path / "front.dsd", {"FRONTF": b"front"})
        result = runner.invoke(cli, ["gather", str(archive), str(dsd)])
        assert result.exit_code == 0, result.output
        assert _names_on(runner, f"{archive}:$.front") >= {"FRONTF"}

    def test_compact_compacts_both_sides(self, runner, tmp_path):
        dsd = _make_dsd(
            tmp_path / "gappy.dsd",
            {"A0": b"a" * 600, "B0": b"b" * 600},
            {"A2": b"a" * 600, "B2": b"b" * 600},
        )
        for path in (f"{dsd}::0.$.A0", f"{dsd}::2.$.A2"):
            assert runner.invoke(cli, ["rm", path]).exit_code == 0
        result = runner.invoke(cli, ["compact", str(dsd)])
        assert result.exit_code == 0, result.output
        for side, name in ((":0", "B0"), (":2", "B2")):
            order = runner.invoke(cli, ["storage-order", "--as", "tsv", f"{dsd}:{side}.$"])
            assert order.exit_code == 0, order.output
            rows = _tsv_rows(order.output)
            # The surviving file now starts straight after the catalogue.
            assert rows and rows[0][0].endswith(name), rows
