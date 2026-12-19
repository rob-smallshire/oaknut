"""Building an AFS disc with every date chosen, so a rebuild is identical."""

from __future__ import annotations

import datetime
from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.afs import AFS
from oaknut.disc.cli import cli


def _run(*args, input=None, exit_code=0):
    result = CliRunner().invoke(cli, [str(a) for a in args], input=input)
    assert result.exit_code == exit_code, result.output
    return result.output


@pytest.fixture
def adfs_hard_disc_filepath(tmp_path: Path) -> Path:
    filepath = tmp_path / "server.dat"
    _run("create", filepath, "--geometry", "capacity=10MB", "--title", "Server")
    return filepath


_INIT = ("--disc-name", "L3DATA", "--user", "Fred:1MB", "--emplace", "Library")


def test_afs_init_dates_everything_it_creates(adfs_hard_disc_filepath: Path):
    image = adfs_hard_disc_filepath
    _run("afs", "init", image, *_INIT, "--datestamp", "1987-01-02")
    for name in ("Fred", "Passwords", "Library", "Library.CLOSE"):
        listing = _run("get-datestamp", f"{image}:afs:$.{name}")
        assert "1987-01-02" in listing, name


def test_afs_init_dates_the_partition_itself(adfs_hard_disc_filepath: Path):
    from oaknut.adfs import ADFS

    _run("afs", "init", adfs_hard_disc_filepath, *_INIT, "--datestamp", "1987-01-02")
    with ADFS.from_file(adfs_hard_disc_filepath) as adfs, adfs.open_afs_partition() as afs:
        assert afs.info_sector.date.date == datetime.date(1987, 1, 2)


def test_afs_init_refuses_a_date_afs_cannot_hold(adfs_hard_disc_filepath: Path):
    before = adfs_hard_disc_filepath.read_bytes()
    _run("afs", "init", adfs_hard_disc_filepath, *_INIT, "--datestamp", "1970-01-01", exit_code=2)
    assert adfs_hard_disc_filepath.read_bytes() == before


def test_create_file_takes_a_date(tmp_path: Path):
    filepath = tmp_path / "server.dat"
    with AFS.create_file(
        filepath,
        capacity="10MB",
        disc_name="L3DATA",
        date=datetime.date(1987, 1, 2),
        emplacements=["Library"],
    ) as afs:
        assert afs.info_sector.date.date == datetime.date(1987, 1, 2)
        stats = [entry.stat() for entry in (afs.root / "Library").iterdir()]
        assert {stat.date.date for stat in stats} == {datetime.date(1987, 1, 2)}


def test_put_takes_addresses_and_a_datestamp_on_afs(adfs_hard_disc_filepath: Path):
    """AFS keeps its date beside the addresses, so the two do not conflict."""
    image = adfs_hard_disc_filepath
    _run("afs", "init", image, *_INIT)
    _run(
        *("put", f"{image}:afs:$.Prog", "-", "--load", "0x1900", "--exec", "0x8023"),
        *("--datestamp", "1987-01-02"),
        input="data",
    )
    assert "1987-01-02" in _run("get-datestamp", f"{image}:afs:$.Prog")
    stat = _run("stat", "--as", "tsv", f"{image}:afs:$.Prog").splitlines()
    assert f"Load\t{0x1900}" in stat and f"Exec\t{0x8023}" in stat


@pytest.mark.parametrize("geometry", ["l", "e"])
def test_put_still_refuses_both_on_adfs(tmp_path: Path, geometry: str):
    """ADFS keeps the date in the addresses, so it can hold only one."""
    image = tmp_path / "disc.adf"
    _run("create", image, "--geometry", geometry)
    _run("put", f"{image}:$.Prog", "-", input="old")
    before = image.read_bytes()
    output = _run(
        *("put", "-f", f"{image}:$.Prog", "-", "--load", "0x1900", "--datestamp", "1987-01-02"),
        input="new",
        exit_code=2,
    )
    assert "cannot be combined" in output
    assert image.read_bytes() == before


def test_a_whole_build_does_not_depend_on_the_day(tmp_path: Path, monkeypatch):
    """Built on two different days, the images are identical."""

    def build(filepath: Path) -> bytes:
        _run("create", filepath, "--geometry", "capacity=10MB", "--title", "Server")
        _run("afs", "init", filepath, *_INIT, "--datestamp", "1987-01-02")
        _run("put", f"{filepath}:afs:$.Fred.A", "-", "--datestamp", "1987-01-02", input="a")
        _run("mkdir", f"{filepath}:afs:$.Fred.D", "--datestamp", "1987-01-02")
        _run("afs", "useradd", filepath, "Jane")
        _run("afs", "passwd", filepath, "Jane", "--password", "pw")
        return filepath.read_bytes()

    class LaterDate(datetime.date):
        @classmethod
        def today(cls):
            return datetime.date(2030, 5, 6)

    today = build(tmp_path / "today.dat")
    monkeypatch.setattr(datetime, "date", LaterDate)
    assert build(tmp_path / "later.dat") == today
