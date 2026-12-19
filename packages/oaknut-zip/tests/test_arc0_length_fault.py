"""Archives whose ``ARC0`` fields count their own header in their length (#102).

``EMaster.zip``, an SJ Research MDFS disc posted on Stardot, gives every field
a length of 32 where 28 bytes follow. ``zipfile`` refuses to open it.
"""

from __future__ import annotations

import io
import struct
import zipfile

import pytest
from click.testing import CliRunner
from oaknut.filesystem import FilesystemError, create_filesystem, reader_for
from oaknut.zip import archive_info, extract_archive, list_archive
from oaknut.zip.cli import cli

#: The 28 bytes of EMaster.zip's AcornFS/Level2/Library/ComCopy.
_FIELD_DATA = b"ARC0" + struct.pack("<6I", 0xFFFF1B00, 0xFFFF8023, 0x13FA1687, 0, 0x21560000, 0)
_FAULTY_FIELD = struct.pack("<HH", 0x4341, 32) + _FIELD_DATA
_TIMESTAMP_FIELD = struct.pack("<HHBI", 0x5455, 5, 1, 0)


def _archive(extra: bytes, *, comment: bytes = b"") -> bytes:
    """An archive of a directory and two files, each carrying *extra*.

    ``zipfile`` checks the fields it is given only when reading them back.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.comment = comment
        for name, data in (("Library/", b""), ("Library/ComCopy", b"copy"), ("Memo", b"memo")):
            info = zipfile.ZipInfo(name, (1996, 10, 22, 19, 34, 0))
            info.extra = extra
            archive.writestr(info, data)
    return buffer.getvalue()


@pytest.fixture
def faulty_filepath(tmp_path):
    filepath = tmp_path / "faulty.zip"
    filepath.write_bytes(_archive(_FAULTY_FIELD))
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(filepath)
    return filepath


def test_list_reads_the_metadata(faulty_filepath):
    entries = {entry["filename"]: entry for entry in list_archive(faulty_filepath)}
    assert set(entries) == {"Library/", "Library/ComCopy", "Memo"}
    entry = entries["Library/ComCopy"]
    assert (entry["load_address"], entry["exec_address"]) == (0xFFFF1B00, 0xFFFF8023)
    assert entry["attr"] == 0x87


def test_info_counts_the_files(faulty_filepath):
    info = archive_info(faulty_filepath)
    assert (info["total"], info["dirs"], info["sparkfs_count"]) == (2, 1, 2)


def test_extract_writes_the_files(faulty_filepath, tmp_path):
    extract_archive(faulty_filepath, tmp_path / "out")
    assert (tmp_path / "out" / "Library" / "ComCopy").read_bytes() == b"copy"
    assert "FFFF1B00 FFFF8023" in (tmp_path / "out" / "Library" / "ComCopy.inf").read_text()


def test_reading_leaves_the_archive_alone(faulty_filepath):
    before = faulty_filepath.read_bytes()
    list_archive(faulty_filepath)
    assert faulty_filepath.read_bytes() == before


def test_the_mount_reads_it_and_rewrites_it_soundly(faulty_filepath):
    with reader_for(faulty_filepath, writable=True) as reader:
        mount = create_filesystem("zip").open(reader)
        assert mount.acorn_meta("Library.ComCopy").load_address == 0xFFFF1B00
        mount.write_bytes("New", b"new")
        rewritten = mount.rewritten_image()
    with zipfile.ZipFile(io.BytesIO(rewritten)) as archive:
        assert archive.read("Library/ComCopy") == b"copy"
        assert archive.read("New") == b"new"


@pytest.mark.parametrize("comment", [b"", b"a comment"])
def test_other_fields_and_a_comment_do_not_hide_the_fault(tmp_path, comment):
    filepath = tmp_path / "archive.zip"
    filepath.write_bytes(_archive(_TIMESTAMP_FIELD + _FAULTY_FIELD, comment=comment))
    assert archive_info(filepath)["sparkfs_count"] == 2


@pytest.mark.parametrize(
    "extra",
    [
        struct.pack("<HH", 0x4341, 33) + _FIELD_DATA,  # some other wrong length
        struct.pack("<HH", 0x5455, 32) + _FIELD_DATA,  # some other field
    ],
)
def test_any_other_fault_is_reported_plainly(tmp_path, extra):
    filepath = tmp_path / "corrupt.zip"
    filepath.write_bytes(_archive(extra))
    for argv in (["info"], ["list"], ["extract", "-d", str(tmp_path / "out")]):
        result = CliRunner().invoke(cli, [*argv, str(filepath)])
        assert isinstance(result.exception, SystemExit), (argv, result.exception)
        assert result.exit_code != 0
        assert "Corrupt extra field" in result.output
    with reader_for(filepath) as reader:
        with pytest.raises(FilesystemError, match="Corrupt extra field"):
            create_filesystem("zip").open(reader)
