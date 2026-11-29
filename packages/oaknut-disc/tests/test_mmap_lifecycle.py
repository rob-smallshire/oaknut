"""Every mmap an image is opened through is closed when its ``with`` block exits (#38).

An ``mmap`` cannot be closed while any view it exported is alive, and on
Windows a mapping left open keeps the image file locked. Whatever opens
an image — the CLI's mounts, or a library's ``from_file`` /
``create_file`` — must leave no mapping open once its block exits,
however it exits. ``mmap.closed`` makes this checkable on every
platform.
"""

from __future__ import annotations

import mmap as mmap_module
import shutil

import pytest
from oaknut.adfs import ADFS, ADFS_E, ADFS_F, ADFS_L
from oaknut.afs import AFS
from oaknut.dfs import DFS
from oaknut.disc.mount import resolve_mount
from oaknut.file.exceptions import FilesystemClosedError
from oaknut.filesystem import reader_for

from tests.fixtures import REFERENCE_IMAGES_DIRPATH

_L3FS_DAT = REFERENCE_IMAGES_DIRPATH / "l3fs" / "l3fs-wfsinit.dat"


@pytest.fixture
def mappings(monkeypatch):
    """Every mmap created while the test runs."""
    created = []
    real_mmap = mmap_module.mmap

    def capturing_mmap(*args, **kwargs):
        mapping = real_mmap(*args, **kwargs)
        created.append(mapping)
        return mapping

    monkeypatch.setattr(mmap_module, "mmap", capturing_mmap)
    return created


def _assert_all_closed(mappings):
    assert mappings, "nothing was mapped"
    assert all(m.closed for m in mappings), "an mmap was left open"


@pytest.fixture
def images(tmp_path):
    """One writable image of each kind, by name."""
    paths = {}
    paths["dfs"] = tmp_path / "disc.ssd"
    with DFS.create_file(paths["dfs"], title="DFS") as dfs:
        dfs.path("$.HELLO").write_bytes(b"hello")
    for name, fmt in (("adfs-l", ADFS_L), ("adfs-e", ADFS_E), ("adfs-f", ADFS_F)):
        paths[name] = tmp_path / f"{name}.adf"
        with ADFS.create_file(paths[name], fmt, title="ADFS") as adfs:
            (adfs.root / "Games").mkdir()
            (adfs.root / "Games" / "Elite").write_bytes(b"elite")
    paths["hard"] = tmp_path / "l3fs.dat"
    shutil.copy(_L3FS_DAT, paths["hard"])
    shutil.copy(_L3FS_DAT.with_suffix(".dsc"), paths["hard"].with_suffix(".dsc"))
    return paths


_MOUNTS = [
    ("dfs", "", "$.NEW"),
    ("adfs-l", "", "$.Games.New"),
    ("adfs-e", "", "$.Games.New"),
    ("adfs-f", "", "$.Games.New"),
    ("hard", "adfs:", "$.New"),
    ("hard", "afs:", "$.New"),
]


@pytest.mark.parametrize(("image", "selector", "new_path"), _MOUNTS)
class TestResolvedMount:
    def test_writable_mount_closes_its_mapping(self, images, mappings, image, selector, new_path):
        with resolve_mount(f"{images[image]}:{selector}", writable=True) as resolved:
            mount = resolved.mount
            for entry in mount.iter_entries(mount.path_root()):
                if not entry.is_dir:
                    mount.read_bytes(entry.path)
            mount.write_bytes(new_path, b"new")
        _assert_all_closed(mappings)
        with resolve_mount(f"{images[image]}:{selector}") as resolved:
            assert resolved.mount.read_bytes(new_path) == b"new"

    def test_the_image_can_be_replaced_and_deleted_afterwards(
        self, images, image, selector, new_path, tmp_path
    ):
        # The user-visible symptom on Windows: a mapping left open locks the
        # file, so it can be neither replaced nor deleted.
        with resolve_mount(f"{images[image]}:{selector}", writable=True) as resolved:
            resolved.mount.write_bytes(new_path, b"new")
        replacement = tmp_path / "replacement"
        replacement.write_bytes(images[image].read_bytes())
        replacement.replace(images[image])
        images[image].unlink()

    def test_a_mount_used_after_its_block_refuses(self, images, image, selector, new_path):
        with resolve_mount(f"{images[image]}:{selector}", writable=True) as resolved:
            mount = resolved.mount
        with pytest.raises((ValueError, FilesystemClosedError)):
            mount.write_bytes(new_path, b"late")

    def test_an_exception_still_closes_the_mapping(
        self, images, mappings, image, selector, new_path
    ):
        with (
            pytest.raises(RuntimeError),
            resolve_mount(f"{images[image]}:{selector}", writable=True) as resolved,
        ):
            list(resolved.mount.iter_entries(resolved.mount.path_root()))
            raise RuntimeError("boom")
        _assert_all_closed(mappings)


class TestLibraryEntryPoints:
    def test_dfs_from_file(self, images, mappings):
        with DFS.from_file(images["dfs"]) as dfs:
            dfs.path("$.NEW").write_bytes(b"new")
        _assert_all_closed(mappings)

    @pytest.mark.parametrize("image", ["adfs-l", "adfs-e", "adfs-f", "hard"])
    def test_adfs_from_file(self, images, mappings, image):
        with ADFS.from_file(images[image]) as adfs:
            (adfs.root / "New").write_bytes(b"new")
            list(adfs.root.iterdir())
        _assert_all_closed(mappings)

    @pytest.mark.parametrize("fmt", [ADFS_L, ADFS_E, ADFS_F], ids=["L", "E", "F"])
    def test_adfs_create_file(self, tmp_path, mappings, fmt):
        with ADFS.create_file(tmp_path / "new.adf", fmt, title="New") as adfs:
            (adfs.root / "Dir").mkdir()
            (adfs.root / "Dir" / "File").write_bytes(b"file")
        _assert_all_closed(mappings)

    def test_adfs_hard_disc_create_file(self, tmp_path, mappings):
        with ADFS.create_file(tmp_path / "new.dat", capacity="10MB", title="Hard") as adfs:
            (adfs.root / "File").write_bytes(b"file")
        _assert_all_closed(mappings)

    def test_afs_from_file(self, images, mappings):
        with AFS.from_file(images["hard"]) as afs:
            (afs.root / "New").write_bytes(b"new")
        _assert_all_closed(mappings)

    def test_afs_create_file(self, tmp_path, mappings):
        with AFS.create_file(tmp_path / "new.dat", capacity="10MB", disc_name="New") as afs:
            (afs.root / "New").write_bytes(b"new")
        _assert_all_closed(mappings)

    def test_an_exception_still_closes_the_mapping(self, images, mappings):
        with pytest.raises(RuntimeError), ADFS.from_file(images["adfs-e"]) as adfs:
            list(adfs.root.iterdir())
            raise RuntimeError("boom")
        _assert_all_closed(mappings)


class TestReaderOwnership:
    def test_closing_the_owner_revokes_what_it_lent(self, images):
        reader = reader_for(images["dfs"], writable=True)
        lent = reader.buffer()
        window_lent = reader.window(0, 512).buffer()
        mapping = reader._closeables[0]
        reader.close()
        assert mapping.closed
        with pytest.raises(ValueError):
            lent[0]
        with pytest.raises(ValueError):
            window_lent[0]

    def test_an_unclosed_mount_does_not_keep_the_file_mapped(self, images):
        from oaknut.filesystem import create_filesystem

        filesystem = create_filesystem("adfs")
        with reader_for(images["adfs-e"], writable=True) as reader:
            mount = filesystem.open(reader, filesystem.probe(reader).geometry)
            list(mount.iter_entries(mount.path_root()))
            mapping = reader._closeables[0]
        assert mapping.closed

    def test_a_slice_a_borrower_keeps_is_reported_not_hidden(self, images):
        # The owner cannot revoke a slice cut from what it lent; that leak
        # must fail loudly, not leave the file locked.
        reader = reader_for(images["dfs"], writable=True)
        kept = reader.buffer()[0:16]
        with pytest.raises(BufferError):
            reader.close()
        kept.release()
        reader.close()
        assert all(closeable.closed for closeable in (reader._closeables or ()))

    def test_closing_a_window_closes_nothing(self, images):
        with reader_for(images["dfs"], writable=True) as reader:
            window = reader.window(0, 512)
            lent = window.buffer()
            window.close()
            assert lent[0] == lent[0]
