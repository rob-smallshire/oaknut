"""CLI tests for filetype / datestamp display and the get/set verbs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.disc.cli import cli


def _run(runner, *args):
    result = runner.invoke(cli, list(args))
    return result


class TestADFSVerbs:
    def test_set_get_filetype_round_trips(self, runner: CliRunner, adfs_image_filepath: Path):
        assert _run(runner, "set-filetype", f"{adfs_image_filepath}:$.Hello", "Text").exit_code == 0
        got = _run(runner, "get-filetype", "--as", "display", f"{adfs_image_filepath}:$.Hello")
        assert got.exit_code == 0, got.output
        assert "Text" in got.output

    def test_set_get_datestamp_round_trips(self, runner: CliRunner, adfs_image_filepath: Path):
        assert (
            _run(
                runner,
                "set-datestamp",
                f"{adfs_image_filepath}:$.Hello",
                "2024-03-01T14:22:08",
            ).exit_code
            == 0
        )
        got = _run(runner, "get-datestamp", "--as", "display", f"{adfs_image_filepath}:$.Hello")
        assert got.exit_code == 0, got.output
        assert "2024-03-01T14:22:08" in got.output

    def test_get_filetype_untyped_file(self, runner: CliRunner, adfs_image_filepath: Path):
        got = _run(runner, "get-filetype", "--as", "display", f"{adfs_image_filepath}:$.Hello")
        assert got.exit_code == 0
        assert "untyped" in got.output


class TestADFSDirectoryDatestamp:
    # RISC OS stamps directories just as it stamps files: the load/exec
    # pair carries the &FFF marker, the Data filetype and a datestamp
    # (e.g. load &FFFFFD44 on E_RISCOS310_NewLook.adf). Issue #99.

    def _stamped_directory_image(self, runner: CliRunner, tmp_path: Path) -> Path:
        image_filepath = tmp_path / "test.adf"
        assert _run(runner, "create", str(image_filepath), "--geometry", "e").exit_code == 0
        assert _run(runner, "mkdir", f"{image_filepath}:$.TestDir").exit_code == 0
        result = _run(runner, "set-datestamp", f"{image_filepath}:$.TestDir", "2024-03-01T14:22:08")
        assert result.exit_code == 0, result.output
        return image_filepath

    def test_set_get_datestamp_on_directory_round_trips(self, runner: CliRunner, tmp_path: Path):
        image_filepath = self._stamped_directory_image(runner, tmp_path)
        got = _run(runner, "get-datestamp", "--as", "display", f"{image_filepath}:$.TestDir")
        assert got.exit_code == 0, got.output
        assert "2024-03-01T14:22:08" in got.output

    def test_ls_shows_directory_datestamp(self, runner: CliRunner, tmp_path: Path):
        image_filepath = self._stamped_directory_image(runner, tmp_path)
        got = _run(runner, "ls", "--as", "display", "--detailed", f"{image_filepath}:$")
        assert got.exit_code == 0, got.output
        assert "2024-03-01T14:22:08" in got.output

    def test_mkdir_stamps_new_directory(self, runner: CliRunner, tmp_path: Path):
        image_filepath = tmp_path / "test.adf"
        assert _run(runner, "create", str(image_filepath), "--geometry", "e").exit_code == 0
        assert _run(runner, "mkdir", f"{image_filepath}:$.TestDir").exit_code == 0
        got = _run(runner, "get-datestamp", "--as", "tsv", f"{image_filepath}:$.TestDir")
        assert got.exit_code == 0, got.output
        assert got.output.strip()  # stamped with the time of creation

    def test_mkdir_datestamp_option(self, runner: CliRunner, tmp_path: Path):
        image_filepath = tmp_path / "test.adf"
        assert _run(runner, "create", str(image_filepath), "--geometry", "e").exit_code == 0
        result = _run(
            runner,
            "mkdir",
            "-p",
            "--datestamp",
            "2024-03-01T14:22:08",
            f"{image_filepath}:$.Outer.Inner",
        )
        assert result.exit_code == 0, result.output
        for path in ("$.Outer", "$.Outer.Inner"):
            got = _run(runner, "get-datestamp", "--as", "display", f"{image_filepath}:{path}")
            assert "2024-03-01T14:22:08" in got.output

    def test_stat_shows_directory_datestamp(self, runner: CliRunner, tmp_path: Path):
        image_filepath = self._stamped_directory_image(runner, tmp_path)
        got = _run(runner, "stat", "--as", "display", f"{image_filepath}:$.TestDir")
        assert got.exit_code == 0, got.output
        assert "2024-03-01T14:22:08" in got.output


class TestADFSDisplay:
    # A RISC OS (New Map) disc's declared lens is type-date, so an unqualified
    # ls/stat decodes the filetype and datestamp by default.
    def _stamp(self, runner, image):
        _run(runner, "set-filetype", f"{image}:$.Hello", "Text")
        _run(runner, "set-datestamp", f"{image}:$.Hello", "2024-03-01T14:22:08")

    def test_ls_shows_type_and_date_and_conceals_addresses(
        self, runner: CliRunner, adfs_typed_image_filepath: Path
    ):
        self._stamp(runner, adfs_typed_image_filepath)
        out = _run(
            runner, "ls", "--as", "display", "--detailed", f"{adfs_typed_image_filepath}:$"
        ).output
        assert "Text" in out
        assert "2024-03-01T14:22:08" in out
        # The stamped load/exec (0xFFF…) are concealed from the human table.
        assert "0xFFF" not in out

    def test_json_keeps_raw_load_and_numeric_filetype(
        self, runner: CliRunner, adfs_typed_image_filepath: Path
    ):
        self._stamp(runner, adfs_typed_image_filepath)
        out = _run(
            runner, "ls", "--as", "json", "--detailed", f"{adfs_typed_image_filepath}:$"
        ).output
        rows = json.loads(out)["reports"]["entries"]["rows"]
        hello = next(r for r in rows if r["name"] == "Hello")
        # Machine output stays faithful: raw load int and numeric filetype.
        assert isinstance(hello["load"], int)
        assert hello["load"] & 0xFFF00000 == 0xFFF00000
        assert hello["filetype"] == 0xFFF

    def test_stat_shows_filetype_and_datestamp(
        self, runner: CliRunner, adfs_typed_image_filepath: Path
    ):
        self._stamp(runner, adfs_typed_image_filepath)
        out = _run(runner, "stat", "--as", "display", f"{adfs_typed_image_filepath}:$.Hello").output
        assert "Text" in out
        assert "2024-03-01T14:22:08" in out


class TestPutOverrides:
    def test_put_filetype(self, runner: CliRunner, adfs_image_filepath: Path):
        result = runner.invoke(
            cli,
            ["put", f"{adfs_image_filepath}:$.NEW", "-", "--filetype", "Obey"],
            input="data",
        )
        assert result.exit_code == 0, result.output
        got = _run(runner, "get-filetype", "--as", "display", f"{adfs_image_filepath}:$.NEW")
        assert "Obey" in got.output

    def test_put_datestamp(self, runner: CliRunner, adfs_image_filepath: Path):
        result = runner.invoke(
            cli,
            ["put", f"{adfs_image_filepath}:$.NEW", "-", "--datestamp", "2024-03-01T14:22:08"],
            input="data",
        )
        assert result.exit_code == 0, result.output
        got = _run(runner, "get-datestamp", "--as", "display", f"{adfs_image_filepath}:$.NEW")
        assert "2024-03-01T14:22:08" in got.output

    def test_put_filetype_conflicts_with_load(self, runner: CliRunner, adfs_image_filepath: Path):
        result = runner.invoke(
            cli,
            ["put", f"{adfs_image_filepath}:$.NEW", "-", "--filetype", "Text", "--load", "0x1900"],
            input="data",
        )
        assert result.exit_code != 0
        assert "cannot be combined" in result.output

    def test_put_filetype_on_dfs_errors(self, runner: CliRunner, dfs_image_filepath: Path):
        result = runner.invoke(
            cli,
            ["put", f"{dfs_image_filepath}:$.NEW", "-", "--filetype", "Text"],
            input="data",
        )
        assert result.exit_code != 0
        assert "filetype" in result.output

    @pytest.mark.parametrize("option", [("--filetype", "Text"), ("--datestamp", "2024-03-01")])
    def test_a_refused_put_does_not_delete_the_file(
        self, runner: CliRunner, dfs_image_filepath: Path, option
    ):
        before = dfs_image_filepath.read_bytes()
        result = runner.invoke(
            cli, ["put", "-f", f"{dfs_image_filepath}:$.HELLO", "-", *option], input="new"
        )
        assert result.exit_code != 0
        assert dfs_image_filepath.read_bytes() == before


class TestImportOverrides:
    def _host_tree(self, tmp_path: Path) -> Path:
        host = tmp_path / "host"
        host.mkdir()
        (host / "ONE").write_bytes(b"one")
        (host / "TWO").write_bytes(b"two")
        return host

    def test_import_datestamp_applies_to_all(self, runner: CliRunner, tmp_path: Path):
        from oaknut.adfs import ADFS, ADFS_L

        image = tmp_path / "imp.adl"
        with ADFS.create_file(image, ADFS_L, title="Imp"):
            pass
        host = self._host_tree(tmp_path)
        result = runner.invoke(
            cli, ["import", str(image), str(host), "--datestamp", "2024-03-01T14:22:08"]
        )
        assert result.exit_code == 0, result.output
        for name in ("ONE", "TWO"):
            got = _run(runner, "get-datestamp", "--as", "display", f"{image}:$.{name}")
            assert "2024-03-01" in got.output, name

    def test_import_filetype_on_dfs_fails_fast(self, runner: CliRunner, tmp_path: Path):
        from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS

        image = tmp_path / "imp.ssd"
        with DFS.create_file(image, ACORN_DFS_80T_SINGLE_SIDED, title="Imp"):
            pass
        host = self._host_tree(tmp_path)
        result = runner.invoke(cli, ["import", str(image), str(host), "--filetype", "Text"])
        assert result.exit_code != 0
        assert "filetype" in result.output


class TestEmptyColumnOmission:
    def test_dfs_display_drops_filetype_and_datestamp(
        self, runner: CliRunner, dfs_image_filepath: Path
    ):
        out = _run(runner, "ls", "--as", "display", "--detailed", f"{dfs_image_filepath}:$").output
        # DFS has neither capability, so both columns are empty for the whole
        # listing and vanish from the human table.
        assert "Filetype" not in out
        assert "Datestamp" not in out
        # Load/exec are real on DFS, so they stay.
        assert "Load" in out

    def test_tsv_keeps_columns_for_stable_schema(self, runner: CliRunner, dfs_image_filepath: Path):
        header = _run(
            runner, "ls", "--as", "tsv", "--detailed", f"{dfs_image_filepath}:$"
        ).output.splitlines()[0]
        assert "Filetype" in header and "Datestamp" in header

    def test_adfs_all_typed_listing_drops_load_exec(
        self, runner: CliRunner, adfs_typed_image_filepath: Path
    ):
        # Stamp the single file on a RISC OS disc (whose lens is type-date),
        # so the whole listing has no real load/exec to show.
        image = adfs_typed_image_filepath
        _run(runner, "set-filetype", f"{image}:$.Hello", "Obey")
        _run(runner, "set-datestamp", f"{image}:$.Hello", "2024-03-01T14:22:08")
        out = _run(runner, "ls", "--as", "display", "--detailed", f"{image}:$").output
        assert "Filetype" in out and "Datestamp" in out
        assert "Load" not in out and "Exec" not in out


class TestUnsupportedFilesystems:
    def test_dfs_set_filetype_errors_cleanly(self, runner: CliRunner, dfs_image_filepath: Path):
        result = _run(runner, "set-filetype", f"{dfs_image_filepath}:$.Hello", "Text")
        assert result.exit_code != 0
        assert "filetype" in result.output

    def test_dfs_get_datestamp_errors_cleanly(self, runner: CliRunner, dfs_image_filepath: Path):
        result = _run(runner, "get-datestamp", f"{dfs_image_filepath}:$.Hello")
        assert result.exit_code != 0
        assert "datestamp" in result.output


class TestAFS:
    # A linear hard-disc image: its AFS partition is a writable window
    # (an interleaved floppy partition is not).
    def test_set_get_datestamp_date_only(
        self, runner: CliRunner, partitioned_image_with_files: Path
    ):
        image = partitioned_image_with_files
        assert (
            _run(runner, "set-datestamp", f"{image}:afs:$.afsA", "2005-06-15T14:30:00").exit_code
            == 0
        )
        got = _run(runner, "get-datestamp", "--as", "display", f"{image}:afs:$.afsA")
        assert got.exit_code == 0, got.output
        assert "2005-06-15" in got.output
        # Day resolution: the time of day is not part of the rendering.
        assert "14:30" not in got.output

    def test_set_get_datestamp_on_directory(
        self, runner: CliRunner, partitioned_image_with_files: Path
    ):
        image = partitioned_image_with_files
        result = _run(runner, "set-datestamp", f"{image}:afs:$.GAMES", "2005-06-15T14:30:00")
        assert result.exit_code == 0, result.output
        got = _run(runner, "get-datestamp", "--as", "display", f"{image}:afs:$.GAMES")
        assert got.exit_code == 0, got.output
        assert "2005-06-15" in got.output

    def test_set_filetype_errors_cleanly(
        self, runner: CliRunner, partitioned_image_with_files: Path
    ):
        result = _run(runner, "set-filetype", f"{partitioned_image_with_files}:afs:$.afsA", "Text")
        assert result.exit_code != 0
        assert "filetype" in result.output

    def test_ls_shows_datestamp_and_keeps_addresses(
        self, runner: CliRunner, partitioned_image_with_files: Path
    ):
        image = partitioned_image_with_files
        _run(runner, "set-datestamp", f"{image}:afs:$.afsA", "2005-06-15T14:30:00")
        # Widen the terminal so the load/exec/datestamp columns are not
        # truncated to fit (AFS keeps all three).
        out = runner.invoke(
            cli,
            ["ls", "--as", "display", "--detailed", f"{image}:afs:$"],
            env={"COLUMNS": "240"},
        ).output
        assert "2005-06-15" in out
        # AFS keeps real load/exec addresses; the datestamp is a separate field.
        assert "0x" in out


class TestRawAddressesDeprecated:
    """--raw-addresses is a deprecated alias for --metadata-lens=addresses.

    Exercised on a RISC OS disc (lens type-date) so the alias visibly flips
    the default from decoding to raw addresses.
    """

    def _stamp(self, runner: CliRunner, image: Path) -> None:
        _run(runner, "set-filetype", f"{image}:$.Hello", "Obey")
        _run(runner, "set-datestamp", f"{image}:$.Hello", "2024-03-01T14:22:08")

    def test_ls_raw_shows_load_exec_not_decoded(
        self, runner: CliRunner, adfs_typed_image_filepath: Path
    ):
        self._stamp(runner, adfs_typed_image_filepath)
        result = runner.invoke(
            cli,
            [
                "ls",
                "--as",
                "display",
                "--detailed",
                "--raw-addresses",
                f"{adfs_typed_image_filepath}:$",
            ],
            env={"COLUMNS": "200"},
        )
        out = result.output
        assert "Load" in out and "Exec" in out
        assert "0xFFFFEB" in out  # the encoded load, shown as an address
        assert "Filetype" not in out  # not decoded
        assert "Datestamp" not in out
        assert "Obey" not in out

    def test_raw_addresses_warns_deprecation(
        self, runner: CliRunner, adfs_typed_image_filepath: Path
    ):
        result = runner.invoke(
            cli,
            ["ls", "--as", "display", "--raw-addresses", f"{adfs_typed_image_filepath}:$"],
            env={"COLUMNS": "200"},
        )
        assert "deprecated" in result.output
        assert "--metadata-lens=addresses" in result.output

    def test_raw_addresses_conflicts_with_type_date(
        self, runner: CliRunner, adfs_typed_image_filepath: Path
    ):
        result = runner.invoke(
            cli,
            [
                "ls",
                "--raw-addresses",
                "--metadata-lens",
                "type-date",
                f"{adfs_typed_image_filepath}:$",
            ],
        )
        assert result.exit_code != 0
        assert "conflicts" in result.output

    def test_stat_raw_shows_load_exec(self, runner: CliRunner, adfs_typed_image_filepath: Path):
        self._stamp(runner, adfs_typed_image_filepath)
        out = runner.invoke(
            cli,
            ["stat", "--as", "display", "--raw-addresses", f"{adfs_typed_image_filepath}:$.Hello"],
            env={"COLUMNS": "200"},
        ).output
        assert "Load" in out
        assert "Filetype" not in out and "Datestamp" not in out

    def test_env_var_sets_default(self, runner: CliRunner, adfs_typed_image_filepath: Path):
        # OAKNUT_DISC_RAW_ADDRESSES acts as the cross-command default.
        self._stamp(runner, adfs_typed_image_filepath)
        out = runner.invoke(
            cli,
            ["ls", "--as", "display", "--detailed", f"{adfs_typed_image_filepath}:$"],
            env={"COLUMNS": "200", "OAKNUT_DISC_RAW_ADDRESSES": "1"},
        ).output
        assert "Load" in out and "Exec" in out
        assert "Filetype" not in out and "Datestamp" not in out


class TestCopyDatestamps:
    """Copies keep each object's datestamp, directories included, unless
    ``--datestamp`` restamps everything written (RISC OS ``*Copy``'s S)."""

    def _image(self, runner, tmp_path, name):
        image_filepath = tmp_path / name
        assert _run(runner, "create", str(image_filepath), "--geometry", "e").exit_code == 0
        return image_filepath

    def _source(self, runner, tmp_path):
        image_filepath = self._image(runner, tmp_path, "source.adf")
        assert (
            _run(
                runner,
                "mkdir",
                "--datestamp",
                "1993-05-25T15:51:13",
                f"{image_filepath}:$.Games",
            ).exit_code
            == 0
        )
        host_filepath = tmp_path / "Elite"
        host_filepath.write_bytes(b"elite")
        result = _run(
            runner,
            "put",
            "--datestamp",
            "1994-06-01T09:30:00",
            f"{image_filepath}:$.Games.Elite",
            str(host_filepath),
        )
        assert result.exit_code == 0, result.output
        return image_filepath

    def _datestamp(self, runner, compound_path):
        got = _run(runner, "get-datestamp", "--as", "display", compound_path)
        assert got.exit_code == 0, got.output
        return got.output

    def test_cp_preserves_directory_datestamp(self, runner: CliRunner, tmp_path: Path):
        src = self._source(runner, tmp_path)
        dst = self._image(runner, tmp_path, "dest.adf")
        result = _run(runner, "cp", "-r", f"{src}:$.Games", f"{dst}:$.Games")
        assert result.exit_code == 0, result.output
        assert "1993-05-25T15:51:13" in self._datestamp(runner, f"{dst}:$.Games")
        assert "1994-06-01T09:30:00" in self._datestamp(runner, f"{dst}:$.Games.Elite")

    def test_cp_datestamp_restamps(self, runner: CliRunner, tmp_path: Path):
        src = self._source(runner, tmp_path)
        dst = self._image(runner, tmp_path, "dest.adf")
        result = _run(
            runner,
            "cp",
            "-r",
            "--datestamp",
            "2001-02-03T04:05:06",
            f"{src}:$.Games",
            f"{dst}:$.Games",
        )
        assert result.exit_code == 0, result.output
        assert "2001-02-03T04:05:06" in self._datestamp(runner, f"{dst}:$.Games")
        assert "2001-02-03T04:05:06" in self._datestamp(runner, f"{dst}:$.Games.Elite")

    def test_cp_datestamp_onto_dfs_errors(self, runner: CliRunner, tmp_path: Path):
        src = self._source(runner, tmp_path)
        dst = tmp_path / "dest.ssd"
        assert _run(runner, "create", str(dst)).exit_code == 0
        result = _run(runner, "cp", "--datestamp", "now", f"{src}:$.Games.Elite", f"{dst}:$.ELITE")
        assert result.exit_code != 0
        assert "datestamp" in result.output

    def test_gather_preserves_directory_datestamp(self, runner: CliRunner, tmp_path: Path):
        src = self._source(runner, tmp_path)
        dst = self._image(runner, tmp_path, "dest.adf")
        result = _run(runner, "gather", str(dst), str(src))
        assert result.exit_code == 0, result.output
        listing = _run(runner, "ls", "--as", "json", f"{dst}:$").output
        (landed,) = [r["name"] for r in json.loads(listing)["reports"]["entries"]["rows"]]
        assert "1993-05-25T15:51:13" in self._datestamp(runner, f"{dst}:$.{landed}.Games")

    def test_gather_datestamp_restamps(self, runner: CliRunner, tmp_path: Path):
        src = self._source(runner, tmp_path)
        dst = self._image(runner, tmp_path, "dest.adf")
        result = _run(runner, "gather", "--datestamp", "2001-02-03T04:05:06", str(dst), str(src))
        assert result.exit_code == 0, result.output
        listing = _run(runner, "ls", "--as", "json", f"{dst}:$").output
        (landed,) = [r["name"] for r in json.loads(listing)["reports"]["entries"]["rows"]]
        assert "2001-02-03T04:05:06" in self._datestamp(runner, f"{dst}:$.{landed}")
        assert "2001-02-03T04:05:06" in self._datestamp(runner, f"{dst}:$.{landed}.Games.Elite")


class TestHostDatestamps:
    """Datestamps cross the host boundary as mtimes (naive read as UTC)."""

    def _source(self, runner, tmp_path):
        return TestCopyDatestamps()._source(runner, tmp_path)

    def test_export_sets_host_mtimes(self, runner: CliRunner, tmp_path: Path):
        from oaknut.file import host_datestamp

        src = self._source(runner, tmp_path)
        out_dirpath = tmp_path / "out"
        result = _run(runner, "export", str(src), str(out_dirpath))
        assert result.exit_code == 0, result.output
        assert host_datestamp(out_dirpath / "Games").isoformat() == "1993-05-25T15:51:13"
        assert host_datestamp(out_dirpath / "Games" / "Elite").isoformat() == "1994-06-01T09:30:00"

    def test_get_sets_host_mtime(self, runner: CliRunner, tmp_path: Path):
        from oaknut.file import host_datestamp

        src = self._source(runner, tmp_path)
        host_filepath = tmp_path / "Elite.out"
        result = _run(runner, "get", f"{src}:$.Games.Elite", str(host_filepath))
        assert result.exit_code == 0, result.output
        assert host_datestamp(host_filepath).isoformat() == "1994-06-01T09:30:00"

    def _host_tree(self, tmp_path):
        from datetime import datetime

        from oaknut.file import set_host_datestamp

        host_dirpath = tmp_path / "host"
        (host_dirpath / "Games").mkdir(parents=True)
        (host_dirpath / "Games" / "Elite").write_bytes(b"elite")
        set_host_datestamp(host_dirpath / "Games" / "Elite", datetime(1989, 8, 9, 10, 11, 12))
        set_host_datestamp(host_dirpath / "Games", datetime(1988, 3, 4, 5, 6, 7))
        return host_dirpath

    def _blank(self, runner, tmp_path):
        image_filepath = tmp_path / "dest.adf"
        assert _run(runner, "create", str(image_filepath), "--geometry", "e").exit_code == 0
        return image_filepath

    def test_import_takes_host_mtimes(self, runner: CliRunner, tmp_path: Path):
        image_filepath = self._blank(runner, tmp_path)
        result = _run(runner, "import", str(image_filepath), str(self._host_tree(tmp_path)))
        assert result.exit_code == 0, result.output
        dir_when = _run(runner, "get-datestamp", "--as", "display", f"{image_filepath}:$.Games")
        assert "1988-03-04T05:06:07" in dir_when.output
        file_when = _run(
            runner, "get-datestamp", "--as", "display", f"{image_filepath}:$.Games.Elite"
        )
        assert "1989-08-09T10:11:12" in file_when.output

    def test_import_datestamp_restamps_directories_too(self, runner: CliRunner, tmp_path: Path):
        image_filepath = self._blank(runner, tmp_path)
        result = _run(
            runner,
            "import",
            "--datestamp",
            "2001-02-03T04:05:06",
            str(image_filepath),
            str(self._host_tree(tmp_path)),
        )
        assert result.exit_code == 0, result.output
        dir_when = _run(runner, "get-datestamp", "--as", "display", f"{image_filepath}:$.Games")
        assert "2001-02-03T04:05:06" in dir_when.output

    def test_put_takes_host_mtime(self, runner: CliRunner, tmp_path: Path):
        image_filepath = self._blank(runner, tmp_path)
        host_filepath = self._host_tree(tmp_path) / "Games" / "Elite"
        result = _run(runner, "put", f"{image_filepath}:$.Elite", str(host_filepath))
        assert result.exit_code == 0, result.output
        got = _run(runner, "get-datestamp", "--as", "display", f"{image_filepath}:$.Elite")
        assert "1989-08-09T10:11:12" in got.output

    def test_put_load_exec_keeps_addresses(self, runner: CliRunner, tmp_path: Path):
        image_filepath = self._blank(runner, tmp_path)
        host_filepath = self._host_tree(tmp_path) / "Games" / "Elite"
        result = _run(
            runner,
            "put",
            "--load",
            "0x1900",
            "--exec",
            "0x8023",
            f"{image_filepath}:$.Elite",
            str(host_filepath),
        )
        assert result.exit_code == 0, result.output
        got = _run(runner, "get-load", "--as", "tsv", f"{image_filepath}:$.Elite")
        assert got.output.strip() == str(0x1900)  # machine output is decimal
        got = _run(runner, "get-datestamp", "--as", "tsv", f"{image_filepath}:$.Elite")
        assert got.output.strip() == ""  # the host mtime did not displace it


class TestNewFilesAreStamped:
    """A file written with no addresses is stamped as RISC OS stamps a file
    it saves: Data, dated now. Issue #99."""

    def test_put_from_stdin_onto_riscos_disc(self, runner: CliRunner, tmp_path: Path):
        image_filepath = tmp_path / "dest.adf"
        assert _run(runner, "create", str(image_filepath), "--geometry", "e").exit_code == 0
        result = runner.invoke(cli, ["put", f"{image_filepath}:$.Piped", "-"], input=b"data")
        assert result.exit_code == 0, result.output
        got = _run(runner, "get-filetype", "--as", "display", f"{image_filepath}:$.Piped")
        assert "Data" in got.output
        got = _run(runner, "get-datestamp", "--as", "tsv", f"{image_filepath}:$.Piped")
        assert got.output.strip()

    def test_put_from_stdin_onto_eight_bit_disc(self, runner: CliRunner, adfs_image_filepath: Path):
        result = runner.invoke(cli, ["put", f"{adfs_image_filepath}:$.Piped", "-"], input=b"x")
        assert result.exit_code == 0, result.output
        got = _run(runner, "get-load", "--as", "tsv", f"{adfs_image_filepath}:$.Piped")
        assert got.output.strip() == "0"
