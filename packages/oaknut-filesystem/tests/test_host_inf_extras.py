"""INF extra info fields travel across the host boundary (#73).

Per the Stardot INF specification: the boot option rides as ``OPT4`` on
``!BOOT``'s attribute file and, with the disc title, as ``OPT`` and
``TITLE`` on the drive's attribute file beside the export directory (as
Disc Image Manager writes it); each directory gets an attribute file
carrying its Acorn name, access and ``DIRTITLE``; a ``CRC`` or ``CRC32``
on import is checked.
"""

from __future__ import annotations

import binascii
from contextlib import contextmanager

from oaknut.adfs import ADFS, ADFS_L
from oaknut.dfs import ACORN_DFS_40T_SINGLE_SIDED, DFS
from oaknut.file import AcornMeta, BootOption, MetaFormat, format_trad_inf_line, read_inf_file
from oaknut.filesystem import (
    create_filesystem,
    export_host_tree,
    import_host_file,
    import_host_tree,
    reader_for,
)


@contextmanager
def _mount(name, image_filepath, *, writable=False):
    filesystem = create_filesystem(name)
    with reader_for(image_filepath, writable=writable) as reader:
        yield filesystem.open(reader, filesystem.probe(reader).geometry)


def _adfs_image(tmp_path, name="source.adl", *, title="MyDisc", boot=BootOption.RUN):
    image_filepath = tmp_path / name
    with ADFS.create_file(str(image_filepath), ADFS_L, title=title) as adfs:
        (adfs.root / "Games").mkdir()
        (adfs.root / "Games" / "Elite").write_bytes(b"elite")
        (adfs.root / "!BOOT").write_bytes(b"*RUN Elite\r")
    with _mount("adfs", image_filepath, writable=True) as mount:
        mount.set_boot_option(boot)
        mount.set_directory_title("$.Games", "Space Games")
        mount.set_acorn_meta(
            "$.Games", AcornMeta(load_address=None, exec_address=None, access=0x08)
        )
    return image_filepath


def _blank_adfs(tmp_path, name="dest.adl"):
    image_filepath = tmp_path / name
    with ADFS.create_file(str(image_filepath), ADFS_L, title="Other"):
        pass
    return image_filepath


def _dfs_image(tmp_path, name="source.ssd", *, title="Planet", boot=BootOption.EXEC):
    image_filepath = tmp_path / name
    with DFS.create_file(
        str(image_filepath), ACORN_DFS_40T_SINGLE_SIDED, title=title, boot_option=int(boot)
    ) as dfs:
        dfs.path("$.!BOOT").write_bytes(b'CHAIN"PLANET"\r')
        dfs.path("$.PLANET").write_bytes(b"planet")
    return image_filepath


def _export(name, image_filepath, host_dirpath, meta_format=MetaFormat.INF_TRAD):
    with _mount(name, image_filepath) as mount:
        export_host_tree(mount, mount.path_root(), host_dirpath, meta_format=meta_format)


def _extras(inf_filepath):
    _source, meta = read_inf_file(inf_filepath)
    return meta


class TestExport:
    def test_boot_file_carries_opt4(self, tmp_path):
        _export("adfs", _adfs_image(tmp_path), tmp_path / "out")
        assert _extras(tmp_path / "out" / "!BOOT.inf").extras == {"OPT4": "2"}

    def test_dfs_boot_file_carries_opt4(self, tmp_path):
        _export("acorn-dfs", _dfs_image(tmp_path), tmp_path / "out")
        assert _extras(tmp_path / "out" / "$" / "!BOOT.inf").extras == {"OPT4": "3"}

    def test_other_files_carry_no_extras(self, tmp_path):
        _export("adfs", _adfs_image(tmp_path), tmp_path / "out")
        assert _extras(tmp_path / "out" / "Games" / "Elite.inf").extras == {}

    def test_drive_attribute_file_carries_title_and_boot_option(self, tmp_path):
        _export("acorn-dfs", _dfs_image(tmp_path), tmp_path / "out")
        meta = _extras(tmp_path / "out.inf")
        assert meta.extras == {"TITLE": "Planet", "OPT": "3"}

    def test_adfs_drive_attribute_file(self, tmp_path):
        _export("adfs", _adfs_image(tmp_path), tmp_path / "out")
        meta = _extras(tmp_path / "out.inf")
        assert (meta.name, meta.extras) == ("$", {"TITLE": "MyDisc", "OPT": "2"})

    def test_directory_attribute_file(self, tmp_path):
        _export("adfs", _adfs_image(tmp_path), tmp_path / "out")
        meta = _extras(tmp_path / "out" / "Games.inf")
        assert meta.name == "Games"
        assert (meta.load_address, meta.exec_address, meta.access) == (0, 0, 0x08)
        assert meta.extras == {"DIRTITLE": "Space Games"}

    def test_directory_attribute_file_keeps_a_slash_in_the_name(self, tmp_path):
        image_filepath = _adfs_image(tmp_path)
        with ADFS.from_file(str(image_filepath)) as adfs:
            (adfs.root / "Disc/1").mkdir()
        _export("adfs", image_filepath, tmp_path / "out")
        assert _extras(tmp_path / "out" / "Disc.1.inf").name == "Disc/1"

    def test_dfs_writes_no_directory_attribute_files(self, tmp_path):
        _export("acorn-dfs", _dfs_image(tmp_path), tmp_path / "out")
        assert not (tmp_path / "out" / "$.inf").exists()

    def test_other_metadata_formats_write_no_attribute_files(self, tmp_path):
        _export("adfs", _adfs_image(tmp_path), tmp_path / "out", MetaFormat.FILENAME_RISCOS)
        assert not (tmp_path / "out.inf").exists()
        assert not (tmp_path / "out" / "Games.inf").exists()

    def test_exporting_a_subdirectory_writes_no_drive_file(self, tmp_path):
        with _mount("adfs", _adfs_image(tmp_path)) as mount:
            export_host_tree(mount, "$.Games", tmp_path / "games", meta_format=MetaFormat.INF_TRAD)
        assert not (tmp_path / "games.inf").exists()


class TestRoundTrip:
    def test_adfs_title_boot_option_and_directory_survive(self, tmp_path):
        _export("adfs", _adfs_image(tmp_path), tmp_path / "out")
        dest_filepath = _blank_adfs(tmp_path)
        with _mount("adfs", dest_filepath, writable=True) as mount:
            import_host_tree(mount, mount.path_root(), tmp_path / "out")
        with _mount("adfs", dest_filepath) as mount:
            assert mount.title == "MyDisc"
            assert mount.boot_option == BootOption.RUN
            assert mount.directory_title("$.Games") == "Space Games"
            assert mount.acorn_meta("$.Games").access == 0x08

    def test_dfs_title_and_boot_option_survive(self, tmp_path):
        _export("acorn-dfs", _dfs_image(tmp_path), tmp_path / "out")
        dest_filepath = _dfs_image(tmp_path, "dest.ssd", title="Other", boot=BootOption.OFF)
        with _mount("acorn-dfs", dest_filepath, writable=True) as mount:
            import_host_tree(mount, mount.path_root(), tmp_path / "out")
        with _mount("acorn-dfs", dest_filepath) as mount:
            assert mount.title == "Planet"
            assert mount.boot_option == BootOption.EXEC

    def test_directory_name_comes_from_its_attribute_file(self, tmp_path):
        host_dirpath = tmp_path / "in"
        (host_dirpath / "Disc.1").mkdir(parents=True)
        (host_dirpath / "Disc.1.inf").write_text(
            format_trad_inf_line("Disc/1", 0, 0, 0, 0x08) + "\n"
        )
        dest_filepath = _blank_adfs(tmp_path)
        with _mount("adfs", dest_filepath, writable=True) as mount:
            import_host_tree(mount, mount.path_root(), host_dirpath)
            assert mount.stat("$.Disc/1").is_dir


class TestImport:
    def test_a_destination_that_cannot_take_the_boot_option_warns(self, tmp_path):
        # The ADFS library cannot yet set a New Map disc's boot option.
        from oaknut.adfs import ADFS_E

        dest_filepath = tmp_path / "dest.adf"
        with ADFS.create_file(str(dest_filepath), ADFS_E, title="DEST"):
            pass
        warnings = []
        with _mount("adfs", dest_filepath, writable=True) as mount:
            meta = AcornMeta(load_address=0, exec_address=0, access=0x03, extras={"OPT4": "2"})
            import_host_file(mount, "$.!BOOT", b"x", meta, warn=warnings.append)
            assert mount.exists("$.!BOOT")
        assert len(warnings) == 1

    def test_opt4_on_a_put_boot_file_sets_the_boot_option(self, tmp_path):
        dest_filepath = _dfs_image(tmp_path, "dest.ssd", boot=BootOption.OFF)
        with _mount("acorn-dfs", dest_filepath, writable=True) as mount:
            meta = AcornMeta(load_address=0, exec_address=0, access=0x03, extras={"OPT4": "1"})
            import_host_file(mount, "$.!BOOT", b"x", meta)
            assert mount.boot_option == BootOption.LOAD

    def test_opt4_elsewhere_is_ignored(self, tmp_path):
        dest_filepath = _dfs_image(tmp_path, "dest.ssd", boot=BootOption.OFF)
        with _mount("acorn-dfs", dest_filepath, writable=True) as mount:
            meta = AcornMeta(load_address=0, exec_address=0, access=0x03, extras={"OPT4": "1"})
            import_host_file(mount, "$.OTHER", b"x", meta)
            assert mount.boot_option == BootOption.OFF

    def test_an_unusable_boot_option_or_title_warns_and_continues(self, tmp_path):
        host_dirpath = tmp_path / "in"
        host_dirpath.mkdir()
        (tmp_path / "in.inf").write_text(f"$ 0 0 0 TITLE={'X' * 40} OPT=7\n")
        (host_dirpath / "F").write_bytes(b"f")
        dest_filepath = _dfs_image(tmp_path, "dest.ssd", title="Kept", boot=BootOption.OFF)
        warnings = []
        with _mount("acorn-dfs", dest_filepath, writable=True) as mount:
            import_host_tree(mount, mount.path_root(), host_dirpath, warn=warnings.append)
            assert mount.exists("$.F")
            assert (mount.title, mount.boot_option) == ("Kept", BootOption.OFF)
        assert len(warnings) == 2

    def test_matching_crcs_are_silent(self, tmp_path):
        data = b"hello"
        extras = {"CRC": f"{binascii.crc_hqx(data, 0):04X}", "CRC32": f"{binascii.crc32(data):08X}"}
        warnings = self._import_with(tmp_path, data, extras)
        assert warnings == []

    def test_a_crc_mismatch_warns(self, tmp_path):
        warnings = self._import_with(tmp_path, b"hello", {"CRC": "0000"})
        assert len(warnings) == 1 and "CRC" in warnings[0]

    def test_a_crc32_mismatch_warns(self, tmp_path):
        warnings = self._import_with(tmp_path, b"hello", {"CRC32": "00000000"})
        assert len(warnings) == 1 and "CRC32" in warnings[0]

    def test_an_unreadable_crc_warns(self, tmp_path):
        warnings = self._import_with(tmp_path, b"hello", {"CRC": "XYZ"})
        assert len(warnings) == 1

    @staticmethod
    def _import_with(tmp_path, data, extras):
        dest_filepath = _dfs_image(tmp_path, "dest.ssd")
        warnings = []
        with _mount("acorn-dfs", dest_filepath, writable=True) as mount:
            meta = AcornMeta(load_address=0, exec_address=0, access=0x03, extras=extras)
            import_host_file(mount, "$.F", data, meta, warn=warnings.append)
            assert mount.read_bytes("$.F") == data
        return warnings
