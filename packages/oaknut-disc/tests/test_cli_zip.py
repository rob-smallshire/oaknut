"""CLI browse of a ZIP archive — ZIP is a filesystem on the oaknut.filesystem axis.

A ZIP member may carry a filetype (from a ``,xxx`` filename suffix) but
no access bits, so its recovered metadata has ``access=None``. These
tests pin that the listing/stat/copy commands tolerate that rather than
crashing on ``Access(None)``.
"""

import zipfile

from click.testing import CliRunner
from oaknut.disc.cli import cli
from oaknut.exception import ExitCode


def _filetype_zip(tmp_path):
    archive_filepath = tmp_path / "riscos.zip"
    with zipfile.ZipFile(archive_filepath, "w") as archive:
        archive.writestr("Sprites,ff9", b"sprite data")  # filetype, no access bits
        archive.writestr("Docs/ReadMe,fff", b"hello")
    return archive_filepath


class TestBrowseZip:
    def test_identifies_as_zip(self, runner: CliRunner, tmp_path):
        result = runner.invoke(cli, ["identify", str(_filetype_zip(tmp_path))])
        assert result.exit_code == 0
        assert "zip" in result.output

    def test_ls_tolerates_absent_access_bits(self, runner: CliRunner, tmp_path):
        # Regression: a filetype-only member has access=None; ls must not
        # blow up building the Attr column.
        result = runner.invoke(cli, ["ls", str(_filetype_zip(tmp_path))])
        assert result.exit_code == 0, result.output
        assert "Sprites" in result.output
        assert "Docs" in result.output  # the synthesised directory

    def test_ls_descends_into_synthesised_directory(self, runner: CliRunner, tmp_path):
        result = runner.invoke(cli, ["ls", f"{_filetype_zip(tmp_path)}:Docs"])
        assert result.exit_code == 0, result.output
        assert "ReadMe" in result.output

    def test_stat_tolerates_absent_access_bits(self, runner: CliRunner, tmp_path):
        result = runner.invoke(cli, ["stat", f"{_filetype_zip(tmp_path)}:Sprites"])
        assert result.exit_code == 0, result.output

    def test_get_writes_member_and_metadata_sidecar(self, runner: CliRunner, tmp_path):
        zip_filepath = _filetype_zip(tmp_path)
        out = tmp_path / "Sprites"
        result = runner.invoke(cli, ["get", f"{zip_filepath}:Sprites", str(out)])
        assert result.exit_code == 0, result.output
        assert out.read_bytes() == b"sprite data"
        # The filetype is preserved in the .inf sidecar's load address.
        assert "FFFFF900" in out.with_suffix(".inf").read_text().upper()


class TestRiscOsPathView:
    """Paths into a ZIP are RISC OS paths, relative to the archive:
    ``Dir.File``, with a member's ``.`` shown as ``/``."""

    def test_member_dot_is_shown_as_slash(self, runner: CliRunner, tmp_path):
        archive_filepath = tmp_path / "plain.zip"
        with zipfile.ZipFile(archive_filepath, "w") as archive:
            archive.writestr("Docs/read.me", b"hello")
        result = runner.invoke(cli, ["ls", f"{archive_filepath}:Docs"])
        assert result.exit_code == 0, result.output
        assert "read/me" in result.output

    def test_cat_by_risc_os_path(self, runner: CliRunner, tmp_path):
        archive_filepath = tmp_path / "plain.zip"
        with zipfile.ZipFile(archive_filepath, "w") as archive:
            archive.writestr("Docs/read.me", b"hello")
        result = runner.invoke(cli, ["cat", f"{archive_filepath}:Docs.read/me"])
        assert result.exit_code == 0, result.output
        assert result.output == "hello"


def _run(runner: CliRunner, *args, input=None):
    result = runner.invoke(cli, [str(arg) for arg in args], input=input)
    assert result.exit_code == 0, result.output
    return result


def _bbc_disc(runner: CliRunner, tmp_path, name: str, files: dict[str, tuple[int, int]]):
    """A DFS image holding *files*: inner path -> (load, exec)."""
    image_filepath = tmp_path / name
    _run(runner, "create", image_filepath)
    for inner_path, (load_address, exec_address) in files.items():
        _run(
            runner,
            "put",
            f"{image_filepath}:{inner_path}",
            "-",
            "--load",
            hex(load_address),
            "--exec",
            hex(exec_address),
            input=inner_path,
        )
    return image_filepath


def _sparkfs(archive_filepath, member: str) -> tuple[int, int, int]:
    from oaknut.zip import parse_sparkfs_extra

    with zipfile.ZipFile(archive_filepath) as archive:
        meta = parse_sparkfs_extra(archive.getinfo(member).extra)
    return meta.load_address, meta.exec_address, meta.access


class TestWriteZip:
    """A ZIP is a writable destination: each command saves a RISC OS archive."""

    def test_create_makes_an_empty_archive(self, runner: CliRunner, tmp_path):
        archive_filepath = tmp_path / "new.zip"
        _run(runner, "create", archive_filepath)
        with zipfile.ZipFile(archive_filepath) as archive:
            assert archive.namelist() == []

    def test_create_refuses_a_title(self, runner: CliRunner, tmp_path):
        result = runner.invoke(cli, ["create", str(tmp_path / "new.zip"), "--title", "X"])
        assert result.exit_code != 0
        assert "Traceback" not in result.output

    def test_put_into_an_existing_archive(self, runner: CliRunner, tmp_path):
        archive_filepath = _filetype_zip(tmp_path)
        _run(
            runner,
            "put",
            f"{archive_filepath}:Docs.New",
            "-",
            "--load",
            "0x1900",
            "--exec",
            "0x8023",
            input="new",
        )
        assert _sparkfs(archive_filepath, "Docs/New")[:2] == (0x1900, 0x8023)
        # The members already there survive.
        assert _run(runner, "cat", f"{archive_filepath}:Sprites").output == "sprite data"

    def test_cp_from_dfs_keeps_bbc_addresses(self, runner: CliRunner, tmp_path):
        disc_filepath = _bbc_disc(
            runner,
            tmp_path,
            "elite.ssd",
            {"$.ELITE": (0xFFFF1900, 0xFFFF8023), "B.LOADER": (0x0E00, 0x0E00)},
        )
        archive_filepath = tmp_path / "games.zip"
        _run(runner, "create", archive_filepath)
        _run(runner, "cp", "-r", f"{disc_filepath}:", f"{archive_filepath}:Elite.")
        assert _sparkfs(archive_filepath, "Elite/ELITE")[:2] == (0xFFFF1900, 0xFFFF8023)
        assert _sparkfs(archive_filepath, "Elite/B/LOADER")[:2] == (0x0E00, 0x0E00)

    def test_gather_collects_each_image_into_its_own_directory(self, runner: CliRunner, tmp_path):
        first = _bbc_disc(runner, tmp_path, "one.ssd", {"$.A": (0x1900, 0x1900)})
        second = _bbc_disc(runner, tmp_path, "two.ssd", {"$.B": (0x2000, 0x2000)})
        archive_filepath = tmp_path / "shelf.zip"
        _run(runner, "create", archive_filepath)
        _run(runner, "gather", archive_filepath, first, second)
        with zipfile.ZipFile(archive_filepath) as archive:
            assert {"one/A", "two/B"} <= set(archive.namelist())
        assert _sparkfs(archive_filepath, "two/B")[:2] == (0x2000, 0x2000)

    def test_gather_keeps_both_sides_of_a_double_sided_disc(self, runner: CliRunner, tmp_path):
        game = _bbc_disc(
            runner,
            tmp_path,
            "game.dsd",
            {":0.$.FRONT": (0x1900, 0x8023), ":2.$.BACK": (0x3000, 0x3000)},
        )
        archive_filepath = tmp_path / "shelf.zip"
        _run(runner, "create", archive_filepath)
        _run(runner, "gather", archive_filepath, game)
        with zipfile.ZipFile(archive_filepath) as archive:
            assert {"game/0/FRONT", "game/2/BACK"} <= set(archive.namelist())
        assert _sparkfs(archive_filepath, "game/0/FRONT")[:2] == (0x1900, 0x8023)
        assert _sparkfs(archive_filepath, "game/2/BACK")[:2] == (0x3000, 0x3000)

    def test_gather_one_side_of_a_double_sided_disc(self, runner: CliRunner, tmp_path):
        game = _bbc_disc(
            runner,
            tmp_path,
            "game.dsd",
            {":0.$.FRONT": (0x1900, 0x8023), ":2.$.BACK": (0x3000, 0x3000)},
        )
        archive_filepath = tmp_path / "shelf.zip"
        _run(runner, "create", archive_filepath)
        _run(runner, "gather", archive_filepath, f"{game}::2")
        with zipfile.ZipFile(archive_filepath) as archive:
            names = set(archive.namelist())
        assert "game/BACK" in names
        assert not any("FRONT" in name for name in names)

    def test_find_on_an_archive_emits_riscos_paths(self, runner: CliRunner, tmp_path):
        archive_filepath = tmp_path / "shelf.zip"
        _run(runner, "create", archive_filepath)
        _run(runner, "mkdir", f"{archive_filepath}:Docs")
        _run(runner, "put", f"{archive_filepath}:Docs.Readme", "-", input="x")
        result = _run(runner, "find", f"{archive_filepath}:Readme", "--as", "tsv")
        paths = [line for line in result.output.splitlines() if not line.startswith("#")]
        assert paths == ["Docs.Readme"]

    def test_mkdir_mv_rm(self, runner: CliRunner, tmp_path):
        archive_filepath = tmp_path / "edit.zip"
        _run(runner, "create", archive_filepath)
        _run(runner, "mkdir", f"{archive_filepath}:Dir")
        _run(runner, "put", f"{archive_filepath}:File", "-", input="x")
        _run(runner, "mv", f"{archive_filepath}:File", f"{archive_filepath}:Dir.Moved")
        _run(runner, "put", f"{archive_filepath}:Gone", "-", input="y")
        _run(runner, "rm", f"{archive_filepath}:Gone")
        with zipfile.ZipFile(archive_filepath) as archive:
            assert sorted(archive.namelist()) == ["Dir/", "Dir/Moved"]

    def test_chmod_and_set_load(self, runner: CliRunner, tmp_path):
        archive_filepath = _filetype_zip(tmp_path)
        _run(runner, "chmod", f"{archive_filepath}:Sprites", "LWR/R")
        _run(runner, "set-load", f"{archive_filepath}:Sprites", "0x8000")
        load_address, _exec_address, access = _sparkfs(archive_filepath, "Sprites")
        assert load_address == 0x8000
        assert access == 0x1B

    def test_failed_command_leaves_the_archive_unchanged(self, runner: CliRunner, tmp_path):
        archive_filepath = _filetype_zip(tmp_path)
        before = archive_filepath.read_bytes()
        result = runner.invoke(cli, ["put", f"{archive_filepath}:No.Such.Dir", "-"], input="x")
        assert result.exit_code != 0
        assert archive_filepath.read_bytes() == before

    def test_reading_leaves_the_archive_unchanged(self, runner: CliRunner, tmp_path):
        archive_filepath = _filetype_zip(tmp_path)
        before = archive_filepath.read_bytes()
        _run(runner, "ls", archive_filepath)
        assert archive_filepath.read_bytes() == before


class TestUnsafeNamesOnTheCommandLine:
    """Names a ZIP must not hold are refused with a usage error, not a crash."""

    def test_put_of_an_unsafe_name(self, runner: CliRunner, tmp_path):
        archive_filepath = tmp_path / "w.zip"
        _run(runner, "create", archive_filepath)
        for path in ["//", "^", "$"]:
            result = runner.invoke(cli, ["put", f"{archive_filepath}:{path}", "-"], input="x")
            assert result.exit_code == int(ExitCode.USAGE), (path, result.output)
            assert isinstance(result.exception, SystemExit), (path, result.exception)
        with zipfile.ZipFile(archive_filepath) as archive:
            assert archive.namelist() == []

    def test_put_under_a_missing_directory(self, runner: CliRunner, tmp_path):
        archive_filepath = tmp_path / "w.zip"
        _run(runner, "create", archive_filepath)
        for path in ["^.Evil", "Nope.^.Evil", "Nope.File"]:
            result = runner.invoke(cli, ["put", f"{archive_filepath}:{path}", "-"], input="x")
            assert result.exit_code != 0, path
            # Rendered by the CLI's error boundary, not escaping as a crash.
            assert isinstance(result.exception, SystemExit), (path, result.exception)
