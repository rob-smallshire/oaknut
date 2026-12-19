"""Each filesystem says which directory a name with none given belongs in."""

from __future__ import annotations

import zipfile

import pytest
from oaknut.adfs import ADFS, ADFS_S
from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED, DFS
from oaknut.disc.mount import resolve_mount

from tests.fixtures import REFERENCE_IMAGES_DIRPATH

_L3FS_FILEPATH = REFERENCE_IMAGES_DIRPATH / "l3fs" / "l3fs-wfsinit.dat"


@pytest.fixture
def dfs_filepath(tmp_path):
    filepath = tmp_path / "blank.ssd"
    with DFS.create_file(filepath, ACORN_DFS_80T_SINGLE_SIDED, title="BLANK"):
        pass
    return filepath


def test_dfs_defaults_to_dollar_though_its_root_is_nameless(dfs_filepath):
    with resolve_mount(str(dfs_filepath)) as resolved:
        assert resolved.mount.path_root() == ""
        assert resolved.mount.default_directory() == "$"


def test_the_dfs_default_directory_need_not_exist(dfs_filepath):
    with resolve_mount(str(dfs_filepath)) as resolved:
        assert not resolved.mount.exists(resolved.mount.default_directory())


def test_the_dfs_default_is_not_the_current_directory(dfs_filepath):
    with resolve_mount(str(dfs_filepath)) as resolved:
        resolved.mount._dfs.change_directory("A")
        assert resolved.mount.default_directory() == "$"


def test_adfs_defaults_to_its_root(tmp_path):
    filepath = tmp_path / "blank.ads"
    with ADFS.create_file(str(filepath), ADFS_S, title="BLANK"):
        pass
    with resolve_mount(str(filepath)) as resolved:
        assert resolved.mount.default_directory() == "$"


def test_afs_defaults_to_its_root():
    with resolve_mount(f"{_L3FS_FILEPATH}:afs:") as resolved:
        assert resolved.mount.default_directory() == "$"


def test_zip_has_no_named_default(tmp_path):
    filepath = tmp_path / "archive.zip"
    with zipfile.ZipFile(filepath, "w") as archive:
        archive.writestr("File", b"x")
    with resolve_mount(str(filepath)) as resolved:
        assert resolved.mount.default_directory() == ""


def test_romfs_has_no_named_default():
    from oaknut.romfs.filesystem import _ROMFSMount

    assert _ROMFSMount.default_directory(object()) == ""
