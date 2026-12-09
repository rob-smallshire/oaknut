"""Writing a ZIP through the oaknut.filesystem mount.

The mount keeps edits in memory and hands back a whole new archive
(:class:`~oaknut.filesystem.RewritesImage`). That archive is written as
RISC OS writes one: every member carries the SparkFS ``ARC0`` extra field
in its local and central headers, and names swap ``.`` and ``/``.
"""

from __future__ import annotations

import io
import struct
import zipfile
from datetime import datetime

import pytest
from oaknut.file import AcornMeta, TitleNotSupportedError
from oaknut.filesystem import (
    AcornMetadata,
    Datestamped,
    FilesystemError,
    Filetyped,
    HierarchicalDirectories,
    ReadOnlyFilesystemError,
    RewritesImage,
    create_filesystem,
    reader_for,
)
from oaknut.zip import parse_sparkfs_extra

_RISC_OS = 13  # the ZIP "version made by" host system for Acorn RISC OS


def _empty_zip(tmp_path):
    archive_filepath = tmp_path / "new.zip"
    create_filesystem("zip").create(archive_filepath, None, title="")
    return archive_filepath


def _open_writable(archive_filepath):
    reader = reader_for(archive_filepath, writable=True)
    return reader, create_filesystem("zip").open(reader)


def _save(archive_filepath, mount, reader) -> None:
    image = mount.rewritten_image()
    reader.close()
    if image is not None:
        archive_filepath.write_bytes(image)


def _reopen(archive_filepath):
    return create_filesystem("zip").open(reader_for(archive_filepath))


def _local_extra(data: bytes, info: zipfile.ZipInfo) -> bytes:
    name_length, extra_length = struct.unpack_from("<HH", data, info.header_offset + 26)
    start = info.header_offset + 30 + name_length
    return data[start : start + extra_length]


@pytest.fixture
def archive_filepath(tmp_path):
    return _empty_zip(tmp_path)


class TestCreate:
    def test_creates_an_empty_archive(self, archive_filepath):
        with zipfile.ZipFile(archive_filepath) as archive:
            assert archive.namelist() == []

    def test_zip_is_the_creator_for_dot_zip(self):
        from oaknut.filesystem import creating_filesystem

        assert creating_filesystem(".zip") == "zip"


class TestCapabilities:
    def test_writable_mount_offers_the_write_capabilities(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            for capability in (
                HierarchicalDirectories,
                AcornMetadata,
                Filetyped,
                Datestamped,
                RewritesImage,
            ):
                assert isinstance(mount, capability), capability.__name__
        finally:
            reader.close()

    def test_unchanged_mount_rewrites_nothing(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            assert mount.rewritten_image() is None
        finally:
            reader.close()

    def test_read_only_reader_refuses_writes(self, archive_filepath):
        with reader_for(archive_filepath) as reader:
            mount = create_filesystem("zip").open(reader)
            with pytest.raises(ReadOnlyFilesystemError):
                mount.write_bytes("X", b"x")
            with pytest.raises(ReadOnlyFilesystemError):
                mount.make_directory("D")


class TestWriteFiles:
    def test_written_file_reads_back_with_its_metadata(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        mount.write_bytes("ELITE", b"game")
        mount.set_acorn_meta(
            "ELITE", AcornMeta(load_address=0xFFFF1900, exec_address=0xFFFF8023, access=0x0B)
        )
        _save(archive_filepath, mount, reader)

        reopened = _reopen(archive_filepath)
        assert reopened.read_bytes("ELITE") == b"game"
        meta = reopened.acorn_meta("ELITE")
        assert (meta.load_address, meta.exec_address, meta.access) == (
            0xFFFF1900,
            0xFFFF8023,
            0x0B,
        )

    def test_archive_is_written_as_risc_os_writes_it(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        mount.make_directory("Games")
        mount.write_bytes("Games.read/me", b"hello")
        mount.set_acorn_meta(
            "Games.read/me", AcornMeta(load_address=0x1900, exec_address=0x8023, access=0x03)
        )
        _save(archive_filepath, mount, reader)

        data = archive_filepath.read_bytes()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = {info.filename: info for info in archive.infolist()}
            assert set(infos) == {"Games/", "Games/read.me"}
            for info in infos.values():
                assert info.create_system == _RISC_OS
                # The same ARC0 field in the central directory and the local header.
                assert parse_sparkfs_extra(info.extra) is not None, info.filename
                assert _local_extra(data, info) == info.extra, info.filename
            assert infos["Games/"].external_attr & 0x10  # MS-DOS directory bit
            assert infos["Games/read.me"].compress_type == zipfile.ZIP_DEFLATED
            meta = parse_sparkfs_extra(infos["Games/read.me"].extra)
            assert (meta.load_address, meta.exec_address) == (0x1900, 0x8023)

    def test_new_file_is_data_typed_and_stamped_now(self, archive_filepath):
        # As on a RISC OS disc: a new file is Data, stamped when written, WR/R.
        reader, mount = _open_writable(archive_filepath)
        try:
            before = datetime.now().replace(microsecond=0)
            mount.write_bytes("NEW", b"x")
            assert mount.filetype("NEW") == 0xFFD
            assert mount.datestamp("NEW") >= before
            assert mount.acorn_meta("NEW").access == 0x13
        finally:
            reader.close()

    def test_overwriting_keeps_metadata(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            mount.write_bytes("F", b"one")
            mount.set_acorn_meta("F", AcornMeta(load_address=0x1900, exec_address=0x1900))
            mount.write_bytes("F", b"two")
            assert mount.read_bytes("F") == b"two"
            assert mount.stat("F").length == 3
            assert mount.acorn_meta("F").load_address == 0x1900
        finally:
            reader.close()

    def test_writing_into_a_missing_directory_fails(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            with pytest.raises(FilesystemError):
                mount.write_bytes("Nowhere.F", b"x")
        finally:
            reader.close()

    def test_name_with_a_dot_is_refused(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            with pytest.raises(FilesystemError):
                mount.write_bytes("$.", b"x")
        finally:
            reader.close()


class TestFiletypeAndDatestamp:
    def test_set_filetype_and_datestamp_fold_into_load_exec(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        when = datetime(1999, 12, 31, 23, 59, 58, 120000)
        mount.write_bytes("Sprites", b"s")
        mount.set_filetype("Sprites", 0xFF9)
        mount.set_datestamp("Sprites", when)
        _save(archive_filepath, mount, reader)

        reopened = _reopen(archive_filepath)
        assert reopened.filetype("Sprites") == 0xFF9
        assert reopened.datestamp("Sprites") == when

    def test_zip_header_time_follows_the_datestamp(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        mount.write_bytes("Sprites", b"s")
        mount.set_datestamp("Sprites", datetime(1999, 12, 31, 23, 59, 58))
        _save(archive_filepath, mount, reader)
        with zipfile.ZipFile(archive_filepath) as archive:
            assert archive.getinfo("Sprites").date_time == (1999, 12, 31, 23, 59, 58)

    def test_bbc_addresses_have_no_datestamp(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            mount.write_bytes("ELITE", b"x")
            mount.set_acorn_meta(
                "ELITE", AcornMeta(load_address=0x1900, exec_address=0x8023, access=0x03)
            )
            assert mount.datestamp("ELITE") is None
            assert mount.filetype("ELITE") is None
        finally:
            reader.close()


class TestDirectories:
    def test_make_directory_with_parents(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            mount.make_directory("A.B", parents=True)
            assert mount.stat("A.B").is_dir
        finally:
            reader.close()

    def test_make_directory_needs_parents_or_an_existing_parent(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            with pytest.raises(FilesystemError):
                mount.make_directory("A.B")
        finally:
            reader.close()

    def test_existing_directory_needs_exist_ok(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            mount.make_directory("A")
            mount.make_directory("A", exist_ok=True)
            with pytest.raises(FilesystemError):
                mount.make_directory("A")
        finally:
            reader.close()

    def test_directory_datestamp_is_kept(self, archive_filepath):
        when = datetime(2001, 2, 3, 4, 5, 6)
        reader, mount = _open_writable(archive_filepath)
        mount.make_directory("A", datestamp=when)
        _save(archive_filepath, mount, reader)
        assert _reopen(archive_filepath).datestamp("A") == when

    def test_title_is_refused(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            with pytest.raises(TitleNotSupportedError):
                mount.make_directory("A", title="Nope")
            assert not mount.exists("A")
        finally:
            reader.close()


class TestRemoveAndRename:
    def test_remove_file(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        mount.write_bytes("F", b"x")
        mount.write_bytes("G", b"y")
        mount.remove("F")
        _save(archive_filepath, mount, reader)
        reopened = _reopen(archive_filepath)
        assert not reopened.exists("F")
        assert reopened.exists("G")

    def test_locked_file_needs_force(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            mount.write_bytes("F", b"x")
            mount.set_acorn_meta("F", AcornMeta(access=0x0B))
            with pytest.raises(FilesystemError):
                mount.remove("F")
            mount.remove("F", force=True)
            assert not mount.exists("F")
        finally:
            reader.close()

    def test_non_empty_directory_is_not_removed(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            mount.make_directory("D")
            mount.write_bytes("D.F", b"x")
            with pytest.raises(FilesystemError):
                mount.remove("D")
            mount.remove("D.F")
            mount.remove("D")
            assert not mount.exists("D")
        finally:
            reader.close()

    def test_rename_moves_between_directories(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        mount.make_directory("D")
        mount.write_bytes("F", b"x")
        mount.rename("F", "D.G")
        _save(archive_filepath, mount, reader)
        reopened = _reopen(archive_filepath)
        assert not reopened.exists("F")
        assert reopened.read_bytes("D.G") == b"x"

    def test_rename_onto_an_existing_name_fails(self, archive_filepath):
        reader, mount = _open_writable(archive_filepath)
        try:
            mount.write_bytes("F", b"x")
            mount.write_bytes("G", b"y")
            with pytest.raises(FilesystemError):
                mount.rename("F", "G")
        finally:
            reader.close()


class TestEditingAnExistingArchive:
    """Members already in the archive survive an edit, data and metadata."""

    def test_existing_members_survive(self, tmp_path):
        archive_filepath = tmp_path / "old.zip"
        with zipfile.ZipFile(archive_filepath, "w") as archive:
            archive.writestr("Docs/ReadMe,fff", b"hello")  # filetype from the suffix
            archive.writestr("plain.txt", b"no metadata")
        reader, mount = _open_writable(archive_filepath)
        mount.write_bytes("Added", b"new")
        _save(archive_filepath, mount, reader)

        reopened = _reopen(archive_filepath)
        assert reopened.read_bytes("Docs.ReadMe") == b"hello"
        assert reopened.filetype("Docs.ReadMe") == 0xFFF
        assert reopened.read_bytes("plain/txt") == b"no metadata"
        assert reopened.acorn_meta("plain/txt").load_address is None
        assert reopened.read_bytes("Added") == b"new"
        with zipfile.ZipFile(archive_filepath) as archive:
            # The suffixed name is replaced by the ARC0 field; a member with
            # no Acorn metadata stays plain.
            assert "Docs/ReadMe" in archive.namelist()
            assert archive.getinfo("plain.txt").extra == b""

    def test_archive_comment_survives(self, tmp_path):
        archive_filepath = tmp_path / "old.zip"
        with zipfile.ZipFile(archive_filepath, "w") as archive:
            archive.comment = b"kept"
            archive.writestr("A", b"a")
        reader, mount = _open_writable(archive_filepath)
        mount.write_bytes("B", b"b")
        _save(archive_filepath, mount, reader)
        with zipfile.ZipFile(archive_filepath) as archive:
            assert archive.comment == b"kept"


class TestNameSafety:
    """A written archive never holds a member path that could leave the
    directory it is unpacked into, nor a name RISC OS cannot hold.

    A leaf of slashes would be stored as ``.`` or ``..`` (the ``/``/``.``
    swap), a backslash is a Windows separator, and ``$ & @ ^ %`` are RISC
    OS path characters: ``^`` alone is the parent directory.
    """

    @pytest.mark.parametrize(
        "path",
        ["//", "/", "///", "Games.//", "a\\b", "^", "Games.^", "$", "&", "@", "%", "a:b", "x\x01"],
    )
    def test_unsafe_new_name_is_refused(self, archive_filepath, path):
        from oaknut.filesystem import InvalidNameError

        reader, mount = _open_writable(archive_filepath)
        try:
            mount.make_directory("Games", exist_ok=True)
            with pytest.raises(InvalidNameError):
                mount.write_bytes(path, b"x")
            with pytest.raises(InvalidNameError):
                mount.make_directory(path)
            mount.write_bytes("Games.Safe", b"s")
            with pytest.raises(InvalidNameError):
                mount.rename("Games.Safe", path)
        finally:
            reader.close()

    @pytest.mark.parametrize("name", ["README/txt", "/hidden", "a//b", "!Boot", "+CIKON1", "Élite"])
    def test_ordinary_names_are_accepted(self, archive_filepath, name):
        reader, mount = _open_writable(archive_filepath)
        mount.write_bytes(name, b"x")
        _save(archive_filepath, mount, reader)
        assert _reopen(archive_filepath).read_bytes(name) == b"x"

    def test_grammar_is_advertised(self):
        grammar = create_filesystem("zip").name_grammar
        assert grammar is not None
        assert "^" in grammar.forbidden

    def test_an_archive_holding_traversal_members_is_not_written_back(self, tmp_path):
        archive_filepath = tmp_path / "hostile.zip"
        with zipfile.ZipFile(archive_filepath, "w") as archive:
            archive.writestr("ok/file", "fine")
            archive.writestr("../evil", "evil")
        reader, mount = _open_writable(archive_filepath)
        try:
            mount.write_bytes("New", b"n")
            with pytest.raises(FilesystemError, match="evil"):
                mount.rewritten_image()
        finally:
            reader.close()
