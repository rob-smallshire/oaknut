"""The mount-level copy API: datestamps are preserved, or restamped on request.

Exercised against real ADFS, AFS and DFS mounts, opened through the
filesystem registry as any client would open them.
"""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from datetime import datetime

import pytest
from oaknut.adfs import ADFS, ADFS_E, ADFS_S
from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS
from oaknut.filesystem import (
    CopyError,
    apply_copy,
    create_filesystem,
    plan_copy,
    reader_for,
    region_reader,
)

from tests.fixtures import REFERENCE_IMAGES_DIRPATH  # noqa: E402

_L3FS_DAT = REFERENCE_IMAGES_DIRPATH / "l3fs" / "l3fs-wfsinit.dat"

_DIR_WHEN = datetime(1993, 5, 25, 15, 51, 13, 90_000)
_FILE_WHEN = datetime(1994, 6, 1, 9, 30, 0)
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


@contextmanager
def _dfs_mount(image_filepath, *, writable=False):
    filesystem = create_filesystem("acorn-dfs")
    with reader_for(image_filepath, writable=writable) as reader:
        yield filesystem.open(reader, filesystem.probe(reader).geometry)


def _source_image(tmp_path):
    """A RISC OS disc holding $.Games (dated) containing a dated file."""
    image_filepath = tmp_path / "source.adf"
    with ADFS.create_file(str(image_filepath), ADFS_E, title="SOURCE") as adfs:
        (adfs.root / "Games").mkdir(datestamp=_DIR_WHEN)
        (adfs.root / "Games" / "Elite").write_bytes(b"elite")
    with _adfs_mount(image_filepath, writable=True) as mount:
        mount.set_datestamp("$.Games.Elite", _FILE_WHEN)
    return image_filepath


def _blank_e(tmp_path, name="dest.adf"):
    image_filepath = tmp_path / name
    with ADFS.create_file(str(image_filepath), ADFS_E, title="DEST"):
        pass
    return image_filepath


def _copy(src_mount, src_path, dst_mount, dst_path, **apply_options):
    plan = plan_copy(src_mount, src_path, dst_mount, dst_path, recursive=True)
    apply_copy(plan, dst_mount, **apply_options)


class TestPreserve:
    def test_directory_and_file_keep_their_datestamps(self, tmp_path):
        dest_filepath = _blank_e(tmp_path)
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            _copy(src, "$.Games", dst, "$.Games")
            assert dst.datestamp("$.Games") == _DIR_WHEN
            assert dst.datestamp("$.Games.Elite") == _FILE_WHEN

    def test_copy_into_directory_keeps_copied_directory_datestamp(self, tmp_path):
        dest_filepath = _blank_e(tmp_path)
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            plan = plan_copy(src, "$.Games", dst, "$.Archive", into_directory=True, recursive=True)
            apply_copy(plan, dst)
            assert dst.datestamp("$.Archive.Games") == _DIR_WHEN
            # The container stands for no source directory: it is new.
            assert dst.datestamp("$.Archive") != _DIR_WHEN

    def test_merging_into_existing_directory_takes_source_datestamp(self, tmp_path):
        dest_filepath = _blank_e(tmp_path)
        with ADFS.from_file(dest_filepath) as adfs:
            (adfs.root / "Games").mkdir(datestamp=_RESTAMP)
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            # Copying into $ lands on the existing $.Games and merges with it.
            plan = plan_copy(src, "$.Games", dst, "$", into_directory=True, recursive=True)
            apply_copy(plan, dst)
            assert dst.datestamp("$.Games") == _DIR_WHEN
            assert dst.datestamp("$.Games.Elite") == _FILE_WHEN

    def test_undated_source_directory_is_new_at_destination(self, tmp_path):
        source_filepath = tmp_path / "plain.ads"
        with ADFS.create_file(str(source_filepath), ADFS_S, title="PLAIN") as adfs:
            (adfs.root / "Games").mkdir()  # 8-bit ADFS: no directory datestamp
        dest_filepath = _blank_e(tmp_path)
        before = datetime.now()
        with (
            _adfs_mount(source_filepath) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            _copy(src, "$.Games", dst, "$.Games")
            assert dst.datestamp("$.Games") >= before.replace(microsecond=0)

    def test_adfs_to_afs_keeps_directory_date(self, tmp_path):
        afs_filepath = tmp_path / "l3fs.dat"
        shutil.copy(_L3FS_DAT, afs_filepath)
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _afs_mount(afs_filepath, writable=True) as dst,
        ):
            _copy(src, "$.Games", dst, "$.Games")
            assert dst.datestamp("$.Games") == datetime(1993, 5, 25)  # AFS keeps the day
            assert dst.datestamp("$.Games.Elite") == datetime(1994, 6, 1)

    def test_afs_to_adfs_keeps_directory_date(self, tmp_path):
        afs_filepath = tmp_path / "l3fs.dat"
        shutil.copy(_L3FS_DAT, afs_filepath)
        with _afs_mount(afs_filepath, writable=True) as afs:
            afs.make_directory("$.DATED", datestamp=datetime(1989, 7, 4))
        dest_filepath = _blank_e(tmp_path)
        with (
            _afs_mount(afs_filepath) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            _copy(src, "$.DATED", dst, "$.DATED")
            assert dst.datestamp("$.DATED") == datetime(1989, 7, 4)


class TestRestamp:
    def test_restamps_every_object_written(self, tmp_path):
        dest_filepath = _blank_e(tmp_path)
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            plan = plan_copy(src, "$.Games", dst, "$.Archive", into_directory=True, recursive=True)
            apply_copy(plan, dst, datestamp=_RESTAMP)
            assert dst.datestamp("$.Archive") == _RESTAMP
            assert dst.datestamp("$.Archive.Games") == _RESTAMP
            assert dst.datestamp("$.Archive.Games.Elite") == _RESTAMP

    def test_restamp_keeps_the_filetype(self, tmp_path):
        source_filepath = _source_image(tmp_path)
        with _adfs_mount(source_filepath, writable=True) as mount:
            mount.set_filetype("$.Games.Elite", 0xFFB)
        dest_filepath = _blank_e(tmp_path)
        with (
            _adfs_mount(source_filepath) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            _copy(src, "$.Games", dst, "$.Games", datestamp=_RESTAMP)
            assert dst.filetype("$.Games.Elite") == 0xFFB

    def test_restamp_onto_dfs_is_refused_before_writing(self, tmp_path):
        dfs_filepath = tmp_path / "dest.ssd"
        with DFS.create_file(dfs_filepath, title="DEST"):
            pass
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _dfs_mount(dfs_filepath, writable=True) as dst,
        ):
            plan = plan_copy(src, "$.Games.Elite", dst, "$.ELITE")
            with pytest.raises(CopyError):
                apply_copy(plan, dst, datestamp=_RESTAMP)
            assert not dst.exists("$.ELITE")


class TestPlan:
    def test_non_recursive_directory_match_is_skipped(self, tmp_path):
        dest_filepath = _blank_e(tmp_path)
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            plan = plan_copy(src, "$.*", dst, "$.Out", into_directory=True)
            assert plan.skipped == ["$.Games"]

    def test_missing_source_is_a_copy_error(self, tmp_path):
        dest_filepath = _blank_e(tmp_path)
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _adfs_mount(dest_filepath, writable=True) as dst,
        ):
            with pytest.raises(CopyError):
                plan_copy(src, "$.Nothing", dst, "$.Nothing")


class _TypedUndatedSource:
    """A one-file source with a filetype but no datestamp (like a ZIP member
    named with a ``,xxx`` suffix)."""

    def path_root(self) -> str:
        return ""

    def default_directory(self) -> str:
        return ""

    def join(self, parent: str, leaf: str) -> str:
        return f"{parent}.{leaf}" if parent else leaf

    def exists(self, path: str) -> bool:
        return path == "Prog"

    def stat(self, path: str):
        from types import SimpleNamespace

        return SimpleNamespace(name="Prog", is_dir=False)

    def read_bytes(self, path: str) -> bytes:
        return b"\r\x00\x0a"

    def filetype(self, path: str) -> int:
        return 0xFFB

    def set_filetype(self, path: str, filetype: int) -> None:
        raise NotImplementedError


class TestTypedUndatedSource:
    def test_copy_keeps_type_and_is_dated_as_new(self, tmp_path):
        from oaknut.filesystem import Filetyped

        source = _TypedUndatedSource()
        assert isinstance(source, Filetyped)
        dest_filepath = _blank_e(tmp_path)
        before = datetime.now().replace(microsecond=0)
        with _adfs_mount(dest_filepath, writable=True) as dst:
            plan = plan_copy(source, "Prog", dst, "$.Prog")
            apply_copy(plan, dst)
            assert dst.filetype("$.Prog") == 0xFFB
            # Dated as new — not the 1900 epoch a bare filetype would imply.
            assert dst.datestamp("$.Prog") >= before


class TestUnusedDfsDollar:
    """``$`` is a directory destination on a DFS disc with no files in it."""

    def test_a_file_copied_to_dollar_keeps_its_name(self, tmp_path):
        dest_filepath = tmp_path / "dest.ssd"
        with DFS.create_file(dest_filepath, ACORN_DFS_80T_SINGLE_SIDED, title="DST"):
            pass
        with (
            _adfs_mount(_source_image(tmp_path)) as src,
            _dfs_mount(dest_filepath, writable=True) as dst,
        ):
            assert not dst.exists("$")
            _copy(src, "$.Games.Elite", dst, "$")
            assert dst.read_bytes("$.Elite") == b"elite"
