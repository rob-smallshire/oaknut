"""disc export and import carry the title, boot option and directory metadata (#73)."""

from __future__ import annotations

import pytest
from click.testing import CliRunner
from oaknut.disc.cli import cli


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _run(runner, *args, data=None):
    result = runner.invoke(cli, list(args), input=data)
    assert result.exit_code == 0, result.output
    return result.output


def test_adfs_round_trip_through_the_host(runner: CliRunner, tmp_path):
    source = tmp_path / "source.adl"
    _run(runner, "create", str(source), "--title", "MyDisc")
    _run(runner, "mkdir", f"{source}:$.Games")
    _run(runner, "title", f"{source}:$.Games", "Space Games")
    _run(runner, "put", f"{source}:$.Games.Elite", "-", data=b"elite")
    _run(runner, "put", f"{source}:$.!BOOT", "-", data=b"*RUN Elite\r")
    _run(runner, "opt", str(source), "2")

    out = tmp_path / "out"
    _run(runner, "export", str(source), str(out))
    assert "TITLE=MyDisc" in (tmp_path / "out.inf").read_text()
    assert 'DIRTITLE="Space Games"' in (out / "Games.inf").read_text()
    assert "OPT4=2" in (out / "!BOOT.inf").read_text()

    dest = tmp_path / "dest.adl"
    _run(runner, "create", str(dest), "--title", "Other")
    _run(runner, "import", str(dest), str(out))
    assert _run(runner, "title", str(dest)).strip() == "MyDisc"
    assert _run(runner, "title", f"{dest}:$.Games").strip() == "Space Games"
    assert "2" in _run(runner, "opt", "--as", "tsv", str(dest))


def test_import_warns_on_a_crc_mismatch(runner: CliRunner, tmp_path):
    host_dirpath = tmp_path / "in"
    host_dirpath.mkdir()
    (host_dirpath / "F").write_bytes(b"hello")
    (host_dirpath / "F.inf").write_text("$.F 00000000 00000000 00000005 33 CRC32=00000000\n")
    dest = tmp_path / "dest.ssd"
    _run(runner, "create", str(dest))
    result = runner.invoke(cli, ["import", str(dest), str(host_dirpath)])
    assert result.exit_code == 0, result.output
    assert "CRC32 00000000 does not match" in result.output
    assert _run(runner, "cat", f"{dest}:$.F") == "hello"


def test_exporting_a_whole_afs_partition_writes_its_drive_file(tmp_path):
    """An AFS root has no directory entry, so no access to record."""
    from tests.fixtures import REFERENCE_IMAGES_DIRPATH

    image_filepath = REFERENCE_IMAGES_DIRPATH / "l3fs" / "l3fs-wfsinit.dat"
    result = CliRunner().invoke(cli, ["export", f"{image_filepath}:afs:", str(tmp_path / "out")])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "out" / "Passwords").is_file()
    assert "TITLE=" in (tmp_path / "out.inf").read_text()
