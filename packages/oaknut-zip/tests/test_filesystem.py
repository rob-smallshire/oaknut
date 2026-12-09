"""Tests for the ZIP filesystem extension on the oaknut.filesystem axis."""

import zipfile

import pytest
from oaknut.file import AcornMeta
from oaknut.filesystem import (
    Confidence,
    Mount,
    ReadOnlyFilesystemError,
    create_filesystem,
    filesystem_names,
    identify,
    reader_for,
)


def _make_zip(tmp_path):
    archive_filepath = tmp_path / "data.zip"
    with zipfile.ZipFile(archive_filepath, "w") as archive:
        archive.writestr("hello.txt", "hi there")
        archive.writestr("dir/inner.dat", b"\x00\x01\x02")
    return archive_filepath


class TestRegistration:
    def test_zip_registered(self):
        assert "zip" in filesystem_names()


class TestProbe:
    def test_identifies_zip(self, tmp_path):
        results = identify(_make_zip(tmp_path))
        assert results[0].filesystem == "zip"
        assert results[0].confidence is Confidence.CERTAIN

    def test_rejects_non_zip(self):
        assert identify(b"not a zip at all" + b"\x00" * 100) == []


class TestMount:
    def test_lists_and_reads_members(self, tmp_path):
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            assert isinstance(mount, Mount)
            from oaknut.filesystem import WildcardMatching

            assert isinstance(mount, WildcardMatching)
            assert mount.wildcard_syntax.chars == "*#"  # Acorn wildcards
            names = {entry.name for entry in mount.iter_entries("")}
            assert "hello/txt" in names
            assert mount.read_bytes("hello/txt") == b"hi there"
            assert mount.exists("dir.inner/dat")


def _make_filetyped_zip(tmp_path):
    archive_filepath = tmp_path / "riscos.zip"
    with zipfile.ZipFile(archive_filepath, "w") as archive:
        archive.writestr("Sprites,ff9", b"sprite data")
        archive.writestr("plain", b"no type here")
    return archive_filepath


class TestFiletypedLens:
    """A ZIP of RISC OS files is filetyped and prefers the type-date lens."""

    def _mount(self, tmp_path):
        filesystem = create_filesystem("zip")
        reader = reader_for(_make_filetyped_zip(tmp_path)).__enter__()
        return reader, filesystem.open(reader)

    def test_mount_is_filetyped_and_lensed(self, tmp_path):
        from oaknut.filesystem import Filetyped, Lens, MetadataLensed

        reader, mount = self._mount(tmp_path)
        try:
            assert isinstance(mount, Filetyped)
            assert isinstance(mount, MetadataLensed)
            assert mount.metadata_lens is Lens.TYPE_DATE
        finally:
            reader.__exit__(None, None, None)

    def test_filetype_decoded_from_metadata(self, tmp_path):
        reader, mount = self._mount(tmp_path)
        try:
            assert mount.filetype("Sprites") == 0xFF9
            assert mount.filetype("plain") is None
        finally:
            reader.__exit__(None, None, None)

    def test_set_filetype_is_read_only(self, tmp_path):
        reader, mount = self._mount(tmp_path)
        try:
            with pytest.raises(ReadOnlyFilesystemError):
                mount.set_filetype("Sprites", 0xFFF)
        finally:
            reader.__exit__(None, None, None)


class TestHierarchy:
    """iter_entries honours its path argument and the flat ZIP namespace is
    presented as a directory tree (synthesising directories the archive does
    not store explicitly)."""

    def test_root_lists_immediate_children_only(self, tmp_path):
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            root = {e.name: e for e in mount.iter_entries(mount.path_root())}
            # The root has the file and the synthesised directory — not the
            # nested member dir/inner.dat.
            assert set(root) == {"hello/txt", "dir"}
            assert root["dir"].is_dir
            assert not root["hello/txt"].is_dir

    def test_subdirectory_lists_its_own_children(self, tmp_path):
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            inner = list(mount.iter_entries("dir"))
            assert [e.name for e in inner] == ["inner/dat"]
            assert inner[0].path == "dir.inner/dat"

    def test_stat_root_and_nested(self, tmp_path):
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            assert mount.stat(mount.path_root()).is_dir
            assert mount.exists(mount.path_root())
            assert mount.stat("dir").is_dir
            inner = mount.stat("dir.inner/dat")
            assert not inner.is_dir
            assert inner.length == 3

    def test_recursive_walk_terminates(self, tmp_path):
        # Regression: iter_entries used to ignore its path argument and
        # return the whole archive, so a tree-walk recursed forever.
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            seen: list[str] = []

            def walk(path: str) -> None:
                for entry in mount.iter_entries(path):
                    seen.append(entry.path)
                    if entry.is_dir:
                        walk(entry.path)

            walk(mount.path_root())
            assert set(seen) == {"hello/txt", "dir", "dir.inner/dat"}


class TestReadOnly:
    """Every mutating operation refuses with ReadOnlyFilesystemError."""

    def test_mutations_raise_read_only(self, tmp_path):
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            with pytest.raises(ReadOnlyFilesystemError):
                mount.write_bytes("new.txt", b"data")
            with pytest.raises(ReadOnlyFilesystemError):
                mount.remove("hello.txt")
            with pytest.raises(ReadOnlyFilesystemError):
                mount.rename("hello.txt", "bye.txt")
            with pytest.raises(ReadOnlyFilesystemError):
                mount.set_acorn_meta("hello.txt", AcornMeta())


class TestMetadata:
    """Acorn metadata recovered by oaknut-zip surfaces through the mount."""

    def test_acorn_metadata_surfaces(self, tmp_path):
        from oaknut.filesystem import AcornMetadata

        archive_filepath = tmp_path / "meta.zip"
        with zipfile.ZipFile(archive_filepath, "w") as archive:
            # A RISC OS filename-encoded member: the ",ff9" suffix is a
            # Sprite filetype that oaknut-zip decodes and strips.
            archive.writestr("Sprite,ff9", b"sprite data")
        filesystem = create_filesystem("zip")
        with reader_for(archive_filepath) as reader:
            mount = filesystem.open(reader)
            assert isinstance(mount, AcornMetadata)
            names = {e.name for e in mount.iter_entries(mount.path_root())}
            assert "Sprite" in names  # the ,ff9 suffix is stripped
            assert mount.acorn_meta("Sprite").infer_filetype() == 0xFF9
            # The clean name addresses the underlying suffixed member.
            assert mount.read_bytes("Sprite") == b"sprite data"


class TestRiscOsPathView:
    """The mount presents the archive as RISC OS presents an image file:
    the archive itself is the top-level directory, with no root name of
    its own (member paths are relative), ``.`` between directories, and
    ``.`` and ``/`` swapped within a name."""

    def test_root_is_empty(self, tmp_path):
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            assert mount.path_root() == ""
            assert mount.join("", "dir") == "dir"
            assert mount.join("dir", "inner/dat") == "dir.inner/dat"
            assert mount.stat("dir").path == "dir"

    def test_dollar_is_an_ordinary_name(self, tmp_path):
        # A ZIP has no "$" root: a member really called "$/x" is the path
        # "x", distinct from a top-level "x".
        archive_filepath = tmp_path / "dollar.zip"
        with zipfile.ZipFile(archive_filepath, "w") as archive:
            archive.writestr("$/x", "inside dollar")
            archive.writestr("x", "top level")
        filesystem = create_filesystem("zip")
        with reader_for(archive_filepath) as reader:
            mount = filesystem.open(reader)
            assert mount.read_bytes("$.x") == b"inside dollar"
            assert mount.read_bytes("x") == b"top level"
            assert {e.name for e in mount.iter_entries("")} == {"$", "x"}

    def test_names_match_case_insensitively(self, tmp_path):
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            assert mount.read_bytes("DIR.Inner/Dat") == b"\x00\x01\x02"
            assert mount.stat("DIR").path == "dir"

    def test_missing_path_raises_file_not_found(self, tmp_path):
        filesystem = create_filesystem("zip")
        with reader_for(_make_zip(tmp_path)) as reader:
            mount = filesystem.open(reader)
            assert not mount.exists("dir.absent")
            with pytest.raises(FileNotFoundError):
                mount.stat("dir.absent")


class TestDirectoryMetadata:
    def test_directory_carries_its_sparkfs_extra(self):
        # A RISC OS archive stamps its directory members too; the mount
        # reads that field rather than dropping it.
        from pathlib import Path

        fixture_filepath = Path(__file__).parent / "fixtures" / "testdir-ro.zip"
        filesystem = create_filesystem("zip")
        with reader_for(fixture_filepath) as reader:
            mount = filesystem.open(reader)
            meta = mount.acorn_meta("testdir")
            assert (meta.load_address, meta.exec_address, meta.access) == (
                0x00000058,
                0x7224B81C,
                0x03,
            )
