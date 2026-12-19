"""Tests for the mount-resolution substrate (the CLI's content-first open path)."""

import click
import pytest
from oaknut.disc.mount import ResolvedMount, resolve_mount, split_selector
from oaknut.filesystem import Mount, create_filesystem

from tests.fixtures import REFERENCE_IMAGES_DIRPATH  # noqa: E402

_L3FS_DAT = REFERENCE_IMAGES_DIRPATH / "l3fs" / "l3fs-wfsinit.dat"


class TestSplitSelector:
    def test_no_selector_for_acorn_path(self):
        assert split_selector("$.Games.Elite") == (None, "$.Games.Elite")
        assert split_selector("") == (None, "")
        assert split_selector("A.GAME") == (None, "A.GAME")  # DFS dir letter

    def test_selector_recognised(self):
        assert split_selector("afs:$.Library") == ("afs", "$.Library")
        assert split_selector("afs.1:$.X") == ("afs.1", "$.X")
        assert split_selector("acorn-dfs:$") == ("acorn-dfs", "$")
        assert split_selector("adfs:") == ("adfs", "")


class TestResolveMount:
    def test_dfs_image_default_partition(self, dfs_image_filepath):
        resolved = resolve_mount(str(dfs_image_filepath))
        assert isinstance(resolved, ResolvedMount)
        assert isinstance(resolved.mount, Mount)
        assert resolved.filesystem == "acorn-dfs"
        # DFS has a nameless virtual root holding the populated directory
        # letters; $ is the default one, a sibling of A, B, … The files
        # live one level down, under their letter.
        letters = {e.name for e in resolved.mount.iter_entries(resolved.mount.path_root())}
        assert "$" in letters
        files = {e.name for e in resolved.mount.iter_entries("$")}
        assert "Hello" in files

    def test_in_partition_path_is_returned(self, dfs_image_filepath):
        resolved = resolve_mount(f"{dfs_image_filepath}:$.HELLO")
        assert resolved.path == "$.HELLO"
        assert resolved.mount.read_bytes("$.HELLO") == b"Hello world"

    def test_combined_disc_defaults_to_host(self):
        resolved = resolve_mount(str(_L3FS_DAT))
        assert resolved.filesystem == "adfs"

    def test_afs_partition_selected_by_prefix(self):
        resolved = resolve_mount(f"{_L3FS_DAT}:afs:$")
        assert resolved.filesystem == "afs"
        assert resolved.partition == "afs"
        names = {e.name for e in resolved.mount.iter_entries("$")}
        assert "HOLMES" in names

    def test_unknown_partition_errors(self, dfs_image_filepath):
        with pytest.raises(click.ClickException, match="no such partition"):
            resolve_mount(f"{dfs_image_filepath}:afs:$")

    def test_force_filesystem_overrides_detection(self, dfs_image_filepath, tmp_path):
        # DFS bytes under a meaningless name, forced as acorn-dfs.
        mystery = tmp_path / "mystery.bin"
        mystery.write_bytes(dfs_image_filepath.read_bytes())
        resolved = resolve_mount(str(mystery), force_filesystem="acorn-dfs")
        assert resolved.filesystem == "acorn-dfs"
        assert "Hello" in {e.name for e in resolved.mount.iter_entries("$")}

    def test_unrecognised_image_errors(self, tmp_path):
        mystery = tmp_path / "mystery.bin"
        mystery.write_bytes(b"not any known disc image at all")
        with pytest.raises(click.ClickException, match="no installed filesystem recognises"):
            resolve_mount(str(mystery))


class TestWritableMount:
    def test_writable_context_manager_persists(self, dfs_image_filepath):
        # As a context manager the live mapping stays open for the write
        # and is released on exit; the change is then visible on reopen.
        with resolve_mount(f"{dfs_image_filepath}:$", writable=True) as resolved:
            resolved.mount.write_bytes("$.GREET", b"hi")
        resolved = resolve_mount(f"{dfs_image_filepath}:$")
        assert resolved.mount.read_bytes("$.GREET") == b"hi"

    def test_writable_afs_partition_on_hard_disc_persists(self, tmp_path):
        import shutil

        outer_filepath = tmp_path / "l3fs.dat"
        shutil.copy(_L3FS_DAT, outer_filepath)
        with resolve_mount(f"{outer_filepath}:afs:$", writable=True) as resolved:
            assert resolved.filesystem == "afs"
            resolved.mount.write_bytes("$.NEWFILE", b"persisted")
        resolved = resolve_mount(f"{outer_filepath}:afs:$")
        assert resolved.mount.read_bytes("$.NEWFILE") == b"persisted"

    def test_writable_mount_closes_the_mmap_on_exit(self, dfs_image_filepath):
        # A writable mount maps the file live. On exit the mapping must be
        # closed, not merely flushed: the mount borrows a memoryview over
        # the mmap, and the OS file stays locked (fatally so on Windows)
        # until that borrow is released and mmap.close() actually runs.
        # The mmap.closed check is platform-independent, so this guards the
        # Windows file-locking bug everywhere.
        resolved = resolve_mount(f"{dfs_image_filepath}:$", writable=True)
        mapping = resolved._reader._closeables[0]
        assert not mapping.closed
        resolved.mount.write_bytes("$.GREET", b"hi")
        resolved.close()
        assert mapping.closed, "writable mmap leaked: still open after close()"


class _RewritingMount:
    """A stand-in mount that saves by handing back a whole new image."""

    def __init__(self, image: bytes | None):
        self._image = image
        self.closed = False

    def rewritten_image(self) -> bytes | None:
        return self._image

    def close(self) -> None:
        self.closed = True


class _Reader:
    def __init__(self):
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _resolved(mount, image_filepath, reader=None) -> ResolvedMount:
    return ResolvedMount(mount, "$", "stub", "stub", image_filepath, _reader=reader or _Reader())


class TestRewrittenImage:
    """A mount whose image changes size (a ZIP) saves by rewriting the file."""

    def test_capability_is_recognised(self):
        from oaknut.filesystem import RewritesImage

        assert isinstance(_RewritingMount(b""), RewritesImage)

    def test_close_writes_the_new_image(self, tmp_path):
        image_filepath = tmp_path / "image.bin"
        image_filepath.write_bytes(b"old")
        mount = _RewritingMount(b"brand new and longer")
        reader = _Reader()
        _resolved(mount, image_filepath, reader).close()
        assert image_filepath.read_bytes() == b"brand new and longer"
        assert mount.closed and reader.closed

    def test_unchanged_mount_leaves_the_file_alone(self, tmp_path):
        image_filepath = tmp_path / "image.bin"
        image_filepath.write_bytes(b"old")
        _resolved(_RewritingMount(None), image_filepath).close()
        assert image_filepath.read_bytes() == b"old"

    def test_failed_command_writes_nothing(self, tmp_path):
        # Leaving the context on an exception keeps the image as it was, so
        # a command that fails part-way does not save a half-made archive.
        image_filepath = tmp_path / "image.bin"
        image_filepath.write_bytes(b"old")
        with pytest.raises(RuntimeError):
            with _resolved(_RewritingMount(b"partial"), image_filepath):
                raise RuntimeError("failed part-way")
        assert image_filepath.read_bytes() == b"old"

    def test_no_temporary_file_is_left_behind(self, tmp_path):
        image_filepath = tmp_path / "image.bin"
        image_filepath.write_bytes(b"old")
        _resolved(_RewritingMount(b"new"), image_filepath).close()
        assert [p.name for p in tmp_path.iterdir()] == ["image.bin"]


@pytest.fixture
def dsd_two_sides_filepath(tmp_path):
    """A double-sided DFS image with distinct content on each side."""
    from oaknut.dfs import ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED as DS
    from oaknut.dfs import DFS

    filepath = tmp_path / "compendium.dsd"
    with DFS.create_file(filepath, DS, title="FRONT") as side0:
        (side0.root / "$.FRONTF").write_bytes(b"front side file")
    with DFS.from_file(filepath, DS, side=1) as side1:
        side1.title = "REAR"
        (side1.root / "$.REARF").write_bytes(b"rear side file")
    return filepath


class TestResolveMountDriveSide:
    """Addressing the second side of a DSD with native Acorn drive syntax."""

    def test_bare_path_on_two_sided_disc_names_no_side(self, dsd_two_sides_filepath):
        # Both sides are formatted, so a path naming neither is ambiguous:
        # refuse rather than guess drive 0, offering both forms of address.
        from oaknut.filesystem import VolumeRequiredError

        with pytest.raises(VolumeRequiredError) as exc:
            resolve_mount(f"{dsd_two_sides_filepath}:$.FRONTF")
        message = str(exc.value)
        name = dsd_two_sides_filepath.name
        for form in (f"{name}::0", f"{name}::2", f"{name}::0.$.FRONTF", f"{name}::2.$.FRONTF"):
            assert form in message, form

    def test_no_path_suggests_a_path_on_each_side(self, dsd_two_sides_filepath):
        from oaknut.filesystem import VolumeRequiredError

        with pytest.raises(VolumeRequiredError) as exc:
            resolve_mount(str(dsd_two_sides_filepath))
        name = dsd_two_sides_filepath.name
        assert f"{name}::0.$…" in str(exc.value)
        assert f"{name}::2.$…" in str(exc.value)

    def test_volume_required_is_a_usage_error(self, dsd_two_sides_filepath):
        from oaknut.exception import ExitCode
        from oaknut.filesystem import VolumeRequiredError

        with pytest.raises(VolumeRequiredError) as exc:
            resolve_mount(str(dsd_two_sides_filepath))
        assert exc.value.exit_code == ExitCode.USAGE

    def test_whole_image_caller_opens_the_first_side(self, dsd_two_sides_filepath):
        # A command that goes on to visit every side itself asks for the
        # image as a whole and is given the first side to start from.
        resolved = resolve_mount(str(dsd_two_sides_filepath), whole_image=True)
        assert resolved.volume is None
        assert resolved.mount.title == "FRONT"
        assert [volume.designation for volume in resolved.volumes] == [":0", ":2"]

    def test_bare_drive_names_the_side(self, dsd_two_sides_filepath):
        resolved = resolve_mount(f"{dsd_two_sides_filepath}::2")
        assert resolved.path == ""
        assert resolved.mount.title == "REAR"

    def test_blank_second_side_needs_no_designation(self, tmp_path):
        # A double-sided image of a single-sided disc: side 2 was never
        # formatted, so only one volume exists and a bare path is not
        # ambiguous.
        from oaknut.dfs import ACORN_DFS_80T_DOUBLE_SIDED_INTERLEAVED as DS
        from oaknut.dfs import DFS

        filepath = tmp_path / "front-only.dsd"
        with DFS.create_file(filepath, DS, title="FRONT") as side0:
            (side0.root / "$.FRONTF").write_bytes(b"front side file")
        # Blank side 2's catalogue, the first track of the second surface.
        image = filepath.read_bytes()
        filepath.write_bytes(image[:2560] + bytes(2560) + image[5120:])
        resolved = resolve_mount(f"{filepath}:$.FRONTF")
        assert resolved.mount.read_bytes("$.FRONTF") == b"front side file"

    def test_explicit_drive_zero(self, dsd_two_sides_filepath):
        resolved = resolve_mount(f"{dsd_two_sides_filepath}::0.$.FRONTF")
        assert resolved.path == "$.FRONTF"
        assert resolved.mount.title == "FRONT"

    def test_drive_two_reaches_second_side(self, dsd_two_sides_filepath):
        resolved = resolve_mount(f"{dsd_two_sides_filepath}::2.$.REARF")
        assert resolved.path == "$.REARF"
        assert resolved.mount.read_bytes("$.REARF") == b"rear side file"
        assert resolved.mount.title == "REAR"

    def test_drive_two_residual_path_stripped(self, dsd_two_sides_filepath):
        resolved = resolve_mount(f"{dsd_two_sides_filepath}::2.$")
        assert resolved.path == "$"

    def test_drive_two_is_writable_and_independent(self, dsd_two_sides_filepath):
        with resolve_mount(f"{dsd_two_sides_filepath}::2.$.NEW2", writable=True) as resolved:
            resolved.mount.write_bytes("$.NEW2", b"written to side 2")
        # Persisted to side 2, and side 0 is untouched.
        with resolve_mount(f"{dsd_two_sides_filepath}::2.$.NEW2") as r2:
            assert r2.mount.read_bytes("$.NEW2") == b"written to side 2"
        with resolve_mount(f"{dsd_two_sides_filepath}::0.$") as r0:
            names = {e.name for e in r0.mount.iter_entries("$")}
            assert "NEW2" not in names
            assert "FRONTF" in names

    def test_drive_two_on_single_sided_errors_cleanly(self, dfs_image_filepath):
        # dfs_image_filepath is an 80T single-sided .ssd. The error is a
        # categorised DataError (FilesystemError), not a leaked builtin, so
        # the CLI boundary renders it cleanly. It names the side by its
        # designation (:2), never the internal surface index.
        from oaknut.filesystem.exceptions import FilesystemError

        with pytest.raises(FilesystemError) as exc:
            resolve_mount(f"{dfs_image_filepath}::2.$")
        assert ":2" in str(exc.value)
        assert "surface" not in str(exc.value).lower()


class TestGeometryFromSidecar:
    """`_geometry_from_sidecar` resolves CHS from a `.cfg` or `.dsc`.

    A BeebSCSI/Pi1MHz `.cfg` is preferred over a `.dsc` because only the
    `.cfg` records sectors-per-track — the firmware's own precedence.
    """

    @staticmethod
    def _dsc(cylinders: int, heads: int) -> bytes:
        data = bytearray(22)
        data[13] = (cylinders >> 8) & 0xFF
        data[14] = cylinders & 0xFF
        data[15] = heads
        return bytes(data)

    def test_none_without_sidecar(self, tmp_path):
        from oaknut.disc.mount import _geometry_from_sidecar

        dat = tmp_path / "image.dat"
        dat.write_bytes(b"\x00" * 256)
        assert _geometry_from_sidecar(dat, create_filesystem("adfs")) is None

    def test_reads_dsc_when_only_dsc(self, tmp_path):
        from oaknut.disc.mount import _geometry_from_sidecar

        dat = tmp_path / "image.dat"
        dat.write_bytes(b"\x00" * 256)
        dat.with_suffix(".dsc").write_bytes(self._dsc(296, 4))
        geom = _geometry_from_sidecar(dat, create_filesystem("adfs"))
        assert geom is not None
        assert geom.cylinders == 296
        assert geom.heads == 4
        assert geom.sectors_per_track == 33  # the .dsc default

    def test_reads_cfg_with_real_spt(self, tmp_path):
        from oaknut.disc.mount import _geometry_from_sidecar
        from oaknut.filesystem import BeebScsiConfig

        dat = tmp_path / "image.dat"
        dat.write_bytes(b"\x00" * 256)
        cfg = BeebScsiConfig.default()
        cfg.set_geometry(cylinders=100, heads=4, sectors_per_track=64)
        dat.with_suffix(".cfg").write_text(cfg.render())
        geom = _geometry_from_sidecar(dat, create_filesystem("adfs"))
        assert geom is not None
        assert geom.cylinders == 100
        assert geom.sectors_per_track == 64  # not the .dsc default of 33

    def test_cfg_preferred_over_dsc(self, tmp_path):
        from oaknut.disc.mount import _geometry_from_sidecar
        from oaknut.filesystem import BeebScsiConfig

        dat = tmp_path / "image.dat"
        dat.write_bytes(b"\x00" * 256)
        # A .dsc claiming 4 heads / SPT 33, and a .cfg claiming 8 heads / SPT 64.
        dat.with_suffix(".dsc").write_bytes(self._dsc(100, 4))
        cfg = BeebScsiConfig.default()
        cfg.set_geometry(cylinders=100, heads=8, sectors_per_track=64)
        dat.with_suffix(".cfg").write_text(cfg.render())
        geom = _geometry_from_sidecar(dat, create_filesystem("adfs"))
        assert geom is not None
        assert geom.heads == 8  # the .cfg won
        assert geom.sectors_per_track == 64

    def test_malformed_cfg_falls_back_to_dsc(self, tmp_path):
        from oaknut.disc.mount import _geometry_from_sidecar

        dat = tmp_path / "image.dat"
        dat.write_bytes(b"\x00" * 256)
        dat.with_suffix(".cfg").write_text("Title=no geometry here\n")
        dat.with_suffix(".dsc").write_bytes(self._dsc(296, 2))
        geom = _geometry_from_sidecar(dat, create_filesystem("adfs"))
        assert geom is not None
        assert geom.cylinders == 296
        assert geom.heads == 2
