"""Copying between a mount and the host: datestamps travel as mtimes.

Exercised against real ADFS and AFS mounts, opened through the filesystem
registry. A naive Acorn datestamp maps to a host mtime read as UTC.
"""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from datetime import datetime, timezone

from oaknut.adfs import ADFS, ADFS_E, ADFS_S
from oaknut.file import MetaFormat, format_trad_inf_line, host_datestamp, set_host_datestamp
from oaknut.filesystem import (
    create_filesystem,
    export_host_tree,
    import_host_tree,
    reader_for,
    region_reader,
)

from tests.fixtures import REFERENCE_IMAGES_DIRPATH  # noqa: E402

_L3FS_DAT = REFERENCE_IMAGES_DIRPATH / "l3fs" / "l3fs-wfsinit.dat"

_DIR_WHEN = datetime(1993, 5, 25, 15, 51, 13, 90_000)
_FILE_WHEN = datetime(1994, 6, 1, 9, 30, 0)
_HOST_DIR_WHEN = datetime(1988, 3, 4, 5, 6, 7)
_HOST_FILE_WHEN = datetime(1989, 8, 9, 10, 11, 12)
_RESTAMP = datetime(2001, 2, 3, 4, 5, 6)


@contextmanager
def _adfs_mount(image_filepath, *, writable=False):
    filesystem = create_filesystem("adfs")
    with reader_for(image_filepath, writable=writable) as reader:
        yield filesystem.open(reader, filesystem.probe(reader).geometry)


@contextmanager
def _afs_mount(image_filepath, *, writable=False):
    with reader_for(image_filepath, writable=writable) as reader:
        identification = create_filesystem("adfs").probe(reader)
        region = identification.reserved_regions[0]
        afs_reader = region_reader(
            reader, identification.geometry, region.start_sector, region.num_sectors
        )
        yield create_filesystem("afs").open(afs_reader)


def _blank(tmp_path, fmt=ADFS_E, name="dest.adf"):
    image_filepath = tmp_path / name
    with ADFS.create_file(str(image_filepath), fmt, title="DEST"):
        pass
    return image_filepath


def _dated_image(tmp_path):
    image_filepath = tmp_path / "source.adf"
    with ADFS.create_file(str(image_filepath), ADFS_E, title="SOURCE") as adfs:
        (adfs.root / "Games").mkdir(datestamp=_DIR_WHEN)
        (adfs.root / "Games" / "Elite").write_bytes(b"elite")
    with _adfs_mount(image_filepath, writable=True) as mount:
        mount.set_datestamp("$.Games.Elite", _FILE_WHEN)
    return image_filepath


def _write_inf(data_filepath, load_address, exec_address):
    """Write a traditional INF sidecar beside *data_filepath*."""
    parent_when = host_datestamp(data_filepath.parent)
    line = format_trad_inf_line(data_filepath.name, load_address, exec_address, 5, 0x03)
    (data_filepath.parent / f"{data_filepath.name}.inf").write_text(line + "\n")
    set_host_datestamp(data_filepath.parent, parent_when)  # adding the sidecar touched it


def _host_tree(tmp_path):
    """A host directory ``Games`` (dated) holding a bare file ``Elite`` (dated)."""
    host_dirpath = tmp_path / "host"
    games_dirpath = host_dirpath / "Games"
    games_dirpath.mkdir(parents=True)
    elite_filepath = games_dirpath / "Elite"
    elite_filepath.write_bytes(b"elite")
    set_host_datestamp(elite_filepath, _HOST_FILE_WHEN)
    set_host_datestamp(games_dirpath, _HOST_DIR_WHEN)
    return host_dirpath


class TestExport:
    def test_datestamps_become_host_mtimes(self, tmp_path):
        out_dirpath = tmp_path / "out"
        with _adfs_mount(_dated_image(tmp_path)) as mount:
            export_host_tree(mount, "$", out_dirpath, meta_format=MetaFormat.INF_TRAD)
        assert host_datestamp(out_dirpath / "Games" / "Elite") == _FILE_WHEN
        assert host_datestamp(out_dirpath / "Games") == _DIR_WHEN

    def test_addresses_lens_takes_no_date_from_load_exec(self, tmp_path):
        out_dirpath = tmp_path / "out"
        before = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        with _adfs_mount(_dated_image(tmp_path)) as mount:
            export_host_tree(
                mount, "$", out_dirpath, meta_format=MetaFormat.INF_TRAD, typed_metadata=False
            )
        assert host_datestamp(out_dirpath / "Games" / "Elite") >= before

    def test_afs_date_becomes_host_mtime(self, tmp_path):
        afs_filepath = tmp_path / "l3fs.dat"
        shutil.copy(_L3FS_DAT, afs_filepath)
        with _afs_mount(afs_filepath, writable=True) as mount:
            mount.make_directory("$.DATED", datestamp=datetime(1989, 7, 4))
            mount.write_bytes("$.DATED.FILE", b"x")
            mount.set_datestamp("$.DATED.FILE", datetime(1990, 1, 2))
        out_dirpath = tmp_path / "out"
        with _afs_mount(afs_filepath) as mount:
            export_host_tree(mount, "$.DATED", out_dirpath, meta_format=MetaFormat.INF_TRAD)
        assert host_datestamp(out_dirpath / "FILE") == datetime(1990, 1, 2)
        assert host_datestamp(out_dirpath) == datetime(1989, 7, 4)


class TestImport:
    def test_bare_host_objects_take_host_mtimes(self, tmp_path):
        image_filepath = _blank(tmp_path)
        with _adfs_mount(image_filepath, writable=True) as mount:
            import_host_tree(mount, "$", _host_tree(tmp_path))
            assert mount.datestamp("$.Games") == _HOST_DIR_WHEN
            assert mount.datestamp("$.Games.Elite") == _HOST_FILE_WHEN
            assert mount.filetype("$.Games.Elite") == 0xFFD  # Data, as RISC OS gives

    def test_sidecar_addresses_are_not_displaced(self, tmp_path):
        host_dirpath = _host_tree(tmp_path)
        elite_filepath = host_dirpath / "Games" / "Elite"
        _write_inf(elite_filepath, 0x1900, 0x8023)
        image_filepath = _blank(tmp_path)
        with _adfs_mount(image_filepath, writable=True) as mount:
            import_host_tree(mount, "$", host_dirpath)
            meta = mount.acorn_meta("$.Games.Elite")
            assert (meta.load_address, meta.exec_address) == (0x1900, 0x8023)
            assert mount.datestamp("$.Games.Elite") is None

    def test_sidecar_datestamp_wins_over_host_mtime(self, tmp_path):
        from oaknut.file.datestamp import encode_datestamp

        host_dirpath = _host_tree(tmp_path)
        elite_filepath = host_dirpath / "Games" / "Elite"
        date_high, exec_word = encode_datestamp(_FILE_WHEN)
        _write_inf(elite_filepath, 0xFFFFFB00 | date_high, exec_word)
        image_filepath = _blank(tmp_path)
        with _adfs_mount(image_filepath, writable=True) as mount:
            import_host_tree(mount, "$", host_dirpath)
            assert mount.datestamp("$.Games.Elite") == _FILE_WHEN
            assert mount.filetype("$.Games.Elite") == 0xFFB

    def test_filetype_suffix_takes_date_from_host(self, tmp_path):
        host_dirpath = tmp_path / "host"
        host_dirpath.mkdir()
        suffixed_filepath = host_dirpath / "Prog,ffb"
        suffixed_filepath.write_bytes(b"\r\x00\x0a")
        set_host_datestamp(suffixed_filepath, _HOST_FILE_WHEN)
        image_filepath = _blank(tmp_path)
        with _adfs_mount(image_filepath, writable=True) as mount:
            import_host_tree(mount, "$", host_dirpath)
            assert mount.filetype("$.Prog") == 0xFFB
            assert mount.datestamp("$.Prog") == _HOST_FILE_WHEN

    def test_eight_bit_adfs_keeps_plain_addresses(self, tmp_path):
        image_filepath = _blank(tmp_path, ADFS_S, "dest.ads")
        with _adfs_mount(image_filepath, writable=True) as mount:
            import_host_tree(mount, "$", _host_tree(tmp_path))
            meta = mount.acorn_meta("$.Games.Elite")
            assert (meta.load_address, meta.exec_address) == (0, 0)
            dir_meta = mount.acorn_meta("$.Games")
            assert (dir_meta.load_address, dir_meta.exec_address) == (0, 0)

    def test_afs_keeps_addresses_and_host_date(self, tmp_path):
        host_dirpath = _host_tree(tmp_path)
        _write_inf(host_dirpath / "Games" / "Elite", 0x1900, 0x8023)
        afs_filepath = tmp_path / "l3fs.dat"
        shutil.copy(_L3FS_DAT, afs_filepath)
        with _afs_mount(afs_filepath, writable=True) as mount:
            import_host_tree(mount, "$", host_dirpath)
            meta = mount.acorn_meta("$.Games.Elite")
            assert (meta.load_address, meta.exec_address) == (0x1900, 0x8023)
            assert mount.datestamp("$.Games.Elite") == datetime(1989, 8, 9)
            assert mount.datestamp("$.Games") == datetime(1988, 3, 4)

    def test_restamp_applies_to_every_object(self, tmp_path):
        image_filepath = _blank(tmp_path)
        with _adfs_mount(image_filepath, writable=True) as mount:
            import_host_tree(mount, "$", _host_tree(tmp_path), datestamp=_RESTAMP)
            assert mount.datestamp("$.Games") == _RESTAMP
            assert mount.datestamp("$.Games.Elite") == _RESTAMP


class TestRoundTrip:
    def test_export_then_import_keeps_datestamps(self, tmp_path):
        out_dirpath = tmp_path / "out"
        with _adfs_mount(_dated_image(tmp_path)) as mount:
            export_host_tree(mount, "$", out_dirpath, meta_format=MetaFormat.INF_TRAD)
        image_filepath = _blank(tmp_path)
        with _adfs_mount(image_filepath, writable=True) as mount:
            import_host_tree(mount, "$", out_dirpath)
            assert mount.datestamp("$.Games") == _DIR_WHEN
            assert mount.datestamp("$.Games.Elite") == _FILE_WHEN


class TestImportWithoutAddresses:
    def test_data_with_no_metadata_is_stamped_as_new(self, tmp_path):
        from oaknut.file import AcornMeta
        from oaknut.filesystem import import_host_file

        image_filepath = _blank(tmp_path)
        with _adfs_mount(image_filepath, writable=True) as mount:
            import_host_file(mount, "$.Piped", b"data", AcornMeta())  # e.g. stdin
            assert mount.filetype("$.Piped") == 0xFFD
            assert mount.datestamp("$.Piped") is not None
