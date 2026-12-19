"""ADFS filesystem operations — public API.

Provides ADFS (the filesystem handle), ADFSPath (pathlib-inspired navigation),
and ADFSStat (file/directory metadata).

Example usage:

    with ADFS.from_file("games.adf") as adfs:
        for entry in adfs.root:
            print(f"{entry.name:10s} {entry.stat().length:6d}")

        data = (adfs.root / "Games" / "Elite").read_bytes()
"""

from __future__ import annotations

import mmap
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Union

import oaknut.basic as basic
from oaknut.adfs.access import (
    ADFS_ACCESS,
    ADFS_NEW_DIRECTORY_ACCESS,
    ADFSAccessConvention,
)
from oaknut.adfs.directory import (
    ADFS_BIG_NAME_GRAMMAR,
    ADFS_NAME_GRAMMAR,
    DIRECTORY_TITLE_LENGTH,
    Access,
    ADFSDirectoryFormat,
    BigDirectoryFormat,
    NewDirectoryFormat,
    OldDirectoryFormat,
    _ADFSDirectory,
    _ADFSDirectoryEntry,
    _ADFSRawAttributes,
    check_title,
)
from oaknut.adfs.exceptions import (
    ADFSBeyondImageError,
    ADFSDirectoryError,
    ADFSDirectoryFullError,
    ADFSDirectoryNotEmptyError,
    ADFSDiscFullError,
    ADFSEntryExistsError,
    ADFSError,
    ADFSFileLockedError,
    ADFSFormatError,
    ADFSPathError,
    ADFSValidationError,
)
from oaknut.adfs.free_space_map import OldFreeSpaceMap
from oaknut.adfs.new_map import (
    DiscRecord,
    NewMap,
    e_disc_record,
    e_plus_disc_record,
    f_disc_record,
    f_plus_disc_record,
    format_blank_f,
    format_blank_single_zone,
    g_disc_record,
    g_plus_disc_record,
    hdd_disc_record,
)
from oaknut.discimage.surface import DiscImage, SurfaceSpec
from oaknut.discimage.unified_disc import UnifiedDisc
from oaknut.exception import ExitCode
from oaknut.file import (
    AccessContext,
    AcornMeta,
    AcornPath,
    MetaFormat,
    names_parent,
    resolving_io,
)
from oaknut.file.datestamp import encode_datestamp, is_datestamped
from oaknut.file.host_bridge import (
    DEFAULT_EXPORT_META_FORMAT,
    DEFAULT_IMPORT_META_FORMATS,
    export_with_metadata,
    import_with_metadata,
)
from oaknut.file.integrity import assert_no_duplicate_names
from oaknut.filesystem import Fix, InvalidNameError, describe_bytes

if TYPE_CHECKING:
    from oaknut.file import BootOption

#: The name comparator for ADFS — every name equality, lookup and ordering
#: in this module routes through it. See :data:`ADFS_NAME_GRAMMAR`.
_name_key = ADFS_NAME_GRAMMAR.name_key


def _is_path_token(name: str) -> bool:
    """Whether a path takes *name* for the root (``$``) or a parent (``^``)."""
    return name == "$" or names_parent(name)


def _validate_adfs_leaf(name: str, grammar=ADFS_NAME_GRAMMAR) -> None:
    """Validate a *new* leaf name against *grammar*.

    Applied only when *creating* a name (write, mkdir, rename target) —
    never on navigation or read, so a byte-edited disc whose names break
    these rules still lists and reads. ``$`` and the ``^`` tokens are
    refused: the directory could store them, but a path would take them
    for the root and the parent. Big directory discs pass the longer
    :data:`ADFS_BIG_NAME_GRAMMAR`. The grammar raises
    :class:`~oaknut.filesystem.InvalidNameError`; re-raise it as an
    :class:`ADFSPathError` keeping its exit code, so a refused name exits
    with ``USAGE`` on every filing system.
    """
    if _is_path_token(name):
        raise ADFSPathError(
            f"Filename '{name}' is reserved: it means the "
            f"{'root' if name == '$' else 'parent'} directory",
            exit_code=ExitCode.USAGE,
        )
    try:
        grammar.validate(name)
    except InvalidNameError as exc:
        raise ADFSPathError(str(exc), exit_code=exc.exit_code) from exc


_ADFS_SECTORS_PER_TRACK = 16
_ADFS_BYTES_PER_SECTOR = 256

# Root directory sector address for old map formats. S/M/L place the root
# (an Old directory) at sector 2 (0x200); the D format places its New
# directory at sector 4 (0x400), because its 1024-byte physical sectors push
# the post-map boundary to 0x400. Both address in 256-byte sector units.
_OLD_MAP_ROOT_SECTOR = 2
_D_MAP_ROOT_SECTOR = 4
_D_SECTOR_SIZE = 1024  # D format's physical sector size (S/M/L use 256)
_OLD_DIR_SECTORS = 5  # Old directory occupies 5 sectors
_OLD_FSM_SECTORS = 2  # Old free space map occupies sectors 0-1
# RISC OS stamps a new directory with the Data type and the time of creation,
# and a file created with no type named likewise. FileCore stores whatever
# load/exec it is handed; FileSwitch supplies the stamp: OS_File 8 ("If
# creating dir, then create as data stamped now", s/OSFile) and *Copy's
# directory creation (s/FSUtils) both pass FileType_Data through SReadTime
# (s/FSCommon), and FileCore's own OPENOUT create stamps a new file the same
# way (ReadTimeDate, FileCore s/FileCore30). ROOL sources: FileSwitch 4bf6d5e,
# FileCore 47b5c8c; also observed on Arthur and RISC OS 3.10 discs.
_DATA_FILETYPE = 0xFFD


def _stamped_load_exec(filetype: int, when: datetime) -> tuple[int, int]:
    """The load/exec pair RISC OS writes for *filetype* stamped at *when*."""
    date_high, exec_word = encode_datestamp(when)
    return 0xFFF00000 | ((filetype & 0xFFF) << 8) | date_high, exec_word


# --- ADFS format constants ---


@dataclass(frozen=True)
class ADFSFormat:
    """ADFS disc format specification."""

    surface_specs: list[SurfaceSpec]
    total_sectors: int
    total_bytes: int
    label: str
    #: Whether this shape uses the New Map (FileCore zoned allocation) rather
    #: than the Old free-space map. Governs which structures ``create`` lays down.
    new_map: bool = False
    #: Whether this shape uses New directories (2048-byte, ROR-13 check byte).
    #: The New Map shapes always do; the D format pairs New directories with
    #: the Old map, so this is set independently. S/M/L use Old directories.
    new_directory: bool = False
    #: Whether this shape uses Big directories (the New Map ``+`` formats).
    big_directories: bool = False

    def __post_init__(self):
        if not self.surface_specs:
            raise ValueError("At least one surface_spec is required")

    def validate_title(self, title: str) -> None:
        """Raise unless a disc of this format can store *title* as its title.

        The rules match :attr:`ADFS.title`: a Big-directory disc's title is
        its 10-character disc name; otherwise it is the root directory's
        19-character title, ASCII in Old directories and Latin-1 in New ones.

        Raises:
            InvalidTitleError: If *title* cannot be stored.
        """
        if self.big_directories:
            _check_disc_name(title)
        else:
            codec = "latin-1" if self.new_map or self.new_directory else "ascii"
            check_title(title, max_length=DIRECTORY_TITLE_LENGTH, codec=codec)


def _single_sided_spec(num_tracks: int) -> SurfaceSpec:
    track_size = _ADFS_SECTORS_PER_TRACK * _ADFS_BYTES_PER_SECTOR
    return SurfaceSpec(
        num_tracks=num_tracks,
        sectors_per_track=_ADFS_SECTORS_PER_TRACK,
        bytes_per_sector=_ADFS_BYTES_PER_SECTOR,
        track_zero_offset_bytes=0,
        track_stride_bytes=track_size,
    )


def _interleaved_double_sided_specs(num_tracks: int) -> list[SurfaceSpec]:
    track_size = _ADFS_SECTORS_PER_TRACK * _ADFS_BYTES_PER_SECTOR
    return [
        SurfaceSpec(
            num_tracks=num_tracks,
            sectors_per_track=_ADFS_SECTORS_PER_TRACK,
            bytes_per_sector=_ADFS_BYTES_PER_SECTOR,
            track_zero_offset_bytes=0,
            track_stride_bytes=2 * track_size,
        ),
        SurfaceSpec(
            num_tracks=num_tracks,
            sectors_per_track=_ADFS_SECTORS_PER_TRACK,
            bytes_per_sector=_ADFS_BYTES_PER_SECTOR,
            track_zero_offset_bytes=track_size,
            track_stride_bytes=2 * track_size,
        ),
    ]


def _sequential_double_sided_specs(num_tracks: int) -> list[SurfaceSpec]:
    """Surface specs for a 640K image laid out in linear logical-sector order.

    Some 640K ADFS images are stored sequentially — logical sector N at
    byte N x 256, with no per-track side interleave — rather than in the
    interleaved ``.adl`` layout. Modelled as two sides laid end-to-end,
    which (because each side is exactly 1280 sectors) is byte-identical to
    a flat linear image while still reporting a double-sided geometry.
    """
    track_size = _ADFS_SECTORS_PER_TRACK * _ADFS_BYTES_PER_SECTOR
    side_size = num_tracks * track_size
    return [
        SurfaceSpec(
            num_tracks=num_tracks,
            sectors_per_track=_ADFS_SECTORS_PER_TRACK,
            bytes_per_sector=_ADFS_BYTES_PER_SECTOR,
            track_zero_offset_bytes=0,
            track_stride_bytes=track_size,
        ),
        SurfaceSpec(
            num_tracks=num_tracks,
            sectors_per_track=_ADFS_SECTORS_PER_TRACK,
            bytes_per_sector=_ADFS_BYTES_PER_SECTOR,
            track_zero_offset_bytes=side_size,
            track_stride_bytes=track_size,
        ),
    ]


ADFS_S = ADFSFormat(
    surface_specs=[_single_sided_spec(40)],
    total_sectors=640,
    total_bytes=163840,
    label="S",
)

ADFS_M = ADFSFormat(
    surface_specs=[_single_sided_spec(80)],
    total_sectors=1280,
    total_bytes=327680,
    label="M",
)

ADFS_L = ADFSFormat(
    surface_specs=_interleaved_double_sided_specs(80),
    total_sectors=2560,
    total_bytes=655360,
    label="L",
)

#: The same 640K capacity as :data:`ADFS_L`, but imaged in linear
#: logical-sector order instead of the interleaved ``.adl`` layout.
ADFS_L_SEQUENTIAL = ADFSFormat(
    surface_specs=_sequential_double_sided_specs(80),
    total_sectors=2560,
    total_bytes=655360,
    label="L",
)


def _flat_spec(total_sectors: int) -> SurfaceSpec:
    """A single surface addressing the whole image as linear 256-byte sectors."""
    return SurfaceSpec(
        num_tracks=1,
        sectors_per_track=total_sectors,
        bytes_per_sector=_ADFS_BYTES_PER_SECTOR,
        track_zero_offset_bytes=0,
        track_stride_bytes=total_sectors * _ADFS_BYTES_PER_SECTOR,
    )


#: ADFS D — 800K, Old free-space map but a New directory rooted at sector 4.
#: Modelled as a single linear surface (3200 × 256-byte sectors); the D-format
#: images in circulation are not side-interleaved. Interleaved D layout, like
#: the interleaved/linear split at 640K, is not yet disambiguated.
ADFS_D = ADFSFormat(
    surface_specs=[_flat_spec(3200)],
    total_sectors=3200,
    total_bytes=819200,
    label="D",
    new_directory=True,
)

#: ADFS E — 800K single-zone New Map with New directories. Same linear surface
#: as D (they share a size); the map/directory structure distinguishes them.
ADFS_E = ADFSFormat(
    surface_specs=[_flat_spec(3200)],
    total_sectors=3200,
    total_bytes=819200,
    label="E",
    new_map=True,
)

#: ADFS F — 1.6MB four-zone New Map with New directories. The map lives
#: mid-disc, reached via a partial disc record in the boot block at 0xC00.
ADFS_F = ADFSFormat(
    surface_specs=[_flat_spec(6400)],
    total_sectors=6400,
    total_bytes=1638400,
    label="F",
    new_map=True,
)

#: ADFS E+ — 800K single-zone New Map with Big directories.
ADFS_E_PLUS = ADFSFormat(
    surface_specs=[_flat_spec(3200)],
    total_sectors=3200,
    total_bytes=819200,
    label="E+",
    new_map=True,
    big_directories=True,
)

#: ADFS F+ — 1.6MB four-zone New Map with Big directories.
ADFS_F_PLUS = ADFSFormat(
    surface_specs=[_flat_spec(6400)],
    total_sectors=6400,
    total_bytes=1638400,
    label="F+",
    new_map=True,
    big_directories=True,
)

#: ADFS G — 3.2MB eight-zone New Map with New directories (octal density).
ADFS_G = ADFSFormat(
    surface_specs=[_flat_spec(12800)],
    total_sectors=12800,
    total_bytes=3276800,
    label="G",
    new_map=True,
)

#: ADFS G+ — 3.2MB eight-zone New Map with Big directories.
ADFS_G_PLUS = ADFSFormat(
    surface_specs=[_flat_spec(12800)],
    total_sectors=12800,
    total_bytes=3276800,
    label="G+",
    new_map=True,
    big_directories=True,
)

_ADFS_FORMATS_BY_SIZE = {
    ADFS_S.total_bytes: ADFS_S,
    ADFS_M.total_bytes: ADFS_M,
    ADFS_L.total_bytes: ADFS_L,
    ADFS_D.total_bytes: ADFS_D,
}


# The disc-image filename extensions ADFS owns. Floppy extensions map
# to a fixed ADFSFormat that ``disc create`` lays down directly; the
# ``None`` entries are recognised as ADFS for reading but cannot be
# created from the extension alone — ``.adf`` because its size is
# ambiguous (S / M / L), ``.dat`` because a hard disc needs an
# explicit capacity. This is the single source of truth for "which
# extensions mean ADFS"; the CLI's filing-system detection derives
# its ADFS extension set from these keys.
IMAGE_FORMAT_BY_EXTENSION: dict[str, "ADFSFormat | None"] = {
    ".adf": None,
    ".ads": ADFS_S,
    ".adm": ADFS_M,
    ".adl": ADFS_L,
    ".dat": None,
}


# --- Hard disc (.dat/.dsc) support ---

_DSC_SIZE = 22
_SCSI_SECTORS_PER_TRACK = 33


@dataclass(frozen=True)
class ADFSGeometry:
    """Authoritative disc geometry.

    For hard disc images this comes from the ``.dsc`` sidecar file.
    For floppies it is derived from the format constants (ADFS_S/M/L).
    """

    cylinders: int
    heads: int
    sectors_per_track: int = _SCSI_SECTORS_PER_TRACK

    @property
    def sectors_per_cylinder(self) -> int:
        """Sectors per cylinder (heads x sectors per track)."""
        return self.heads * self.sectors_per_track

    @property
    def total_sectors(self) -> int:
        """Total sectors on the disc."""
        return self.cylinders * self.sectors_per_cylinder


_FLOPPY_GEOMETRY = {
    ADFS_S.total_bytes: ADFSGeometry(cylinders=40, heads=1, sectors_per_track=16),
    ADFS_M.total_bytes: ADFSGeometry(cylinders=80, heads=1, sectors_per_track=16),
    ADFS_L.total_bytes: ADFSGeometry(cylinders=80, heads=2, sectors_per_track=16),
    # D: 5 × 1024-byte sectors/track = 20 × 256-byte sectors, 80 tracks, 2 sides.
    ADFS_D.total_bytes: ADFSGeometry(cylinders=80, heads=2, sectors_per_track=20),
}


def _new_map_geometry(disc_record: DiscRecord) -> ADFSGeometry:
    """Derive an :class:`ADFSGeometry` from a New-map disc record.

    ADFSGeometry counts ADFS's 256-byte logical sectors (as the S/M/L/D floppy
    entries do), while a New-map disc record's ``sectors_per_track`` counts its
    larger physical sectors (1024 bytes on floppies, 512 on IDE hard discs). So
    the physical count is scaled to 256-byte sectors and the cylinder count
    derived from the total, giving ``total_sectors == disc_size / 256`` — e.g.
    ADFS F becomes 80 × 2 × 40, not the degenerate 1 × 1 × 6400 the flat
    hard-disc fallback produced.
    """
    logical_per_physical = disc_record.sector_size // _ADFS_BYTES_PER_SECTOR
    logical_spt = disc_record.sectors_per_track * logical_per_physical
    heads = disc_record.heads
    sectors_per_cylinder = heads * logical_spt
    total_logical = disc_record.disc_size // _ADFS_BYTES_PER_SECTOR
    cylinders = total_logical // sectors_per_cylinder if sectors_per_cylinder else total_logical
    return ADFSGeometry(cylinders=cylinders, heads=heads, sectors_per_track=logical_spt)


def _parse_dsc(filepath: Union[str, PathLike]) -> ADFSGeometry:
    """Parse a 22-byte .dsc sidecar file.

    The .dsc file contains SCSI MODE SENSE data with disc geometry:
      Bytes 13–14: cylinders (big-endian 16-bit)
      Byte 15: number of heads
      Sectors per track is always 33.
    """
    data = Path(filepath).read_bytes()
    if len(data) != _DSC_SIZE:
        raise ADFSError(f"DSC file should be {_DSC_SIZE} bytes, got {len(data)}")
    return ADFSGeometry(
        cylinders=(data[13] << 8) | data[14],
        heads=data[15],
    )


def _hard_disc_format(geometry: ADFSGeometry, dat_size_bytes: int) -> ADFSFormat:
    """Create an ADFSFormat for a hard disc image from geometry and file size.

    ADFS addresses hard discs using linear SCSI LBA — sector N is at
    byte offset N×256 in the .dat file.  The CHS geometry from the .dsc
    file describes the physical drive but is **not** used for ADFS
    sector addressing: the 22-byte ``.dsc`` carries cylinders + heads
    only and ``_parse_dsc`` therefore always reports SPT=33 regardless
    of the actual geometry, so any addressing scheme that depended on
    SPT would silently truncate the addressable surface for non-SCSI
    interfaces (e.g. the RetroClinic Data Centre's IDE 4×64 layout).

    We model the image as a single flat surface matching ADFS's linear
    view — same shape as :meth:`ADFS.from_buffer` synthesises when no
    ``.dsc`` is present.  The geometry is recorded on the returned
    :class:`ADFSGeometry` for metadata (e.g. ``ADFS.geometry``) but
    does not affect the addressable extent.
    """
    if dat_size_bytes % _ADFS_BYTES_PER_SECTOR != 0:
        raise ADFSError(
            f"Hard disc image size ({dat_size_bytes}) is not a multiple "
            f"of the sector size ({_ADFS_BYTES_PER_SECTOR})"
        )

    total_sectors = dat_size_bytes // _ADFS_BYTES_PER_SECTOR
    del geometry  # intentionally unused — the file size is the source of truth

    spec = SurfaceSpec(
        num_tracks=1,
        sectors_per_track=total_sectors,
        bytes_per_sector=_ADFS_BYTES_PER_SECTOR,
        track_zero_offset_bytes=0,
        track_stride_bytes=dat_size_bytes,
    )

    return ADFSFormat(
        surface_specs=[spec],
        total_sectors=total_sectors,
        total_bytes=dat_size_bytes,
        label="HardDisc",
    )


def geometry_for_capacity(
    capacity_bytes: int,
    *,
    heads: int = 4,
    sectors_per_track: int = _SCSI_SECTORS_PER_TRACK,
) -> ADFSGeometry:
    """Compute a disc geometry that meets or exceeds a requested capacity.

    Returns a ``ADFSGeometry`` with the minimum number of cylinders
    needed to provide at least *capacity_bytes* of storage.

    Args:
        capacity_bytes: Minimum disc capacity in bytes.
        heads: Number of heads (default 4).
        sectors_per_track: Sectors per track (default 33).

    Returns:
        Geometry with cylinders computed from the capacity.

    Raises:
        ValueError: If capacity_bytes is not positive.
    """
    if capacity_bytes <= 0:
        raise ValueError(f"capacity_bytes must be positive, got {capacity_bytes}")

    bytes_per_cylinder = heads * sectors_per_track * _ADFS_BYTES_PER_SECTOR
    cylinders = -(-capacity_bytes // bytes_per_cylinder)  # ceiling division
    return ADFSGeometry(
        cylinders=cylinders,
        heads=heads,
        sectors_per_track=sectors_per_track,
    )


def write_dsc(filepath: Union[str, PathLike], geometry: ADFSGeometry) -> None:
    """Write a 22-byte ``.dsc`` sidecar file with SCSI disc geometry.

    The sidecar carries cylinders/heads/sectors-per-track for a hard
    disc image so :func:`ADFS.from_file` can address sectors via CHS.
    """
    _write_dsc(filepath, geometry)


def _write_dsc(filepath: Union[str, PathLike], geometry: ADFSGeometry) -> None:
    """Write a 22-byte .dsc sidecar file with SCSI disc geometry."""
    data = bytearray(_DSC_SIZE)
    data[3] = 0x08  # Speed class
    data[10] = 0x01  # Removable flag
    data[12] = 0x01  # Stepping rate
    data[13] = (geometry.cylinders >> 8) & 0xFF  # Cylinders high
    data[14] = geometry.cylinders & 0xFF  # Cylinders low
    data[15] = geometry.heads  # Heads
    data[17] = 0x80  # RWCC low
    data[19] = 0x80  # Landing zone
    data[21] = 0x01
    Path(filepath).write_bytes(data)


def write_cfg(
    filepath: Union[str, PathLike],
    geometry: ADFSGeometry,
    *,
    title: str = "",
) -> None:
    """Write a BeebSCSI/Pi1MHz ``.cfg`` extended-attributes sidecar.

    The richer counterpart to :func:`write_dsc`: its SCSI mode pages
    record sectors-per-track, so a non-default geometry (an IDE 4x64
    layout, say) round-trips faithfully rather than being reported as the
    Acorn default of 33 the way a ``.dsc`` would.
    """
    from oaknut.filesystem import BeebScsiConfig

    config = BeebScsiConfig.default()
    config.set_geometry(
        cylinders=geometry.cylinders,
        heads=geometry.heads,
        sectors_per_track=geometry.sectors_per_track,
    )
    if title:
        config.set_title(title)
    Path(filepath).write_text(config.render())


#: The length of a disc record's disc name, the title of a Big-directory disc.
_DISC_NAME_LENGTH = 10


def _check_disc_name(name: str) -> None:
    """Raise unless the disc record's Latin-1, NUL-padded disc name can hold *name*."""
    check_title(name, max_length=_DISC_NAME_LENGTH, codec="latin-1", what="disc name")


# --- Public value type ---


@dataclass(frozen=True)
class ADFSStat:
    """File/directory metadata, analogous to os.stat_result.

    Conforms to :class:`oaknut.file.Stat` — :attr:`access` is
    synthesised from the per-owner / per-public bits, and
    :attr:`date` is always ``None`` (ADFS dates live at the
    directory level and are not currently surfaced here).
    """

    length: int
    load_address: int
    exec_address: int
    locked: bool
    owner_read: bool
    owner_write: bool
    owner_execute: bool
    public_read: bool
    public_write: bool
    public_execute: bool
    is_directory: bool
    #: The private bit, canonical ``PL`` (bit 7).
    private: bool = False

    @property
    def access(self) -> Access:
        """Access flags as an ``Access`` IntFlag, suitable for ``chmod()``.

        Read through the ADFS access convention.
        """
        return ADFS_ACCESS.to_canonical(
            _ADFSRawAttributes(
                owner_read=self.owner_read,
                owner_write=self.owner_write,
                locked=self.locked,
                directory=self.is_directory,
                owner_execute=self.owner_execute,
                public_read=self.public_read,
                public_write=self.public_write,
                public_execute=self.public_execute,
                private=self.private,
            )
        )

    @property
    def date(self) -> None:
        """ADFS does not surface per-entry dates here — always ``None``."""
        return None


def _entry_to_stat(entry: _ADFSDirectoryEntry) -> ADFSStat:
    """Convert an internal directory entry to a public ADFSStat."""
    return ADFSStat(
        length=entry.length,
        load_address=entry.load_address,
        exec_address=entry.exec_address,
        locked=entry.attributes.locked,
        owner_read=entry.attributes.owner_read,
        owner_write=entry.attributes.owner_write,
        owner_execute=entry.attributes.owner_execute,
        public_read=entry.attributes.public_read,
        public_write=entry.attributes.public_write,
        public_execute=entry.attributes.public_execute,
        is_directory=entry.attributes.directory,
        private=entry.attributes.private,
    )


# --- ADFSPath ---


class ADFSPath(AcornPath):
    EntryExistsError = ADFSEntryExistsError
    DirectoryError = ADFSPathError
    supports_title = True

    """A path within an ADFS filesystem, inspired by pathlib.Path.

    ADFSPath objects are lightweight handles that reference an ADFS
    filesystem and a normalised absolute path string. They do not
    cache directory contents, so they always reflect the current
    state of the disc image.

    Navigation uses the ``/`` operator::

        games = adfs.root / "Games"
        elite = games / "Elite"

    Iterate over directory contents::

        for child in games:
            print(child.name)

    Read file data::

        data = elite.read_bytes()
    """

    def __init__(self, adfs: ADFS, path: str):
        self._adfs = adfs
        self._path = path

    # --- Navigation ---

    def __truediv__(self, name: str) -> ADFSPath:
        # A leading $ is Acorn's absolute-path marker, so start again from
        # the root. Anywhere else it is the name of an object.
        if name == "$" or name.startswith("$."):
            return AcornPath.__truediv__(self._root(), name[2:])
        return AcornPath.__truediv__(self, name)

    def _join_name(self, name: str) -> ADFSPath:
        if self._path == "$":
            return ADFSPath(self._adfs, f"$.{name}")
        return ADFSPath(self._adfs, f"{self._path}.{name}")

    def _root(self) -> ADFSPath:
        return ADFSPath(self._adfs, "$")

    def _root_parts(self) -> tuple[str, ...]:
        return ("$",)

    @property
    def parent(self) -> ADFSPath:
        """Parent directory."""
        parts = self._path.split(".")
        if len(parts) <= 1:
            return self  # Root's parent is itself
        return ADFSPath(self._adfs, ".".join(parts[:-1]))

    @property
    def name(self) -> str:
        """Final component of the path."""
        return self._path.split(".")[-1]

    @property
    def parts(self) -> tuple[str, ...]:
        """Path components as a tuple, e.g. ``("$", "Games", "Elite")``."""
        return tuple(self._path.split("."))

    @property
    def path(self) -> str:
        """Full path string, e.g. ``"$.Games.Elite"``."""
        return self._path

    # --- Querying ---

    @resolving_io
    def exists(self) -> bool:
        """Check whether this path exists on disc."""
        if self._path == "$":
            return True
        try:
            self._resolve()
            return True
        except ADFSPathError:
            return False

    @resolving_io
    def is_dir(self) -> bool:
        """Check whether this path is a directory."""
        if self._path == "$":
            return True
        try:
            _, entry = self._resolve()
            return entry.is_directory
        except ADFSPathError:
            return False

    @resolving_io
    def is_file(self) -> bool:
        """Check whether this path is a file (not a directory)."""
        if self._path == "$":
            return False
        try:
            _, entry = self._resolve()
            return not entry.is_directory
        except ADFSPathError:
            return False

    @resolving_io
    def stat(self) -> ADFSStat:
        """Return metadata for this path.

        Raises:
            ADFSPathError: If the path does not exist.
        """
        if self._path == "$":
            return ADFSStat(
                length=self._adfs._dir_format.size_in_bytes,
                load_address=0,
                exec_address=0,
                locked=False,
                owner_read=True,
                owner_write=True,
                owner_execute=False,
                public_read=True,
                public_write=False,
                public_execute=False,
                is_directory=True,
            )
        _, entry = self._resolve()
        return _entry_to_stat(entry)

    @property
    def title(self) -> str:
        """Directory title (up to 19 characters).

        Distinct from the directory name: the name is the structural
        component used in paths; the title is a human-readable label
        stored inside the directory block.

        Raises:
            ADFSPathError: If this path is a file, not a directory.
        """
        directory = self._resolve_as_directory()
        return directory.title

    @title.setter
    def title(self, value: str) -> None:
        """Set directory title.

        Raises:
            ADFSPathError: If this path is a file, not a directory.
            InvalidTitleError: If the directory format cannot store *value*.
            TitleNotSupportedError: If the directory format has no title.
        """
        self._adfs._dir_format.validate_title(value)
        if self._path == "$":
            disc_address = self._adfs._root_address
        else:
            _, entry = self._resolve()
            if not entry.is_directory:
                raise ADFSPathError(f"'{self._path}' is not a directory")
            disc_address = entry.indirect_disc_address

        directory = self._adfs._read_directory_at(disc_address)
        updated = _ADFSDirectory(
            name=directory.name,
            title=value,
            parent_address=directory.parent_address,
            disc_address=directory.disc_address,
            entries=directory.entries,
            sequence_number=directory.sequence_number,
            signature=directory.signature,
        )
        self._adfs._write_directory_at(updated, disc_address)

    # --- Directory operations ---

    @resolving_io
    def iterdir(self) -> Iterator[ADFSPath]:
        """Iterate over directory contents.

        Raises:
            ADFSPathError: If this path is not a directory or doesn't exist.
        """
        directory = self._resolve_as_directory()
        for entry in directory.entries:
            yield self._join_name(entry.name)

    # --- File operations ---

    @resolving_io
    def read_bytes(self) -> bytes:
        """Read file contents.

        Raises:
            ADFSPathError: If the path doesn't exist or is a directory.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot read root directory as file")
        _, entry = self._resolve()
        if entry.is_directory:
            raise ADFSPathError(f"'{self._path}' is a directory, not a file")
        try:
            return self._adfs._read_file_data(entry)
        except ADFSBeyondImageError as exc:
            # Only the path knows which file this is; name it.
            raise exc.naming(self._path) from None

    @resolving_io
    def read_basic(self) -> str:
        """Read a BBC BASIC program and return its detokenised source.

        Composes :meth:`read_bytes` with
        :func:`oaknut.dfs.basic.detokenise`. Never compose a BASIC
        program with :meth:`read_text` — tokenised BASIC is bytecode,
        not text, and decoding it through a character codec will
        produce garbage.

        Raises:
            ADFSPathError: If the path doesn't exist or is a directory.
            DetokeniseError: If the stored program is not valid tokenised
                BBC BASIC.
        """
        return basic.detokenise(self.read_bytes())

    @resolving_io
    def write_bytes(
        self,
        data: bytes,
        *,
        load_address: int | None = None,
        exec_address: int | None = None,
        access: "Access | None" = None,
        date: object = None,
        filetype: int | None = None,
        datestamp: datetime | None = None,
    ) -> None:
        """Write file contents, creating or overwriting the file.

        ``access`` accepts a :class:`oaknut.file.Access` value, applied
        through the disc's access convention (so a New-format disc drops
        owner execute). ``None`` gives a new file the default ``WR/R`` and
        leaves a replaced file's access as it was.

        Given no load or execution address, the file is stamped as RISC OS
        stamps a file it saves — on the Arthur/RISC OS formats (see
        :attr:`ADFS.uses_typed_metadata`), with a filetype and the time of
        writing. The filetype is *filetype*, else a replaced file's own,
        else Data (``&FFD``); the time is *datestamp*, else now. The 8-bit
        S/M/L formats leave load/exec zero unless *filetype* or *datestamp*
        is given. Explicit addresses are stored as given; they share the
        load/exec fields with a filetype and datestamp, so the two cannot
        be combined.

        ``date`` is accepted for cross-filesystem signature uniformity
        but silently ignored at this layer.

        Args:
            data: File contents.
            load_address: Load address; stamps the file when omitted.
            exec_address: Execution address; stamps the file when omitted.
            filetype: RISC OS filetype for the stamp.
            datestamp: Naive datetime for the stamp; pass one for
                deterministic output.

        Raises:
            ADFSPathError: If this path is the root directory.
            ADFSDiscFullError: If the disc has insufficient free space.
            ADFSDirectoryFullError: If the parent directory is full.
            ValueError: If an address is combined with *filetype* or
                *datestamp*.
        """
        del date  # accepted for signature uniformity only

        if self._path == "$":
            raise ADFSPathError("Cannot write to root directory")

        parts = self._path.split(".")
        if len(parts) < 2 or parts[0] != "$":
            raise ADFSPathError(f"Invalid path: {self._path!r}")
        _validate_adfs_leaf(parts[-1], self._adfs._name_grammar)

        addressed = load_address is not None or exec_address is not None
        if addressed and (filetype is not None or datestamp is not None):
            raise ValueError(
                "a load or execution address cannot be combined with a filetype "
                "or datestamp: they share the load/exec fields"
            )
        if addressed:
            load_address = load_address or 0
            exec_address = exec_address or 0
        elif self._adfs.uses_typed_metadata or filetype is not None or datestamp is not None:
            if filetype is None:
                filetype = self._replaced_filetype()
            load_address, exec_address = _stamped_load_exec(
                _DATA_FILETYPE if filetype is None else filetype,
                datetime.now() if datestamp is None else datestamp,
            )
        else:
            load_address = exec_address = 0

        self._adfs._write_file(
            parts,
            data,
            load_address,
            exec_address,
            None if access is None else Access(int(access)),
        )

    def _replaced_filetype(self) -> int | None:
        """The filetype of the typed file this write replaces, if any."""
        if not self.exists() or self.is_dir():
            return None
        stat = self.stat()
        if not is_datestamped(stat.load_address, stat.exec_address):
            return None
        return (stat.load_address >> 8) & 0xFFF

    @resolving_io
    def write_basic(
        self,
        source: str,
        *,
        load_address: int = basic.BBC_BASIC_LOAD_ADDRESS,
        exec_address: int = 0,
        access: "Access | None" = None,
    ) -> None:
        """Write a BBC BASIC program, tokenising the source first.

        Composes :func:`oaknut.dfs.basic.tokenise` with
        :meth:`write_bytes`. Defaults the load address to the BBC
        Micro's canonical ``0x1900``; pass
        :data:`oaknut.dfs.basic.ELECTRON_BASIC_LOAD_ADDRESS` for
        Electron programs.

        Args:
            source: BBC BASIC source text.
            load_address: Load address (default ``0x1900``).
            exec_address: Execution address (default 0).
            access: Access flags (see :meth:`write_bytes`).

        Raises:
            ADFSPathError: If this path is the root directory.
            ADFSDiscFullError: If the disc has insufficient free space.
            ADFSDirectoryFullError: If the parent directory is full.
            TokeniseError: If the source is not valid BBC BASIC.
        """
        self.write_bytes(
            basic.tokenise(source),
            load_address=load_address,
            exec_address=exec_address,
            access=access,
        )

    @resolving_io
    def unlink(self) -> None:
        """Delete this file.

        Raises:
            ADFSPathError: If the path is root, doesn't exist, or is a directory.
            ADFSFileLockedError: If the file is locked.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot unlink root directory")
        self._adfs._unlink_file(self._path.split("."))

    @resolving_io
    def mkdir(
        self,
        *,
        parents: bool = False,
        exist_ok: bool = False,
        datestamp: datetime | None = None,
    ) -> None:
        """Create a new directory at this path.

        Mirrors :meth:`pathlib.Path.mkdir`.

        On the Arthur/RISC OS formats (those whose load/exec hold a
        filetype and datestamp — see :attr:`ADFS.uses_typed_metadata`),
        the new directory is stamped as RISC OS stamps one: the Data
        (``&FFD``) type and the time of its creation. The 8-bit S/M/L
        formats leave load/exec zero unless a *datestamp* is given.

        Args:
            parents: If ``True``, missing intermediate directories are
                created. Default ``False`` raises when any ancestor is
                absent.
            exist_ok: If ``True``, do not raise when this path already
                resolves to a directory. A non-directory at the path
                still raises. Default ``False``.
            datestamp: The naive datetime to stamp the directory (and
                any ancestors ``parents`` creates) with. Defaults to now
                on the typed formats; pass one for deterministic output.

        Raises:
            ADFSPathError: If the path is root, parent is not found
                (and ``parents`` is ``False``), or already exists
                as a file. Also when ``exist_ok`` is ``False`` and
                the path already exists.
            ADFSDiscFullError: If the disc has insufficient free space.
            ADFSDirectoryFullError: If the parent directory is full.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot mkdir root directory")
        _validate_adfs_leaf(self._path.split(".")[-1], self._adfs._name_grammar)

        # Resolve "now" once, so the ancestors created below share it, and
        # encode before creating anything, so an out-of-range datestamp
        # leaves no directory behind.
        if datestamp is None and self._adfs.uses_typed_metadata:
            datestamp = datetime.now()
        if datestamp is None:
            load_address = exec_address = 0
        else:
            load_address, exec_address = _stamped_load_exec(_DATA_FILETYPE, datestamp)

        if parents:
            parent = self.parent
            if not parent.exists():
                parent.mkdir(parents=True, exist_ok=True, datestamp=datestamp)

        if exist_ok and self.exists():
            if self.is_dir():
                return
            raise ADFSPathError(f"'{self._path}' already exists as a file")

        self._adfs._mkdir(
            self._path.split("."), load_address=load_address, exec_address=exec_address
        )

    @resolving_io
    def rmdir(self) -> None:
        """Remove an empty directory.

        Raises:
            ADFSPathError: If the path is root, doesn't exist, is not a
                directory, or is not empty.
            ADFSFileLockedError: If the directory is locked.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot rmdir root directory")
        self._adfs._rmdir(self._path.split("."))

    @resolving_io
    def rename(self, target: Union[str, ADFSPath]) -> ADFSPath:
        """Rename this file or directory, returning the new path.

        Moving across directories is supported.

        Args:
            target: New path (ADFSPath or string like ``"$.NewName"``).

        Returns:
            ADFSPath for the new location.

        Raises:
            ADFSPathError: If this path doesn't exist, or target already exists.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot rename root directory")

        if isinstance(target, ADFSPath):
            target_path = target._path
        else:
            target_path = target

        target_parts = target_path.split(".")
        _validate_adfs_leaf(target_parts[-1], self._adfs._name_grammar)
        self._adfs._rename(self._path.split("."), target_parts)
        return ADFSPath(self._adfs, target_path)

    @resolving_io
    def lock(self) -> None:
        """Lock this file.

        Raises:
            ADFSPathError: If the path is root or doesn't exist.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot lock root directory")
        self._adfs._set_locked(self._path.split("."), True)

    @resolving_io
    def unlock(self) -> None:
        """Unlock this file.

        Raises:
            ADFSPathError: If the path is root or doesn't exist.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot unlock root directory")
        self._adfs._set_locked(self._path.split("."), False)

    @resolving_io
    def chmod(self, access: int) -> None:
        """Set access attributes, replacing the current ones.

        Uses the ``Access`` IntFlag enum::

            from oaknut.adfs.directory import Access
            path.chmod(Access.R | Access.W | Access.L)

        The owner R, W, E and L and public R and W attributes are replaced.
        The directory, public-execute and private attributes, which the
        canonical ``Access`` word cannot express, are kept.

        Args:
            access: Combination of ``Access`` flags.

        Raises:
            ADFSPathError: If the path is root or doesn't exist.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot chmod root directory")
        self._adfs._chmod(self._path.split("."), access)

    @resolving_io
    def set_load_address(self, address: int) -> None:
        """Set the load address without rewriting the file data.

        Raises:
            ADFSPathError: If the path is root or doesn't exist.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot set load address of root directory")
        self._adfs._set_load_address(self._path.split("."), address)

    @resolving_io
    def set_exec_address(self, address: int) -> None:
        """Set the exec address without rewriting the file data.

        Raises:
            ADFSPathError: If the path is root or doesn't exist.
        """
        if self._path == "$":
            raise ADFSPathError("Cannot set exec address of root directory")
        self._adfs._set_exec_address(self._path.split("."), address)

    # --- Host filesystem transfer ---

    def export_file(
        self,
        target_filepath: Union[str, PathLike],
        *,
        meta_format: MetaFormat | None = DEFAULT_EXPORT_META_FORMAT,
        owner: int = 0,
        typed_metadata: bool | None = None,
    ) -> Path:
        """Export file to host filesystem, emitting Acorn metadata.

        Args:
            target_filepath: Destination path on the host.
            meta_format: How to encode metadata. Defaults to traditional
                INF sidecar. Pass ``None`` to write only the data.
                Filename-encoded formats rewrite the target filename.
            owner: Econet owner ID, used only by PiEconetBridge formats.
            typed_metadata: Whether load/exec words carrying the RISC OS
                ``&FFF`` marker hold a filetype and datestamp, which
                ``MetaFormat.FILENAME_RISCOS`` then writes as ``,xxx``.
                Defaults to the disc's shape: ``True`` on the Arthur and
                RISC OS shapes, ``False`` on the 8-bit S, M and L shapes.

        Returns:
            The actual path that was written. Equal to *target_filepath*
            except for filename-encoded formats.
        """
        _, entry = self._resolve()
        data = self.read_bytes()
        meta = AcornMeta(
            load_address=entry.load_address,
            exec_address=entry.exec_address,
            access=int(_entry_to_stat(entry).access),
        )
        return export_with_metadata(
            data,
            Path(target_filepath),
            meta,
            meta_format=meta_format,
            owner=owner,
            filename=self.name,
            name_encoding=self._adfs._name_grammar.codec,
            typed_metadata=(
                self._adfs.uses_typed_metadata if typed_metadata is None else typed_metadata
            ),
        )

    def import_file(
        self,
        source_filepath: Union[str, PathLike],
        *,
        meta_formats: Sequence[MetaFormat] = DEFAULT_IMPORT_META_FORMATS,
    ) -> None:
        """Import a file from the host filesystem.

        The ADFS filename is taken from this ``ADFSPath``, not from the
        source file or any sidecar. Metadata is resolved by trying
        *meta_formats* in order; the first reader to match wins. The
        full Acorn attribute byte (R/W/E/L/PR/PW) is applied via
        :meth:`chmod` after the data has been written, so owner-execute
        and public permissions round-trip losslessly via
        ``MetaFormat.INF_PIEB`` or either xattr format.

        Args:
            source_filepath: Path to the source file on the host.
            meta_formats: Ordered cascade of metadata schemes to try.
                Defaults to ``DEFAULT_IMPORT_META_FORMATS``.
        """
        source = Path(source_filepath)
        data = source.read_bytes()
        _, _, meta = import_with_metadata(source, meta_formats=meta_formats)

        load_address = meta.load_address or 0
        exec_address = meta.exec_address or 0
        access = meta.access

        self.write_bytes(
            data,
            load_address=load_address,
            exec_address=exec_address,
            access=None if access is None else Access(access),
        )

    # --- Protocols ---

    def __str__(self) -> str:
        return self._path

    def __repr__(self) -> str:
        return f"ADFSPath({self._path!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ADFSPath):
            return NotImplemented
        return self._adfs is other._adfs and _name_key(self._path) == _name_key(other._path)

    def __hash__(self) -> int:
        return hash(_name_key(self._path))

    @resolving_io
    def __contains__(self, name: str) -> bool:
        """Check if *name* exists in this directory."""
        directory = self._resolve_as_directory()
        return directory.find(name) is not None

    # --- Internal helpers ---

    def _resolve(self) -> tuple[_ADFSDirectory, _ADFSDirectoryEntry]:
        """Navigate the directory tree to find this path's entry.

        Returns:
            (parent_directory, entry) tuple.

        Raises:
            ADFSPathError: If the path doesn't exist.
        """
        parts = self._path.split(".")
        if not parts or parts[0] != "$":
            raise ADFSPathError(f"Path must start with '$': {self._path!r}")

        if len(parts) == 1:
            raise ADFSPathError("Cannot resolve root directory as an entry")

        current_dir = self._adfs._read_root_directory()

        for i, component in enumerate(parts[1:], 1):
            entry = current_dir.find(component)
            if entry is None:
                partial = ".".join(parts[: i + 1])
                raise ADFSPathError(f"'{component}' not found in '{partial}'")

            if i < len(parts) - 1:
                # Need to descend into this directory
                if not entry.is_directory:
                    partial = ".".join(parts[: i + 1])
                    raise ADFSPathError(f"'{partial}' is not a directory")
                current_dir = self._adfs._read_directory_at(entry.indirect_disc_address)

        return current_dir, entry

    def _resolve_as_directory(self) -> _ADFSDirectory:
        """Resolve this path as a directory.

        Raises:
            ADFSPathError: If the path is not a directory.
        """
        if self._path == "$":
            return self._adfs._read_root_directory()

        parent_dir, entry = self._resolve()
        if not entry.is_directory:
            raise ADFSPathError(f"'{self._path}' is not a directory")
        return self._adfs._read_directory_at(entry.indirect_disc_address)


# --- ADFS filesystem handle ---


def _detect_format(buffer_size: int) -> ADFSFormat:
    """Detect ADFS format from image file size.

    Raises:
        ADFSError: If the size doesn't match any known ADFS floppy format.
    """
    fmt = _ADFS_FORMATS_BY_SIZE.get(buffer_size)
    if fmt is None:
        sizes = ", ".join(f"{f.total_bytes} ({f.label})" for f in _ADFS_FORMATS_BY_SIZE.values())
        raise ADFSError(f"Unrecognised ADFS image size: {buffer_size} bytes. Expected {sizes}.")
    return fmt


def _directory_tree_reading(buffer: memoryview, fmt: ADFSFormat) -> tuple[int, bool]:
    """How much of the directory tree parses under a candidate layout.

    The two 640K layouts (interleaved ``.adl`` and linear) differ only
    once a directory's sectors cross a track boundary, so the cheapest
    reliable discriminator is to walk every directory and see which layout
    keeps producing valid 'Hugo'/'Nick' signatures and matching tails.

    Returns the number of directories read and whether the whole tree was.
    """
    geom = _FLOPPY_GEOMETRY.get(len(buffer))
    try:
        adfs = ADFS._from_buffer_with_format(buffer, fmt, geom)
    except ADFSDirectoryError:
        return 0, False
    directories, errors = adfs._walk_directory_tree()
    return len(directories), not errors


def _disambiguate_640k_layout(buffer: memoryview, *, prefer_sequential: bool = False) -> ADFSFormat:
    """Choose the interleaved or linear 640K layout by content.

    Both candidates are tried; the one whose directory tree traverses
    cleanly wins. When both traverse (a disc whose every directory lives
    in track 0 side 0, where the layouts coincide and so reads are
    byte-identical) the choice is cosmetic, and *prefer_sequential* — set
    from the image's extension as a tiebreak — decides. The interleaved
    ``.adl`` layout remains the default.

    A damaged disc may traverse under neither; then the layout that reads
    more of its directories wins, since the wrong one reads past track 0
    only by chance. A tie again falls to *prefer_sequential*, and the
    normal parse path surfaces a precise error for what cannot be read.
    """
    ordered = (ADFS_L_SEQUENTIAL, ADFS_L) if prefer_sequential else (ADFS_L, ADFS_L_SEQUENTIAL)
    directories_read: list[int] = []
    for fmt in ordered:
        count, traverses = _directory_tree_reading(buffer, fmt)
        if traverses:
            return fmt
        directories_read.append(count)
    # index() finds the first of equals, so the preferred layout wins a tie.
    return ordered[directories_read.index(max(directories_read))]


def _initialise_old_free_space_map(
    unified: UnifiedDisc,
    total_sectors: int,
    boot_option: int = 0,
    used_sectors: int | None = None,
) -> None:
    """Write an empty old-format free space map to sectors 0–1.

    *used_sectors* is the count of sectors occupied by the map and root
    directory before free space begins; it defaults to the S/M/L layout
    (map + 5-sector Old directory). The D format passes a larger value
    because its root is an 8-sector New directory placed at sector 4.
    """
    from oaknut.adfs.free_space_map import _calculate_old_map_checksum

    data = unified.sector_range(0, 2)

    # Single free space entry: everything after the root directory
    if used_sectors is None:
        used_sectors = _OLD_FSM_SECTORS + _OLD_DIR_SECTORS  # 7
    free_start = used_sectors
    free_length = total_sectors - used_sectors

    # FreeStart[0] at 0x000 (3 bytes LE)
    data[0x000] = free_start & 0xFF
    data[0x001] = (free_start >> 8) & 0xFF
    data[0x002] = (free_start >> 16) & 0xFF

    # FreeLen[0] at 0x100 (3 bytes LE)
    data[0x100] = free_length & 0xFF
    data[0x101] = (free_length >> 8) & 0xFF
    data[0x102] = (free_length >> 16) & 0xFF

    # OldSize at 0x0FC (3 bytes LE)
    data[0x0FC] = total_sectors & 0xFF
    data[0x0FD] = (total_sectors >> 8) & 0xFF
    data[0x0FE] = (total_sectors >> 16) & 0xFF

    # Boot option at 0x1FD
    data[0x1FD] = boot_option

    # FreeEnd pointer at 0x1FE (1 entry × 3 bytes)
    data[0x1FE] = 3

    # Calculate and write checksums
    data[0x0FF] = _calculate_old_map_checksum(data, 0x000)
    data[0x1FF] = _calculate_old_map_checksum(data, 0x100)


def _initialise_old_root_directory(
    unified: UnifiedDisc,
    title: str = "",
) -> None:
    """Write an empty old-format root directory to sectors 2–6."""
    data = unified.sector_range(_OLD_MAP_ROOT_SECTOR, _OLD_DIR_SECTORS)

    # Header
    data[0x00] = 0  # StartMasSeq
    data[0x01:0x05] = b"Hugo"  # StartName

    # Zero the entries area — required when reinitialising an
    # existing directory (e.g. during compact).
    for i in range(0x05, 0x4CB):
        data[i] = 0

    # Tail at offset 0x4CB
    tail = 0x4CB
    data[tail] = 0x00  # OldDirLastMark

    # Directory name: "$" + null padding
    data[tail + 1] = ord("$")
    # Bytes tail+2 through tail+10 are zero (already)

    # Parent address: root's parent is itself (sector 2 = 0x000002)
    data[tail + 11] = _OLD_MAP_ROOT_SECTOR & 0xFF
    data[tail + 12] = (_OLD_MAP_ROOT_SECTOR >> 8) & 0xFF
    data[tail + 13] = (_OLD_MAP_ROOT_SECTOR >> 16) & 0xFF

    # Title (19 bytes, null-terminated)
    title_bytes = title.encode("ascii")[:19]
    for i, b in enumerate(title_bytes):
        data[tail + 14 + i] = b

    # Reserved (14 bytes): already zero

    # EndMasSeq
    data[tail + 47] = 0  # Must match StartMasSeq
    # EndName
    data[tail + 48 : tail + 52] = b"Hugo"
    # DirCheckByte: zero, as 8-bit ADFS writes it
    data[tail + 52] = 0x00


def _initialise_d_blank(
    unified: UnifiedDisc,
    total_sectors: int,
    title: str,
    boot_option: int,
) -> None:
    """Lay down a blank D format: Old map with a New directory root at sector 4.

    The Old free-space map reserves the map (sectors 0–1), the 1024-byte-sector
    padding (2–3) and the 8-sector New directory root (4–11), so free space
    begins at sector 12. The root is a "Nick"-signed New directory.
    """
    dir_format = NewDirectoryFormat()
    root_sector = _D_MAP_ROOT_SECTOR  # 4
    used_sectors = root_sector + dir_format.size_in_sectors  # 12
    _initialise_old_free_space_map(unified, total_sectors, boot_option, used_sectors=used_sectors)

    root_dir = _ADFSDirectory(
        name="$",
        title=title,
        parent_address=root_sector,
        disc_address=root_sector,
        entries=(),
        sequence_number=0,
        signature=b"Nick",
    )
    root_data = unified.sector_range(root_sector, dir_format.size_in_sectors)
    dir_format.serialize(root_dir, root_data)


def _initialise_new_map_blank(
    unified: UnifiedDisc,
    total_sectors: int,
    title: str,
    boot_option: int,
    big_directories: bool = False,
) -> DiscRecord:
    """Lay down a blank New Map disc and its empty root directory.

    The New Map counterpart of :func:`_initialise_old_free_space_map` plus
    :func:`_initialise_old_root_directory`. Handles the E/F (New directory) and
    E+/F+ (Big directory) shapes; the ``+`` shapes give the root its own
    fragment so it can grow. Returns the disc record so the caller can build the
    :class:`NewMap` over the finished image.
    """
    # Pick the disc-record builder by total size: E (800K), F (1.6MB) or
    # G (3.2MB), each with a Big-directory (``+``) variant.
    total_bytes = total_sectors * _ADFS_BYTES_PER_SECTOR
    builders = {
        ADFS_E.total_bytes: (e_disc_record, e_plus_disc_record),
        ADFS_F.total_bytes: (f_disc_record, f_plus_disc_record),
        ADFS_G.total_bytes: (g_disc_record, g_plus_disc_record),
    }
    plain, plus = builders[total_bytes]
    builder = plus if big_directories else plain
    dr = builder(title, boot_option=boot_option)
    _lay_down_new_map(unified, dr, title)
    return dr


def _lay_down_new_map(unified: UnifiedDisc, dr: DiscRecord, title: str) -> None:
    """Write the map, boot block and empty root for a New Map disc record.

    Shared by every New Map create path (floppy and hard disc). The ``+`` shapes
    (a disc record with ``format_version >= 1``) use Big directories and give
    the root its own fragment so it can grow; the rest use New directories.
    """
    big = dr.uses_big_directories
    dir_format: ADFSDirectoryFormat = BigDirectoryFormat() if big else NewDirectoryFormat()
    total_sectors = dr.disc_size // _ADFS_BYTES_PER_SECTOR
    full = unified.sector_range(0, total_sectors)
    root_fragment_id = (dr.root >> 8) if big else None

    if dr.nzones > 1:
        root_address = format_blank_f(
            full, dr, dir_format.size_in_bytes, root_fragment_id=root_fragment_id
        )
    else:
        root_address = format_blank_single_zone(
            full, dr, dir_format.size_in_bytes, root_fragment_id=root_fragment_id
        )

    root_dir = _ADFSDirectory(
        name="$",
        title="" if big else title,
        parent_address=dr.root,
        disc_address=dr.root,
        entries=(),
        sequence_number=0,
        signature=b"SBPr" if big else b"Nick",
        big_dir_size=dir_format.size_in_bytes if big else 0,
    )
    root_data = unified.sector_range(
        root_address // _ADFS_BYTES_PER_SECTOR, dir_format.size_in_sectors
    )
    dir_format.serialize(root_dir, root_data)


@contextmanager
def _create_image_file(
    filepath: Path,
    fmt: ADFSFormat,
    geometry: ADFSGeometry,
    title: str,
    boot_option: int,
) -> Iterator[ADFS]:
    """Write a blank image file, initialise ADFS structures, and yield an ADFS handle."""
    # Refuse an unstorable title before writing the file.
    fmt.validate_title(title)
    with open(filepath, "wb") as f:
        f.write(b"\x00" * fmt.total_bytes)

    with ExitStack() as stack:
        # Unwound last-in first-out: the handle closes (releasing its view
        # of the mapping) before the mapping is flushed and closed, and the
        # file after that.
        f = stack.enter_context(open(filepath, "r+b"))
        mm = stack.enter_context(mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_WRITE))
        stack.callback(mm.flush)
        unified = stack.enter_context(
            UnifiedDisc(DiscImage(stack.enter_context(memoryview(mm)), fmt.surface_specs))
        )

        if fmt.new_map:
            disc_record = _initialise_new_map_blank(
                unified,
                fmt.total_sectors,
                title,
                boot_option,
                big_directories=fmt.big_directories,
            )
            new_map = _new_map_over(unified, disc_record)
            dir_format = BigDirectoryFormat() if fmt.big_directories else NewDirectoryFormat()
            adfs = ADFS(unified, dir_format, None, geometry, disc_record.root, new_map=new_map)
        elif fmt.new_directory:
            _initialise_d_blank(unified, fmt.total_sectors, title, boot_option)
            fsm = OldFreeSpaceMap(unified.sector_range(0, 2))
            adfs = ADFS(unified, NewDirectoryFormat(), fsm, geometry, _D_MAP_ROOT_SECTOR)
        else:
            _initialise_old_free_space_map(unified, fmt.total_sectors, boot_option)
            _initialise_old_root_directory(unified, title)

            fsm = OldFreeSpaceMap(unified.sector_range(0, 2))
            adfs = ADFS(unified, OldDirectoryFormat(), fsm, geometry)
        yield stack.enter_context(adfs)


def _floppy_format_from_extension(ext: str) -> ADFSFormat:
    """Pick a floppy :class:`ADFSFormat` from a lowercase extension.

    Recognises ``.ads``, ``.adm`` and ``.adl``. Anything else —
    including the historically-ambiguous ``.adf`` (used for both S
    and M sizes) — raises :class:`ADFSFormatError`.
    """
    table = {".ads": ADFS_S, ".adm": ADFS_M, ".adl": ADFS_L}
    if ext not in table:
        raise ADFSFormatError(
            f"cannot pick a default ADFS format for extension {ext!r}; "
            "pass adfs_format= explicitly (ADFS_S, ADFS_M, or ADFS_L)"
        )
    return table[ext]


@contextmanager
def _create_floppy_file(
    filepath: Path,
    *,
    adfs_format: ADFSFormat,
    title: str,
    boot_option: int,
) -> Iterator[ADFS]:
    """Create a floppy disc image file."""
    if adfs_format is None:
        raise ValueError("Floppy disc images require an adfs_format (ADFS_S, ADFS_M, or ADFS_L)")
    geom = _FLOPPY_GEOMETRY.get(adfs_format.total_bytes)
    if geom is None:
        spec = adfs_format.surface_specs[0]
        geom = ADFSGeometry(
            cylinders=spec.num_tracks,
            heads=len(adfs_format.surface_specs),
            sectors_per_track=spec.sectors_per_track,
        )
    with _create_image_file(filepath, adfs_format, geom, title, boot_option) as adfs:
        yield adfs


#: The geometry sidecars ``create_file`` can emit next to a hard-disc
#: ``.dat``: the 22-byte binary ``.dsc``, and the BeebSCSI/Pi1MHz ``.cfg``.
SIDECAR_DSC = "dsc"
SIDECAR_CFG = "cfg"
_DEFAULT_SIDECARS = (SIDECAR_DSC,)


@contextmanager
def _create_hard_disc_file(
    filepath: Path,
    *,
    adfs_format: ADFSFormat,
    capacity_bytes: int,
    cylinders: int,
    heads: int,
    sectors_per_track: int,
    title: str,
    boot_option: int,
    sidecars: tuple[str, ...] = _DEFAULT_SIDECARS,
) -> Iterator[ADFS]:
    """Create a hard disc image file with geometry sidecar(s).

    *sidecars* selects which geometry sidecars are written next to the
    ``.dat``: ``"dsc"`` (the default 22-byte binary descriptor) and/or
    ``"cfg"`` (the BeebSCSI/Pi1MHz extended-attributes file).
    """
    if adfs_format is not None:
        raise ValueError(
            "Cannot specify adfs_format for hard disc images; "
            "use capacity_bytes or cylinders/heads instead"
        )
    if capacity_bytes is not None and cylinders is not None:
        raise ValueError("Specify either capacity_bytes or cylinders, not both")

    if capacity_bytes is not None:
        geometry = geometry_for_capacity(
            capacity_bytes,
            heads=heads,
            sectors_per_track=sectors_per_track,
        )
    elif cylinders is not None:
        geometry = ADFSGeometry(
            cylinders=cylinders,
            heads=heads,
            sectors_per_track=sectors_per_track,
        )
    else:
        raise ValueError(
            "Hard disc images require either capacity_bytes or cylinders to be specified"
        )

    total_bytes = (
        geometry.cylinders * geometry.heads * geometry.sectors_per_track * _ADFS_BYTES_PER_SECTOR
    )
    fmt = _hard_disc_format(geometry, total_bytes)
    # Refuse an unstorable title before writing any file.
    fmt.validate_title(title)

    dat_filepath = filepath.with_suffix(".dat")
    if SIDECAR_DSC in sidecars:
        _write_dsc(filepath.with_suffix(".dsc"), geometry)
    if SIDECAR_CFG in sidecars:
        write_cfg(filepath.with_suffix(".cfg"), geometry, title=title)

    with _create_image_file(dat_filepath, fmt, geometry, title, boot_option) as adfs:
        yield adfs


class ADFS:
    """Handle to an open ADFS disc image.

    The ADFS object provides disc-level metadata and serves as the factory
    for ADFSPath objects. File and directory operations are performed through
    ADFSPath.

    Example::

        with ADFS.from_file("games.adf") as adfs:
            games = adfs.root / "Games"
            for entry in games:
                print(entry.name, entry.stat().length)
            data = (games / "Elite").read_bytes()
    """

    def __init__(
        self,
        unified_disc: UnifiedDisc,
        dir_format: ADFSDirectoryFormat,
        fsm: "OldFreeSpaceMap | None",
        geometry: ADFSGeometry,
        root_address: int = _OLD_MAP_ROOT_SECTOR,
        new_map: "NewMap | None" = None,
    ):
        # _closed must be set before any attribute that property-gates
        # would touch via _require_open.
        self._closed = False
        self._d = unified_disc
        self._dir_format = dir_format
        self._fsm_ = fsm
        self._geometry = geometry
        # For old-map discs ``root_address`` is a 256-byte sector number; for
        # New Map discs it is the root's three-byte indirect disc address,
        # resolved through ``self._map`` on every read/write.
        self._root_address = root_address
        self._map = new_map
        self._afs_partition_cache = None
        # D format is old-map with a New directory in 1024-byte sectors, so its
        # directories must align to 4 (256-byte) sectors. S/M/L (Old directory)
        # and New Map discs need no old-map alignment.
        is_d_format = new_map is None and isinstance(dir_format, NewDirectoryFormat)
        self._old_map_dir_alignment = _D_SECTOR_SIZE // _ADFS_BYTES_PER_SECTOR if is_d_format else 1
        # Big directories lift the ten-character name limit.
        self._name_grammar = (
            ADFS_BIG_NAME_GRAMMAR
            if isinstance(dir_format, BigDirectoryFormat)
            else ADFS_NAME_GRAMMAR
        )

    @property
    def is_new_map(self) -> bool:
        """Whether this disc uses the New Map (FileCore zoned allocation)."""
        return self._map is not None

    @property
    def uses_typed_metadata(self) -> bool:
        """Whether load/exec default to a RISC OS filetype and datestamp.

        Follows the *directory* format, not the map: the Arthur/RISC OS
        shapes (New and Big directories — including D format, which pairs
        a New directory with the Old map) fold a filetype and datestamp
        into load/exec, whereas the 8-bit S/M/L shapes (Old directories)
        keep genuine load and execution addresses there. Presentation
        layers use this to decide which reading to show by default.
        """
        return not isinstance(self._dir_format, OldDirectoryFormat)

    @property
    def access_convention(self) -> ADFSAccessConvention:
        """The access convention for this disc's directory format.

        Old directories (S, M and L formats) store owner execute and the
        private bit; New and Big directories (D, E, F, E+ and F+) do not.
        """
        if isinstance(self._dir_format, OldDirectoryFormat):
            return ADFS_ACCESS
        return ADFS_NEW_DIRECTORY_ACCESS

    @property
    def closed(self) -> bool:
        """Whether this handle has been closed.

        Once closed, any I/O operation raises
        :class:`oaknut.file.FilesystemClosedError`. Pure path
        manipulation on path objects bound to this handle continues
        to work.
        """
        return self._closed

    def close(self) -> None:
        """Close this handle and release the buffer it borrowed; idempotent.

        An AFS partition handle still open over this disc is discarded
        first — its uncommitted writes are dropped, as they would be had
        it been abandoned — since it shares the disc being released.
        Normally invoked automatically when the :meth:`from_file` /
        :meth:`create_file` ``with`` block exits, or when an ADFS made
        by :meth:`from_buffer` is used as a context manager.
        """
        if self._closed:
            return
        self._closed = True
        afs = self._afs_partition_cache
        self._afs_partition_cache = None
        try:
            if afs is not None and not afs.closed:
                afs.discard()
        finally:
            self._d.close()

    def __enter__(self) -> "ADFS":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _require_open(self) -> None:
        """Raise :class:`FilesystemClosedError` if this handle is closed."""
        if self._closed:
            from oaknut.file.exceptions import FilesystemClosedError

            raise FilesystemClosedError(
                "ADFS handle is closed; I/O outside the with block is not supported"
            )

    def _require_writable_map(self) -> None:
        """Guard operations that mutate a New Map disc.

        New Map writing — allocation (zone bitmap, FreeLink, zone checks) and
        even in-place directory rewrites, which must preserve the directory's
        Hugo/Nick signature and recompute the check byte — is not yet
        implemented, so New Map discs are read-only at this rung.
        """
        if self._map is not None:
            raise ADFSError("writing to New Map discs is not yet supported (read-only)")

    @property
    def _disc(self) -> UnifiedDisc:
        """The backing UnifiedDisc; raises if the handle is closed."""
        self._require_open()
        return self._d

    @property
    def _fsm(self) -> OldFreeSpaceMap:
        """The free space map; raises if the handle is closed."""
        self._require_open()
        return self._fsm_

    # --- Named constructors ---

    @staticmethod
    @contextmanager
    def from_file(filepath: Union[str, PathLike], *, read_only: bool = False) -> Iterator[ADFS]:
        """Open an ADFS disc image file as a context manager.

        For floppy images (``.adf``, ``.adl``), auto-detects the format
        from the image size.

        For hard disc images (``.dat``), requires a companion ``.dsc``
        sidecar file alongside it containing SCSI disc geometry.
        Either the ``.dat`` or ``.dsc`` file may be specified — the
        companion is located by swapping the extension.

        The image is opened writable when host filesystem permissions
        allow, read-only otherwise. Mutations attempted against a
        read-only-backed image raise from the mmap layer at the point
        of write. Pass ``read_only=True`` to force this even when the file
        is writable — a caller that only reads a shared or committed image
        uses it to guarantee the file cannot be modified.

        Args:
            filepath: Path to the disc image file.
            read_only: Force a read-only mapping (default opens writable
                when the host permits).

        Yields:
            ADFS instance backed by the file.

        Raises:
            FileNotFoundError: If the file or its companion does not exist.
            ADFSError: If the image is not a valid ADFS disc.
        """
        from oaknut.discimage.open_image import open_image_mmap

        p = Path(filepath)
        ext = p.suffix.lower()
        writable = not read_only

        if ext in (".dat", ".dsc"):
            dat_filepath = p.with_suffix(".dat")
            dsc_filepath = p.with_suffix(".dsc")

            if not dat_filepath.exists():
                raise FileNotFoundError(f"Hard disc data file not found: {dat_filepath}")

            if dsc_filepath.exists():
                # A .dsc sidecar carries the CHS geometry of an old-map hard disc.
                geometry = _parse_dsc(dsc_filepath)
                dat_size = dat_filepath.stat().st_size
                fmt = _hard_disc_format(geometry, dat_size)
                with (
                    open_image_mmap(dat_filepath, writable=writable) as (mm, _writable),
                    memoryview(mm) as buffer,
                    ADFS._from_buffer_with_format(buffer, fmt, geometry) as adfs,
                ):
                    yield adfs
            else:
                # New Map hard discs carry their geometry in the disc record, so
                # no sidecar is needed; content detection handles them.
                with (
                    open_image_mmap(dat_filepath, writable=writable) as (mm, _writable),
                    memoryview(mm) as buffer,
                    ADFS.from_buffer(buffer) as adfs,
                ):
                    yield adfs
        else:
            # The 640K layout is ambiguous; content decides, but where it
            # cannot, the extension breaks the tie — ``.adl`` is the
            # interleaved convention, so any other suffix leans linear.
            prefer_sequential = ext != ".adl"
            with (
                open_image_mmap(p, writable=writable) as (mm, _writable),
                memoryview(mm) as buffer,
                ADFS.from_buffer(buffer, prefer_sequential=prefer_sequential) as adfs,
            ):
                yield adfs

    @classmethod
    def from_buffer(cls, buffer: memoryview, *, prefer_sequential: bool = False) -> ADFS:
        """Create ADFS from a buffer, auto-detecting format.

        For known floppy sizes (160KB, 320KB, 640KB), uses the
        corresponding ADFS S/M/L format.  For other sizes, treats
        the buffer as a flat hard disc image (single surface).

        At 640K the layout is ambiguous — interleaved ``.adl`` images and
        linearly-imaged ones share the same size — so the directory tree
        is walked under both to pick the one that traverses. When content
        cannot decide, *prefer_sequential* (set by the caller from the
        image's extension) breaks the tie.

        Args:
            buffer: Disc image data.
            prefer_sequential: Tiebreak toward the linear 640K layout when
                content alone cannot distinguish it from interleaved.

        Returns:
            ADFS instance.

        Raises:
            ADFSError: If the image is not a valid ADFS disc.
        """
        buf_size = len(buffer)
        geom = _FLOPPY_GEOMETRY.get(buf_size)
        if buf_size == ADFS_L.total_bytes:
            fmt = _disambiguate_640k_layout(buffer, prefer_sequential=prefer_sequential)
            return cls._from_buffer_with_format(buffer, fmt, geom)
        fmt = _ADFS_FORMATS_BY_SIZE.get(buf_size)
        if fmt is None:
            # Not a known floppy size — treat as flat hard disc image
            if buf_size % _ADFS_BYTES_PER_SECTOR != 0:
                raise ADFSError(
                    f"Buffer size ({buf_size}) is not a multiple "
                    f"of the sector size ({_ADFS_BYTES_PER_SECTOR})"
                )
            total_sectors = buf_size // _ADFS_BYTES_PER_SECTOR
            if total_sectors < _OLD_FSM_SECTORS + _OLD_DIR_SECTORS:
                raise ADFSError(
                    f"Buffer too small ({total_sectors} sectors) for ADFS "
                    f"(minimum {_OLD_FSM_SECTORS + _OLD_DIR_SECTORS} sectors)"
                )
            fmt = ADFSFormat(
                surface_specs=[
                    SurfaceSpec(
                        num_tracks=1,
                        sectors_per_track=total_sectors,
                        bytes_per_sector=_ADFS_BYTES_PER_SECTOR,
                        track_zero_offset_bytes=0,
                        track_stride_bytes=buf_size,
                    )
                ],
                total_sectors=total_sectors,
                total_bytes=buf_size,
                label="HardDisc",
            )
            # Best effort for bare buffer with no .dsc — model as single
            # cylinder so callers see a valid geometry.
            geom = ADFSGeometry(cylinders=1, heads=1, sectors_per_track=total_sectors)
        return cls._from_buffer_with_format(buffer, fmt, geom)

    @classmethod
    def _from_buffer_with_format(
        cls,
        buffer: memoryview,
        fmt: ADFSFormat,
        geometry: ADFSGeometry,
    ) -> ADFS:
        """Create ADFS from a buffer with an explicit format and geometry."""
        disc_image = DiscImage(buffer, fmt.surface_specs)
        unified = UnifiedDisc(disc_image)

        # New Map discs carry a FileCore disc record at 0x04 of zone 0 and a
        # valid zone check; try that before falling back to the Old map.
        new_map = _try_new_map(unified)
        if new_map is not None:
            dir_format = (
                BigDirectoryFormat()
                if new_map.disc_record.uses_big_directories
                else NewDirectoryFormat()
            )
            # The disc record is the authority for a New-map disc's own
            # geometry; use it rather than the geometry synthesised from the
            # raw image size (which is a degenerate 1 × 1 × N for the F/G
            # floppies that are not in the fixed-size floppy table).
            return cls(
                unified,
                dir_format,
                None,
                _new_map_geometry(new_map.disc_record),
                new_map.disc_record.root,
                new_map=new_map,
            )

        # Old map: free-space map in sectors 0-1, root located by structure.
        map_data = unified.sector_range(0, 2)
        fsm = OldFreeSpaceMap(map_data)
        dir_format, root_address = _detect_directory_layout(unified)

        return cls(unified, dir_format, fsm, geometry, root_address)

    @classmethod
    def create(
        cls,
        adfs_format: ADFSFormat,
        *,
        title: str = "",
        boot_option: int = 0,
    ) -> ADFS:
        """Create a new in-memory ADFS disc image with an empty root directory.

        Args:
            adfs_format: ADFS format (ADFS_S, ADFS_M, or ADFS_L).
            title: Disc title (default empty).
            boot_option: Boot option 0–3 (default 0).

        Returns:
            ADFS instance backed by an in-memory buffer.
        """
        adfs_format.validate_title(title)
        buffer = memoryview(bytearray(adfs_format.total_bytes))
        disc_image = DiscImage(buffer, adfs_format.surface_specs)
        unified = UnifiedDisc(disc_image)

        if adfs_format.new_map:
            disc_record = _initialise_new_map_blank(
                unified,
                adfs_format.total_sectors,
                title,
                boot_option,
                big_directories=adfs_format.big_directories,
            )
            new_map = _new_map_over(unified, disc_record)
            dir_format = (
                BigDirectoryFormat() if adfs_format.big_directories else NewDirectoryFormat()
            )
            geom = _new_map_geometry(disc_record)
            return cls(unified, dir_format, None, geom, disc_record.root, new_map=new_map)

        if adfs_format.new_directory:
            _initialise_d_blank(unified, adfs_format.total_sectors, title, boot_option)
            fsm = OldFreeSpaceMap(unified.sector_range(0, 2))
            geom = _FLOPPY_GEOMETRY.get(adfs_format.total_bytes)
            return cls(unified, NewDirectoryFormat(), fsm, geom, _D_MAP_ROOT_SECTOR)

        _initialise_old_free_space_map(unified, adfs_format.total_sectors, boot_option)
        _initialise_old_root_directory(unified, title)

        map_data = unified.sector_range(0, 2)
        fsm = OldFreeSpaceMap(map_data)
        dir_format = OldDirectoryFormat()

        geom = _FLOPPY_GEOMETRY.get(adfs_format.total_bytes)
        if geom is None:
            # Non-standard format — derive from surface specs.
            spec = adfs_format.surface_specs[0]
            geom = ADFSGeometry(
                cylinders=spec.num_tracks,
                heads=len(adfs_format.surface_specs),
                sectors_per_track=spec.sectors_per_track,
            )

        return cls(unified, dir_format, fsm, geom)

    @classmethod
    def create_new_map_hard_disc(
        cls,
        capacity: "int | str",
        *,
        title: str = "",
        big_directories: bool = False,
        boot_option: int = 0,
    ) -> ADFS:
        """Create a new-map hard disc image in memory, sized to *capacity*.

        FileCore parameters (zones, idlen, bytes-per-map-bit) are computed for
        the size. Pass ``big_directories=True`` for the E+/F+-style Big directory
        format. ``capacity`` may be an ``int`` (bytes) or a string like
        ``"20MB"``.

        Raises:
            ADFSError: If the size cannot be represented as a New Map disc.
        """
        from oaknut.file.capacity import parse_capacity

        if big_directories:
            _check_disc_name(title)
        else:
            check_title(title, max_length=DIRECTORY_TITLE_LENGTH, codec="latin-1")
        size = parse_capacity(capacity) if isinstance(capacity, str) else capacity
        size = (size // _ADFS_BYTES_PER_SECTOR) * _ADFS_BYTES_PER_SECTOR  # sector-align
        disc_record = hdd_disc_record(
            size, title, big_directories=big_directories, boot_option=boot_option
        )

        spec = _flat_spec(size // _ADFS_BYTES_PER_SECTOR)

        # FileCore numbers sectors from ``low_sector``, so disc address 0 sits
        # ``low_sector`` sectors into the image (0x200 for the IDE default). Build
        # the disc at offset 0, then rotate it into that layout so the on-disc
        # structures land where RISC OS and emulators look for them.
        build = bytearray(size)
        _lay_down_new_map(UnifiedDisc(DiscImage(memoryview(build), [spec])), disc_record, title)

        base_offset = disc_record.low_sector * disc_record.sector_size
        if base_offset:
            build = build[size - base_offset :] + build[: size - base_offset]

        unified = UnifiedDisc(DiscImage(memoryview(build), [spec]))
        new_map = _new_map_over(unified, disc_record, base_offset)
        dir_format = BigDirectoryFormat() if big_directories else NewDirectoryFormat()
        geom = _new_map_geometry(disc_record)
        return cls(unified, dir_format, None, geom, disc_record.root, new_map=new_map)

    @staticmethod
    @contextmanager
    def create_file(
        filepath: Union[str, PathLike],
        adfs_format: ADFSFormat = None,
        *,
        capacity: "int | str | None" = None,
        cylinders: int = None,
        heads: int = 4,
        sectors_per_track: int = _SCSI_SECTORS_PER_TRACK,
        title: str = "",
        boot_option: int = 0,
        sidecars: tuple[str, ...] = _DEFAULT_SIDECARS,
    ) -> Iterator[ADFS]:
        """Create a new ADFS disc image file with an empty root directory.

        For floppy images, pass an ``ADFSFormat``::

            with ADFS.create_file("disc.adl", ADFS_L, title="MyDisc") as adfs:
                ...

        For hard disc images (``.dat``), specify either a capacity or
        explicit geometry.  A companion ``.dsc`` sidecar file is written
        automatically::

            # By capacity (str or int bytes). Geometry chosen automatically.
            with ADFS.create_file("scsi0.dat", capacity="10MB") as adfs:
                ...
            with ADFS.create_file("scsi0.dat", capacity=10 * 1024 * 1024) as adfs:
                ...

            # By explicit geometry
            with ADFS.create_file("scsi0.dat", cylinders=306, heads=4) as adfs:
                ...

        Args:
            filepath: Path for the new disc image file.
            adfs_format: Floppy format (ADFS_S, ADFS_M, or ADFS_L).
            capacity: Minimum hard disc capacity. ``int`` is bytes;
                ``str`` accepts ``"10MB"``, ``"40MiB"``, ``"1024kB"``
                etc. — see :func:`oaknut.file.capacity.parse_capacity`
                for the full suffix table.
            cylinders: Number of cylinders (hard disc).
            heads: Number of heads (default 4, hard disc only).
            sectors_per_track: Sectors per track (default 33, hard disc only).
            title: Disc title (default empty).
            boot_option: Boot option 0–3 (default 0).
            sidecars: Geometry sidecars to write beside a hard-disc ``.dat``
                (``"dsc"`` and/or ``"cfg"``; default ``("dsc",)``).

        Yields:
            ADFS instance backed by the file.
        """
        from oaknut.file.capacity import parse_capacity

        if isinstance(capacity, str):
            capacity_bytes = parse_capacity(capacity)
        else:
            capacity_bytes = capacity

        p = Path(filepath)
        ext = p.suffix.lower()

        if ext in (".dat", ".dsc"):
            ctx = _create_hard_disc_file(
                p,
                adfs_format=adfs_format,
                capacity_bytes=capacity_bytes,
                cylinders=cylinders,
                heads=heads,
                sectors_per_track=sectors_per_track,
                title=title,
                boot_option=boot_option,
                sidecars=sidecars,
            )
        else:
            if adfs_format is None:
                adfs_format = _floppy_format_from_extension(ext)
            ctx = _create_floppy_file(
                p,
                adfs_format=adfs_format,
                title=title,
                boot_option=boot_option,
            )
        with ctx as adfs:
            yield adfs

    # --- Path factory ---

    @property
    def root(self) -> ADFSPath:
        """The root directory (``$``)."""
        return ADFSPath(self, "$")

    def path(self, path: str) -> ADFSPath:
        """Create an ADFSPath from a path string.

        Routes through :meth:`ADFSPath.__truediv__` so the
        Acorn-shell ``^`` parent token (and consecutive ``^^``)
        are interpreted the same way as in a slash-joined chain.

        Args:
            path: ADFS path string, e.g. ``"$.Games.Elite"``,
                ``"$"``, or ``"$.Games.^.Docs.ReadMe"``.
        """
        return self.root / path

    # --- Disc-level metadata ---

    @property
    def geometry(self) -> ADFSGeometry:
        """Authoritative disc geometry (cylinders, heads, sectors per track)."""
        return self._geometry

    @property
    def title(self) -> str:
        """Disc title.

        For old-map and New-directory discs this is the 19-character title
        stored in the root directory. Big-directory discs (E+/F+/G+) have no
        directory title field, so their label is the disc record's disc name
        (up to 10 characters) instead.
        """
        if self._big_directory_disc:
            return self.disc_name
        return self.root.title

    @title.setter
    def title(self, value: str) -> None:
        """Set the disc title (see :attr:`title` for where it is stored).

        Raises:
            InvalidTitleError: If the disc cannot store *value*.
        """
        if self._big_directory_disc:
            _check_disc_name(value)
            self._map.set_disc_name(value)
        else:
            self.root.title = value

    @property
    def _big_directory_disc(self) -> bool:
        """True for New-map discs whose directories are the Big format."""
        return self._map is not None and self._map.disc_record.uses_big_directories

    @property
    def boot_option(self) -> "BootOption":
        """Boot option as a :class:`oaknut.file.BootOption` enum."""
        from oaknut.file import BootOption

        source = self._map if self._map is not None else self._fsm
        return BootOption(source.boot_option)

    @boot_option.setter
    def boot_option(self, value: "BootOption | int") -> None:
        """Set boot option.

        Accepts either a :class:`oaknut.file.BootOption` or a plain
        ``int`` in the range 0–3. Invalid values raise from the
        :class:`BootOption` constructor itself.
        """
        from oaknut.file import BootOption

        option = int(BootOption(value))
        if self._map is not None:
            self._map.set_boot_option(option)
        else:
            self._fsm.set_boot_option(option)

    @property
    def free_space(self) -> int:
        """Free space in bytes."""
        source = self._map if self._map is not None else self._fsm
        return source.free_space

    @property
    def total_size(self) -> int:
        """Total disc size in bytes."""
        source = self._map if self._map is not None else self._fsm
        return source.total_size

    @property
    def disc_name(self) -> str:
        """Disc name (from the disc record on New Map, else the free space map)."""
        source = self._map if self._map is not None else self._fsm
        return source.disc_name

    @property
    def has_afs_partition(self) -> bool:
        """Whether this disc carries Level 3 File Server pointers.

        ``True`` when an AFS partition is installed in the tail of
        this old-map ADFS disc (info-sector pointers at ``&F6`` /
        ``&1F6`` of the old map are non-zero and parse cleanly).
        Cheap to call — does not construct an AFS handle.
        """
        from oaknut.afs.afs import AFS, AFSNotPresentError

        if self._map is not None:
            # AFS partitions are installed only on old-map BBC/Master discs.
            return False
        sec1, sec2 = self._fsm.afs_info_pointers
        if sec1 == 0 and sec2 == 0:
            return False
        try:
            AFS(self._disc, sec1, sec2)
        except AFSNotPresentError:
            return False
        return True

    @property
    def afs_partition(self):  # type: ignore[override]
        """Return the AFS partition handle for this disc.

        Returns an :class:`oaknut.afs.AFS` handle sharing this disc's
        :class:`~oaknut.discimage.UnifiedDisc`. Cached on first access
        so repeated reads return the same instance until that
        instance is closed.

        The returned handle does not own the underlying file — keep
        this ADFS context manager alive for as long as the AFS handle
        is in use. The caller is responsible for the AFS handle's
        lifecycle: either call :meth:`AFS.close` explicitly or use
        :meth:`open_afs_partition` which yields the same handle as a
        context manager.

        Raises:
            AFSNotPresentError: If the disc has no AFS pointers.
                Use :attr:`has_afs_partition` to test for presence
                without provoking the exception.
        """
        # Deferred import — oaknut-afs depends on oaknut-adfs, so we
        # cannot import it at module load without a cycle.
        from oaknut.afs.afs import AFS, AFSNotPresentError

        # Invalidate the cache if the previously-returned AFS handle
        # has been closed. The next caller wants a fresh handle.
        if self._afs_partition_cache is not None and self._afs_partition_cache.closed:
            self._afs_partition_cache = None
        if self._map is not None:
            raise AFSNotPresentError("New Map discs do not carry an AFS partition")
        if self._afs_partition_cache is None:
            sec1, sec2 = self._fsm.afs_info_pointers
            if sec1 == 0 and sec2 == 0:
                raise AFSNotPresentError("disc has no AFS partition (no info-sector pointers)")
            self._afs_partition_cache = AFS(self._disc, sec1, sec2)
        return self._afs_partition_cache

    @contextmanager
    def open_afs_partition(self):
        """Open the AFS partition as a context manager.

        Yields the :attr:`afs_partition` handle and calls
        :meth:`AFS.close` on clean exit or :meth:`AFS.discard` if the
        body raises — so the in-flight writes survive only when the
        ``with`` block completes successfully. This is the preferred
        idiom for AFS operations that need a lifecycle bound to a
        scope.

        Raises:
            AFSNotPresentError: If the disc has no AFS partition.
        """
        afs = self.afs_partition
        try:
            yield afs
        except BaseException:
            afs.discard()
            raise
        else:
            afs.close()

    def validate(self) -> list["ADFSValidationError"]:
        """Validate filesystem integrity.

        Returns a list of :class:`oaknut.adfs.exceptions.ADFSValidationError`
        instances — empty when the image is clean. Callers iterate the
        list to present every defect rather than aborting on the first.
        """
        errors: list[ADFSValidationError] = []
        errors.extend((self._map if self._map is not None else self._fsm).validate())
        directories, tree_errors = self._walk_directory_tree()
        errors.extend(tree_errors)
        for path, disc_address in directories:
            finding = self._stale_check_byte_finding(path, disc_address)
            if finding is not None:
                errors.append(finding)
            errors.extend(self._path_token_findings(path, disc_address))
        if self._map is None:
            errors.extend(self._truncation_findings(directories))
        return errors

    def _truncation_findings(self, directories: list[tuple[str, int]]) -> list[ADFSValidationError]:
        """Findings, with fixes, for an old-map image truncated short of its disc.

        An image is *truncated* when a directory or file lies wholly or
        partly past its end. Each file whose data lies wholly past the end
        is removed from its directory; one that runs past the end is
        truncated to the part the image holds. The disc size is then set to
        the image's, dropping free space past its end, so the map, the
        directories and the image agree. (Directories past the end are
        found, and fixed, by the tree walk.)

        An image that merely stops short of its disc, holding every object
        on it, is *trimmed*: the usual way hard-disc and many floppy images
        are stored, with the rest of the disc unwritten. That is no defect,
        so its disc size is left alone.
        """
        image_sectors = self._disc.num_sectors
        findings: list[ADFSValidationError] = []
        truncated = False
        for path, disc_address in directories:
            for entry in self._read_directory_at(disc_address).entries:
                if entry.is_directory:
                    num_sectors = self._dir_format.size_in_sectors
                else:
                    num_sectors = (
                        entry.length + _ADFS_BYTES_PER_SECTOR - 1
                    ) // _ADFS_BYTES_PER_SECTOR
                if num_sectors == 0 or entry.start_sector + num_sectors <= image_sectors:
                    continue
                truncated = True
                if entry.is_directory:
                    continue  # reported, with its fix, by the tree walk
                child_path = f"{path}.{entry.name}"
                defect = ADFSBeyondImageError(
                    "file data", entry.start_sector, num_sectors, image_sectors
                )
                finding = ADFSValidationError(f"{child_path}: {defect}")
                if entry.start_sector >= image_sectors:
                    finding.fix = self._removal_fix(child_path, disc_address, entry.name)
                else:
                    held = (image_sectors - entry.start_sector) * _ADFS_BYTES_PER_SECTOR
                    finding.fix = Fix(
                        f"truncate {child_path} from {entry.length} to {held} bytes, "
                        f"the part the image holds",
                        lambda address=disc_address, name=entry.name, held=held: (
                            self._rewrite_entry(address, name, lambda e: replace(e, length=held))
                        ),
                    )
                findings.append(finding)

        disc_sectors = self._fsm.total_sectors
        if truncated and disc_sectors > image_sectors:
            finding = ADFSValidationError(
                f"Disc size: the free-space map gives {disc_sectors} sectors, "
                f"but the image holds {image_sectors}"
            )
            finding.fix = Fix(
                f"set the disc size from {disc_sectors} to {image_sectors} sectors, "
                f"the size of the image",
                lambda: self._fsm.shrink_to(image_sectors),
            )
            findings.append(finding)
        return findings

    def _removal_fix(self, path: str, parent_address: int, name: str) -> Fix:
        """A fix removing the entry *name*, which the image cannot hold, from its directory.

        Its sectors are not freed: they lie past the end of the image, and
        setting the disc size to the image's drops them from the map.
        """
        return Fix(
            f"remove {path}, which lies past the end of the image",
            lambda: self._rewrite_entry(parent_address, name, lambda entry: None),
        )

    def _rewrite_entry(self, parent_address: int, name: str, transform) -> None:
        """Rewrite the entry *name* in the directory at *parent_address*.

        *transform* maps the entry to its replacement, or to ``None`` to
        remove it. The directory is read afresh, so fixes applied one after
        another each see the others' changes.
        """
        parent = self._read_directory_at(parent_address)
        new_entries = []
        for entry in parent.entries:
            if _name_key(entry.name) == _name_key(name):
                entry = transform(entry)
                if entry is None:
                    continue
            new_entries.append(entry)
        new_sequence = (parent.sequence_number + 1) & 0xFF
        self._write_directory_at(
            self._with_entries(parent, tuple(new_entries), new_sequence), parent_address
        )

    def _stale_check_byte_finding(self, path: str, disc_address: int) -> ADFSValidationError | None:
        """A finding, carrying its fix, for a directory whose check byte is stale."""
        data = self._directory_sectors(disc_address)
        stale = self._dir_format.stale_check_byte(data)
        if stale is None:
            return None
        stored, calculated = stale
        finding = ADFSValidationError(
            f"{path}: directory check byte is &{stored:02X}, neither zero nor "
            f"its checksum &{calculated:02X}"
        )
        finding.fix = Fix(
            f"set {path}'s directory check byte from &{stored:02X} to &{calculated:02X}",
            lambda: self._dir_format.restore_check_byte(self._directory_sectors(disc_address)),
        )
        return finding

    def _path_token_findings(self, path: str, disc_address: int) -> list[ADFSValidationError]:
        """A finding for each object ADFS cannot reach for being named ``$`` or ``^``."""
        return [
            ADFSValidationError(
                f"{path}.{entry.name}: ADFS cannot reach an object named "
                f"'{entry.name}', which means the "
                f"{'root' if entry.name == '$' else 'parent'} directory; rename it"
            )
            for entry in self._read_directory_at(disc_address).entries
            if _is_path_token(entry.name)
        ]

    def _directory_tree_errors(self) -> list["ADFSValidationError"]:
        """The defects that stop the directory tree being walked."""
        return self._walk_directory_tree()[1]

    def _walk_directory_tree(
        self,
    ) -> tuple[list[tuple[str, int]], list["ADFSValidationError"]]:
        """Walk the whole directory tree, collecting one error per defect.

        A disc with a valid root and free-space map can still be
        untraversable if a *subdirectory* is corrupt, so the tree is
        descended in full rather than stopping at the root. Each
        unreadable directory yields an error and is not recursed into;
        a repeated disc address is reported as a cycle.

        Returns the ``(path, disc address)`` of every directory read, and
        the errors.
        """
        directories: list[tuple[str, int]] = []
        errors: list[ADFSValidationError] = []
        try:
            root = self._read_root_directory()
        except ADFSError as exc:
            errors.append(ADFSValidationError(f"Root directory: {exc}"))
            return directories, errors

        directories.append(("$", self._root_address))
        seen: set[int] = {self._root_address}

        def walk(directory: _ADFSDirectory, path: str) -> None:
            for entry in directory.entries:
                if not entry.is_directory:
                    continue
                child_path = f"{path}.{entry.name}"
                address = entry.indirect_disc_address
                if address in seen:
                    errors.append(
                        ADFSValidationError(f"{child_path}: directory cycle to sector {address}")
                    )
                    continue
                seen.add(address)
                try:
                    subdir = self._read_directory_at(address)
                except ADFSError as exc:
                    finding = ADFSValidationError(f"{child_path}: {exc}")
                    if isinstance(exc, ADFSBeyondImageError) and self._map is None:
                        finding.fix = self._removal_fix(
                            child_path, directory.disc_address, entry.name
                        )
                    errors.append(finding)
                    continue
                directories.append((child_path, address))
                walk(subdir, child_path)

        walk(root, "$")
        return directories, errors

    def compact(self) -> int:
        """Defragment the disc by rebuilding with sequential sector allocation.

        Reads all files and directories into memory, reinitialises the
        disc structures, and writes everything back with contiguous
        sector allocation.  The result is a single free space region
        at the end of the disc.

        Returns:
            Number of objects (files and directories, excluding root) written.
        """
        self._require_writable_map()
        # 1. Snapshot the current state
        title = self.title
        boot_option = self.boot_option
        total_sectors = self._fsm.total_sectors

        tree = self._snapshot_directory(self._read_root_directory())

        # 2. Reinitialise disc structures
        _initialise_old_free_space_map(self._disc, total_sectors, boot_option)
        _initialise_old_root_directory(self._disc, title)

        # Re-read the FSM so it reflects the fresh state
        map_data = self._disc.sector_range(0, 2)
        self._fsm_ = OldFreeSpaceMap(map_data)

        # 3. Rewrite all objects
        count = self._restore_directory(
            tree,
            _OLD_MAP_ROOT_SECTOR,
            title,
        )
        return count

    def _snapshot_directory(self, directory: _ADFSDirectory) -> list:
        """Recursively snapshot a directory tree into memory.

        Returns a list of dicts, each representing a file or subdirectory.
        Subdirectories include a recursive 'children' key.
        """
        items = []
        for entry in directory.entries:
            item = {
                "name": entry.name,
                "load_address": entry.load_address,
                "exec_address": entry.exec_address,
                "attributes": entry.attributes,
                "sequence_number": entry.sequence_number,
            }
            if entry.is_directory:
                subdir = self._read_directory_at(entry.indirect_disc_address)
                item["is_directory"] = True
                item["title"] = subdir.title
                item["children"] = self._snapshot_directory(subdir)
            else:
                item["is_directory"] = False
                item["data"] = self._read_file_data(entry)
            items.append(item)
        return items

    def _restore_directory(
        self,
        items: list,
        parent_disc_address: int,
        parent_title: str,
    ) -> int:
        """Recursively restore a directory tree to the disc.

        Returns the number of objects written (files + directories).
        """
        count = 0

        for item in items:
            if item["is_directory"]:
                # Allocate sectors for the subdirectory, aligned for D format.
                dir_sectors = self._dir_format.size_in_sectors
                start_sector = self._fsm.allocate(
                    dir_sectors, alignment=self._old_map_dir_alignment
                )

                # Initialise the subdirectory block
                subdir = _ADFSDirectory(
                    name=item["name"],
                    title=item["title"],
                    parent_address=parent_disc_address,
                    disc_address=start_sector,
                    entries=(),
                    sequence_number=0,
                )
                self._serialize_into(subdir, self._disc.sector_range(start_sector, dir_sectors))

                # Add entry to parent
                entry = _ADFSDirectoryEntry(
                    name=item["name"],
                    load_address=item["load_address"],
                    exec_address=item["exec_address"],
                    length=self._dir_format.size_in_bytes,
                    indirect_disc_address=start_sector,
                    sequence_number=item["sequence_number"],
                    attributes=item["attributes"],
                )
                self._add_entry_to_directory(parent_disc_address, entry)

                # Recurse into children
                count += 1
                count += self._restore_directory(
                    item["children"],
                    start_sector,
                    item["title"],
                )
            else:
                # Allocate sectors for file data
                data = item["data"]
                num_sectors = (len(data) + _ADFS_BYTES_PER_SECTOR - 1) // _ADFS_BYTES_PER_SECTOR
                if num_sectors > 0:
                    start_sector = self._fsm.allocate(num_sectors)
                    sector_data = self._disc.sector_range(start_sector, num_sectors)
                    padded = data + b"\x00" * (num_sectors * _ADFS_BYTES_PER_SECTOR - len(data))
                    sector_data[:] = padded
                else:
                    start_sector = 0

                entry = _ADFSDirectoryEntry(
                    name=item["name"],
                    load_address=item["load_address"],
                    exec_address=item["exec_address"],
                    length=len(data),
                    indirect_disc_address=start_sector,
                    sequence_number=item["sequence_number"],
                    attributes=item["attributes"],
                )
                self._add_entry_to_directory(parent_disc_address, entry)
                count += 1

        return count

    def _add_entry_to_directory(
        self,
        disc_address: int,
        entry: _ADFSDirectoryEntry,
    ) -> None:
        """Add an entry to a directory in sorted order and write it back.

        ADFS directories must be sorted in ascending ASCII order
        (case-insensitive) because the ROM uses a linear scan with
        early termination for file lookup. Out-of-order entries are
        silently unreachable.
        """
        directory = self._read_directory_at(disc_address)
        entries = list(directory.entries)
        insert_key = _name_key(entry.name)
        insert_pos = len(entries)
        for i, existing in enumerate(entries):
            if _name_key(existing.name) > insert_key:
                insert_pos = i
                break
        entries.insert(insert_pos, entry)
        updated = _ADFSDirectory(
            name=directory.name,
            title=directory.title,
            parent_address=directory.parent_address,
            disc_address=directory.disc_address,
            entries=tuple(entries),
            sequence_number=directory.sequence_number,
        )
        self._write_directory_at(updated, disc_address)

    # --- Bulk operations ---

    def export_all(
        self,
        target_dirpath: Union[str, PathLike],
        *,
        meta_format: MetaFormat | None = DEFAULT_EXPORT_META_FORMAT,
        owner: int = 0,
        typed_metadata: bool | None = None,
    ) -> None:
        """Export entire filesystem preserving directory structure.

        Args:
            target_dirpath: Host directory to export into. Created if missing.
            meta_format: Metadata encoding, as for :meth:`ADFSPath.export_file`.
                Defaults to traditional INF sidecars; ``None`` writes data
                files only.
            owner: Econet owner ID, used only by PiEconetBridge formats.
            typed_metadata: As for :meth:`ADFSPath.export_file`.
        """
        target = Path(target_dirpath)
        target.mkdir(parents=True, exist_ok=True)

        for dirpath, dirnames, filenames in self.root.walk():
            # Create subdirectories on host
            relative = dirpath.path.replace("$", "").lstrip(".")
            if relative:
                host_dir = target / relative.replace(".", "/")
            else:
                host_dir = target
            host_dir.mkdir(parents=True, exist_ok=True)

            for filename in filenames:
                adfs_path = dirpath / filename
                host_filepath = host_dir / filename
                adfs_path.export_file(
                    host_filepath,
                    meta_format=meta_format,
                    owner=owner,
                    typed_metadata=typed_metadata,
                )

    # --- Pythonic protocols ---

    def __repr__(self) -> str:
        return (
            f"ADFS(disc_name={self.disc_name!r}, "
            f"total_size={self.total_size}, "
            f"free_space={self.free_space})"
        )

    # --- Internal helpers ---

    def _read_root_directory(self) -> _ADFSDirectory:
        """Read and parse the root directory."""
        return self._read_directory_at(self._root_address)

    def _object_disc_sector(self, indirect: int) -> int:
        """Resolve an object's disc address to a 256-byte sector number.

        On old-map discs the directory entry's ``indirect_disc_address`` *is*
        the start sector. On New Map discs it is a fragment reference that the
        map resolves to a linear byte address; directories always sit on a
        sector boundary, so dividing by 256 is exact.
        """
        if self._map is None:
            return indirect
        physical = self._map.physical_offset(self._map.object_start(indirect))
        return physical // _ADFS_BYTES_PER_SECTOR

    def _read_disc_bytes(self, byte_address: int, length: int) -> bytes:
        """Read *length* bytes from a linear disc byte address.

        Handles addresses that are not sector-aligned (New Map fragments are
        granular to ``bytes_per_map_bit``) by reading the covering sectors and
        slicing. Assumes a linear surface, as used by the floppy shapes.
        """
        if length == 0:
            return b""
        first_sector = byte_address // _ADFS_BYTES_PER_SECTOR
        end_sector = (byte_address + length + _ADFS_BYTES_PER_SECTOR - 1) // _ADFS_BYTES_PER_SECTOR
        data = self._sectors_within_image("data", first_sector, end_sector - first_sector)
        start = byte_address - first_sector * _ADFS_BYTES_PER_SECTOR
        return bytes(data[start : start + length])

    def _read_directory_at(self, disc_address: int) -> _ADFSDirectory:
        """Read and parse a directory at the given disc address.

        *disc_address* is an old-map sector number or a New Map indirect
        address; :meth:`_object_disc_sector` resolves both to a sector.
        """
        data = self._directory_sectors(disc_address)
        directory = self._dir_format.parse(data, disc_address)
        _assert_entries_sorted(directory.entries)
        return directory

    def _directory_sectors(self, disc_address: int):
        """The live sectors of the directory at *disc_address*."""
        sector = self._object_disc_sector(disc_address)
        # Peek the header to learn the size — Big directories vary; fixed
        # directories ignore the peek and return their constant size.
        header = self._sectors_within_image("directory", sector, 1)
        num_sectors = (
            self._dir_format.directory_size(header) + _ADFS_BYTES_PER_SECTOR - 1
        ) // _ADFS_BYTES_PER_SECTOR
        return self._sectors_within_image("directory", sector, num_sectors)

    def _sectors_within_image(self, what: str, start_sector: int, num_sectors: int):
        """The live sectors of an object, which must lie within the image.

        Raises:
            ADFSBeyondImageError: If any of them lie past the image's end.
        """
        image_sectors = self._disc.num_sectors
        if start_sector + num_sectors > image_sectors:
            raise ADFSBeyondImageError(what, start_sector, num_sectors, image_sectors)
        return self._disc.sector_range(start_sector, num_sectors)

    def _read_file_data(self, entry: _ADFSDirectoryEntry) -> bytes:
        """Read file data for a directory entry."""
        if entry.length == 0:
            return b""
        if self._map is not None:
            # New Map: gather the object's fragments via the allocation map.
            return self._map.read_object(entry.indirect_disc_address, entry.length)
        start_sector = entry.start_sector
        num_sectors = (entry.length + _ADFS_BYTES_PER_SECTOR - 1) // _ADFS_BYTES_PER_SECTOR
        data = self._sectors_within_image("file data", start_sector, num_sectors)
        return data[: entry.length]

    def _write_directory_at(self, directory: _ADFSDirectory, disc_address: int) -> None:
        """Serialize a directory back to its sectors on disc at its current size.

        Callers that may change a Big directory's size go through
        :meth:`_persist_directory`, which handles growth and moves first.
        """
        _assert_entries_sorted(directory.entries)
        sector = self._object_disc_sector(disc_address)
        num_sectors = (
            self._dir_format.serialized_size(directory) + _ADFS_BYTES_PER_SECTOR - 1
        ) // _ADFS_BYTES_PER_SECTOR
        self._serialize_into(directory, self._disc.sector_range(sector, num_sectors))

    def _serialize_into(self, directory: _ADFSDirectory, data) -> None:
        """Serialise *directory* into the sectors *data*, all or nothing.

        The serialisers write field by field, so one failing part-way (a
        title the format cannot encode) must not leave a half-written
        directory on disc: serialise into a scratch copy and write it back
        only once complete.
        """
        scratch = bytearray(data)
        self._dir_format.serialize(directory, scratch)
        data[:] = scratch

    def _persist_directory(
        self, directory: _ADFSDirectory, disc_address: int, dir_path_parts: list[str]
    ) -> int:
        """Write *directory*, growing or moving it first if it has outgrown its block.

        Returns the directory's (possibly new) disc address. Fixed-size formats
        write in place. Big directories that overflow their current block grow:
        the root grows in place (its location is fixed); a non-root directory is
        reallocated elsewhere, its old block freed and the parent entry that
        points to it updated (which may cascade if the parent then grows too).
        """
        if not isinstance(self._dir_format, BigDirectoryFormat):
            self._write_directory_at(directory, disc_address)
            return disc_address

        secsize = self._map.disc_record.sector_size
        required = self._dir_format.required_size(directory, secsize)
        current = directory.big_dir_size or self._dir_format.size_in_bytes

        if required <= current:
            self._write_directory_at(replace(directory, big_dir_size=current), disc_address)
            return disc_address

        is_root = disc_address == self._root_address

        # Try to grow in place — the cheapest option when the space after the
        # directory happens to be free (typical for a root on a fresh disc).
        try:
            self._map.grow_fragment(disc_address, required)
        except ADFSDiscFullError:
            pass
        else:
            self._write_directory_at(replace(directory, big_dir_size=required), disc_address)
            return disc_address

        # Otherwise move the directory to a larger fragment and free the old one.
        new_address = self._map.allocate_object(required)
        parent_address = new_address if is_root else directory.parent_address
        self._write_directory_at(
            replace(directory, big_dir_size=required, parent_address=parent_address), new_address
        )
        self._map.free_object(disc_address)
        if is_root:
            self._map.set_root_indirect(new_address)
            self._root_address = new_address
        else:
            self._repoint_child(dir_path_parts, new_address)
        return new_address

    def _repoint_child(self, dir_path_parts: list[str], new_address: int) -> None:
        """Update the parent entry for *dir_path_parts* to *new_address* (cascading)."""
        child_name = dir_path_parts[-1]
        grandparent, gp_address = self._resolve_parent(dir_path_parts)
        new_entries = tuple(
            replace(entry, indirect_disc_address=new_address)
            if _name_key(entry.name) == _name_key(child_name)
            else entry
            for entry in grandparent.entries
        )
        new_seq = (grandparent.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(grandparent, new_entries, new_seq),
            gp_address,
            dir_path_parts[:-1],
        )

    # --- Map-agnostic allocation ---
    #
    # An object's "address" is a start sector on old-map discs and a fragment
    # indirect address on New Map discs. These helpers hide that difference so
    # the file/directory write paths are shared. The value stored in a
    # directory entry's ``indirect_disc_address`` is whatever ``_allocate_object``
    # returns, and ``_free_object`` / ``_write_object_data`` take the same value.

    def _allocate_object(self, length_bytes: int, *, sector_aligned: bool = False) -> int:
        """Allocate space for *length_bytes*; return its entry address.

        *sector_aligned* requests a directory-aligned start on old-map discs (a
        no-op on New Map discs, whose allocator already aligns directories, and
        on S/M/L, whose alignment is 1).
        """
        if self._map is not None:
            return self._map.allocate_object(length_bytes)
        if length_bytes == 0:
            return 0
        num_sectors = (length_bytes + _ADFS_BYTES_PER_SECTOR - 1) // _ADFS_BYTES_PER_SECTOR
        alignment = self._old_map_dir_alignment if sector_aligned else 1
        # Only the sectors the image holds can be written; an image shorter
        # than its disc has map free space past its end that cannot be used.
        image_sectors = self._disc.num_sectors
        try:
            return self._fsm.allocate(num_sectors, alignment=alignment, limit=image_sectors)
        except ADFSDiscFullError as exc:
            if self._fsm.total_sectors <= image_sectors:
                raise
            raise ADFSDiscFullError(
                f"{exc}; free space past the end of the image ({image_sectors} of "
                f"{self._fsm.total_sectors} sectors) cannot be used"
            ) from None

    def _free_object(self, address: int, length_bytes: int) -> None:
        """Release the space previously allocated for an object."""
        if self._map is not None:
            self._map.free_object(address)
            return
        num_sectors = (length_bytes + _ADFS_BYTES_PER_SECTOR - 1) // _ADFS_BYTES_PER_SECTOR
        if num_sectors > 0:
            self._fsm.free(address, num_sectors)

    def _write_object_data(self, address: int, data: bytes) -> None:
        """Write an object's data at its allocated address."""
        if len(data) == 0:
            return
        if self._map is not None:
            self._map.write_object_data(address, data)
            return
        num_sectors = (len(data) + _ADFS_BYTES_PER_SECTOR - 1) // _ADFS_BYTES_PER_SECTOR
        view = self._disc.sector_range(address, num_sectors)
        view[:] = data + b"\x00" * (num_sectors * _ADFS_BYTES_PER_SECTOR - len(data))

    # --- Fragment sharing (New Map) ---
    #
    # FileCore packs several small files into one fragment rather than giving
    # each its own (minimum) fragment. A fragment with spare room is marked
    # shareable (its owner's indirect address carries sector offset 1); a later
    # small file in the same directory is placed in a spare sector of that
    # fragment, its indirect address carrying the 1-based sector offset. The
    # fragment is freed only when its last sharer is removed.

    def _allocate_file_space(
        self, parent_dir: _ADFSDirectory, parent_disc_address: int, data: bytes
    ) -> int:
        """Allocate space for a file, write its data, and return its address.

        On New Map discs a small file is packed into a shareable sibling
        fragment when one has room; otherwise a fresh fragment is allocated and
        marked shareable if it has a spare sector.
        """
        length = len(data)
        if self._map is None:
            address = self._allocate_object(length)
            self._write_object_data(address, data)
            return address

        secsize = self._map.disc_record.sector_size
        if 0 < length < self._map.min_fragment_bytes - secsize:
            shared = self._find_shareable_fragment(parent_dir, parent_disc_address, length)
            if shared is not None:
                self._map.write_object_data(shared, data)
                return shared

        address = self._map.allocate_object(length)
        frag_id = address >> 8
        if (
            length < self._map.min_fragment_bytes
            and self._map.fragment_capacity(frag_id) - length > secsize
        ):
            address = (frag_id << 8) | 1  # mark the fragment shareable
        self._map.write_object_data(address, data)
        return address

    def _objects_sharing(self, parent_dir: _ADFSDirectory, parent_disc_address: int, frag_id: int):
        """Yield ``(indirect, length)`` for every object occupying *frag_id*."""
        if (parent_disc_address >> 8) == frag_id:
            yield parent_disc_address, self._dir_format.size_in_bytes
        for entry in parent_dir.entries:
            if (entry.indirect_disc_address >> 8) == frag_id:
                yield entry.indirect_disc_address, entry.length

    def _find_shareable_fragment(
        self, parent_dir: _ADFSDirectory, parent_disc_address: int, length: int
    ) -> "int | None":
        """Return an indirect address to pack *length* bytes into, or ``None``.

        Candidates are the parent directory's own fragment (when marked
        shareable and not the root) and any sibling file whose fragment is
        marked shareable; each must be a single fragment with enough spare
        sectors after the objects already sharing it.
        """
        secsize = self._map.disc_record.sector_size
        needed = -(-length // secsize)

        candidates = []
        if (parent_disc_address & 0xFF) == 1 and parent_disc_address != self._root_address:
            candidates.append(parent_disc_address >> 8)
        for entry in parent_dir.entries:
            if not entry.is_directory and (entry.indirect_disc_address & 0xFF) == 1:
                candidates.append(entry.indirect_disc_address >> 8)

        for frag_id in candidates:
            if self._map.fragment_count(frag_id) != 1:
                continue
            capacity_sectors = self._map.fragment_capacity(frag_id) // secsize
            used_end = 0
            for indirect, obj_len in self._objects_sharing(
                parent_dir, parent_disc_address, frag_id
            ):
                start = (indirect & 0xFF) - 1 if (indirect & 0xFF) >= 1 else 0
                used_end = max(used_end, start + max(1, -(-obj_len // secsize)))
            if used_end + needed <= capacity_sectors:
                return (frag_id << 8) | (used_end + 1)
        return None

    def _release_object(
        self, parent_dir: _ADFSDirectory, parent_disc_address: int, entry: _ADFSDirectoryEntry
    ) -> None:
        """Free an object's fragment unless another object still shares it."""
        if self._map is None:
            self._free_object(entry.indirect_disc_address, entry.length)
            return
        frag_id = entry.indirect_disc_address >> 8
        still_shared = (parent_disc_address >> 8) == frag_id
        if not still_shared:
            for other in parent_dir.entries:
                if other.name != entry.name and (other.indirect_disc_address >> 8) == frag_id:
                    still_shared = True
                    break
        if not still_shared:
            self._map.free_object(entry.indirect_disc_address)

    @staticmethod
    def _with_entries(
        directory: _ADFSDirectory,
        new_entries: tuple,
        new_sequence: int,
    ) -> _ADFSDirectory:
        """Copy *directory* with new entries and sequence, preserving the rest.

        Notably preserves the Hugo/Nick signature so a New Map directory is not
        rewritten as "Hugo" when its entries change.
        """
        return _ADFSDirectory(
            name=directory.name,
            title=directory.title,
            parent_address=directory.parent_address,
            disc_address=directory.disc_address,
            entries=new_entries,
            sequence_number=new_sequence,
            signature=directory.signature,
        )

    def _new_file_attributes(
        self, existing: "_ADFSDirectoryEntry | None", access: Access | None
    ) -> _ADFSRawAttributes:
        """The attributes a written file gets, from *access* or its old entry."""
        current = existing.attributes if existing is not None else None
        if access is None:
            if current is not None:
                return current
            access = Access.WR | Access.PR
        return self.access_convention.from_canonical(access, current=current)

    def _write_file(
        self,
        path_parts: list[str],
        data: bytes,
        load_address: int,
        exec_address: int,
        access: Access | None,
    ) -> None:
        """Write a file to the disc image.

        Handles sector allocation, data writing, and directory update.
        If a file with the same name already exists, it is overwritten
        and its old sectors are freed. *access* is applied through the
        disc's access convention; ``None`` keeps a replaced file's
        attributes and gives a new file ``WR/R``.
        """
        filename = path_parts[-1]
        parent_dir, parent_disc_address = self._resolve_parent(path_parts)

        existing = parent_dir.find(filename)
        if existing is not None and existing.is_directory:
            raise ADFSPathError(f"Cannot overwrite directory '{filename}' with a file")

        # Fail before allocating if a brand-new entry would overflow the directory.
        if existing is None and len(parent_dir.entries) >= self._dir_format.max_entries:
            raise ADFSDirectoryFullError(
                f"Directory full: maximum {self._dir_format.max_entries} entries"
            )

        # A locked file may not be overwritten, as with *SAVE ("Locked").
        if existing is not None and existing.attributes.locked:
            raise ADFSFileLockedError(f"'{filename}' is locked")

        # Free the old data (honouring fragment sharing), then allocate and
        # write the new — possibly sharing a small file into a sibling fragment.
        if existing is not None:
            self._release_object(parent_dir, parent_disc_address, existing)
        address = self._allocate_file_space(parent_dir, parent_disc_address, data)

        new_entry = _ADFSDirectoryEntry(
            name=filename,
            load_address=load_address,
            exec_address=exec_address,
            length=len(data),
            indirect_disc_address=address,
            sequence_number=0,
            attributes=self._new_file_attributes(existing, access),
        )

        if existing is not None:
            new_entries = tuple(
                new_entry if _name_key(e.name) == _name_key(filename) else e
                for e in parent_dir.entries
            )
        else:
            new_entries = _insert_sorted(parent_dir.entries, new_entry)

        new_seq = (parent_dir.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(parent_dir, new_entries, new_seq),
            parent_disc_address,
            path_parts[:-1],
        )

    def _resolve_parent(
        self,
        path_parts: list[str],
    ) -> tuple[_ADFSDirectory, int]:
        """Navigate to the parent directory of a path.

        Args:
            path_parts: Path components, e.g. ["$", "Games", "Elite"].

        Returns:
            (parent_directory, parent_disc_address) tuple.
        """
        parent_parts = path_parts[:-1]
        if len(parent_parts) == 1:
            return self._read_root_directory(), self._root_address

        current_dir = self._read_root_directory()
        parent_disc_address = self._root_address
        for component in parent_parts[1:]:
            entry = current_dir.find(component)
            if entry is None:
                raise ADFSPathError(f"Directory not found: {component!r}")
            if not entry.is_directory:
                raise ADFSPathError(f"Not a directory: {component!r}")
            parent_disc_address = entry.indirect_disc_address
            current_dir = self._read_directory_at(parent_disc_address)
        return current_dir, parent_disc_address

    def _unlink_file(self, path_parts: list[str]) -> None:
        """Delete a file from the disc image."""
        filename = path_parts[-1]
        parent_dir, parent_disc_address = self._resolve_parent(path_parts)

        existing = parent_dir.find(filename)
        if existing is None:
            raise ADFSPathError(f"'{filename}' not found")
        if existing.is_directory:
            raise ADFSPathError(f"'{filename}' is a directory, use rmdir")
        if existing.attributes.locked:
            raise ADFSFileLockedError(f"'{filename}' is locked")

        self._release_object(parent_dir, parent_disc_address, existing)

        new_entries = tuple(
            e for e in parent_dir.entries if _name_key(e.name) != _name_key(filename)
        )
        new_seq = (parent_dir.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(parent_dir, new_entries, new_seq),
            parent_disc_address,
            path_parts[:-1],
        )

    def _mkdir(
        self, path_parts: list[str], *, load_address: int = 0, exec_address: int = 0
    ) -> None:
        """Create a new directory on the disc image with the given load/exec."""
        dirname = path_parts[-1]
        parent_dir, parent_disc_address = self._resolve_parent(path_parts)

        # Check for name collision
        existing = parent_dir.find(dirname)
        if existing is not None:
            raise ADFSEntryExistsError(f"'{dirname}' already exists")

        # Check directory capacity
        if len(parent_dir.entries) >= self._dir_format.max_entries:
            raise ADFSDirectoryFullError(
                f"Directory full: maximum {self._dir_format.max_entries} entries"
            )

        # Allocate space for the new directory and initialise its block. The
        # child inherits the parent's Hugo/Nick signature. Directories must sit
        # on a sector boundary — significant on the 1024-byte-sector D format.
        address = self._allocate_object(self._dir_format.size_in_bytes, sector_aligned=True)
        new_directory = _ADFSDirectory(
            name=dirname,
            title=dirname,
            parent_address=parent_disc_address,
            disc_address=address,
            entries=(),
            sequence_number=0,
            signature=parent_dir.signature,
        )
        self._write_directory_at(new_directory, address)

        # Add directory entry to parent
        new_entry = _ADFSDirectoryEntry(
            name=dirname,
            load_address=load_address,
            exec_address=exec_address,
            length=self._dir_format.size_in_bytes,
            indirect_disc_address=address,
            sequence_number=0,
            attributes=_ADFSRawAttributes(
                owner_read=True,
                owner_write=True,
                locked=False,
                directory=True,
                owner_execute=False,
                public_read=True,
                public_write=False,
                public_execute=False,
                private=False,
            ),
        )

        new_entries = _insert_sorted(parent_dir.entries, new_entry)
        new_seq = (parent_dir.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(parent_dir, new_entries, new_seq),
            parent_disc_address,
            path_parts[:-1],
        )

    def _rmdir(self, path_parts: list[str]) -> None:
        """Remove an empty directory from the disc image."""
        dirname = path_parts[-1]
        parent_dir, parent_disc_address = self._resolve_parent(path_parts)

        existing = parent_dir.find(dirname)
        if existing is None:
            raise ADFSPathError(f"'{dirname}' not found")
        if not existing.is_directory:
            raise ADFSPathError(f"'{dirname}' is not a directory")
        if existing.attributes.locked:
            raise ADFSFileLockedError(f"'{dirname}' is locked")

        # Check the directory is empty
        subdir = self._read_directory_at(existing.indirect_disc_address)
        if subdir.entries:
            raise ADFSDirectoryNotEmptyError(f"'{dirname}' is not empty")

        self._release_object(parent_dir, parent_disc_address, existing)

        new_entries = tuple(
            e for e in parent_dir.entries if _name_key(e.name) != _name_key(dirname)
        )
        new_seq = (parent_dir.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(parent_dir, new_entries, new_seq),
            parent_disc_address,
            path_parts[:-1],
        )

    def _rename(self, old_parts: list[str], new_parts: list[str]) -> None:
        """Rename or move a file or directory.

        Supports both same-directory renames and cross-directory moves.
        No data is copied — only directory entries are updated.
        """
        old_name = old_parts[-1]
        new_name = new_parts[-1]

        src_dir, src_disc_address = self._resolve_parent(old_parts)
        dst_dir, dst_disc_address = self._resolve_parent(new_parts)

        existing = src_dir.find(old_name)
        if existing is None:
            raise ADFSPathError(f"'{old_name}' not found")

        # Check target doesn't already exist
        if dst_dir.find(new_name) is not None:
            raise ADFSEntryExistsError(f"'{new_name}' already exists")

        # Build the entry with the new name
        renamed = _ADFSDirectoryEntry(
            name=new_name,
            load_address=existing.load_address,
            exec_address=existing.exec_address,
            length=existing.length,
            indirect_disc_address=existing.indirect_disc_address,
            sequence_number=existing.sequence_number,
            attributes=existing.attributes,
        )

        if src_disc_address == dst_disc_address:
            # Same directory — drop the old entry and re-insert under the
            # new name so the directory stays sorted (the new name may sort
            # to a different position than the old one).
            remaining = tuple(
                e for e in src_dir.entries if _name_key(e.name) != _name_key(old_name)
            )
            new_entries = _insert_sorted(remaining, renamed)
            new_seq = (src_dir.sequence_number + 1) & 0xFF
            self._write_directory_at(
                self._with_entries(src_dir, new_entries, new_seq), src_disc_address
            )
        else:
            # Cross-directory move: check capacity, remove from source, add to destination
            if len(dst_dir.entries) >= self._dir_format.max_entries:
                raise ADFSDirectoryFullError(
                    f"Destination directory full: maximum {self._dir_format.max_entries} entries"
                )

            # Remove from source
            src_entries = tuple(
                e for e in src_dir.entries if _name_key(e.name) != _name_key(old_name)
            )
            src_seq = (src_dir.sequence_number + 1) & 0xFF
            self._write_directory_at(
                self._with_entries(src_dir, src_entries, src_seq), src_disc_address
            )

            # Add to destination (re-read since it may have changed if
            # nested), keeping the directory sorted.
            dst_dir = self._read_directory_at(dst_disc_address)
            dst_entries = _insert_sorted(dst_dir.entries, renamed)
            dst_seq = (dst_dir.sequence_number + 1) & 0xFF
            self._write_directory_at(
                self._with_entries(dst_dir, dst_entries, dst_seq), dst_disc_address
            )

    def _set_locked(self, path_parts: list[str], locked: bool) -> None:
        """Set or clear the locked attribute on a file."""
        filename = path_parts[-1]
        parent_dir, parent_disc_address = self._resolve_parent(path_parts)

        existing = parent_dir.find(filename)
        if existing is None:
            raise ADFSPathError(f"'{filename}' not found")

        # Build entry with updated locked flag
        updated_attrs = _ADFSRawAttributes(
            owner_read=existing.attributes.owner_read,
            owner_write=existing.attributes.owner_write,
            locked=locked,
            directory=existing.attributes.directory,
            owner_execute=existing.attributes.owner_execute,
            public_read=existing.attributes.public_read,
            public_write=existing.attributes.public_write,
            public_execute=existing.attributes.public_execute,
            private=existing.attributes.private,
        )

        updated_entry = _ADFSDirectoryEntry(
            name=existing.name,
            load_address=existing.load_address,
            exec_address=existing.exec_address,
            length=existing.length,
            indirect_disc_address=existing.indirect_disc_address,
            sequence_number=existing.sequence_number,
            attributes=updated_attrs,
        )

        new_entries = tuple(
            updated_entry if _name_key(e.name) == _name_key(filename) else e
            for e in parent_dir.entries
        )
        new_seq = (parent_dir.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(parent_dir, new_entries, new_seq),
            parent_disc_address,
            path_parts[:-1],
        )

    def _chmod(self, path_parts: list[str], access: int) -> None:
        """Set access attributes on a file or directory."""
        filename = path_parts[-1]
        parent_dir, parent_disc_address = self._resolve_parent(path_parts)

        existing = parent_dir.find(filename)
        if existing is None:
            raise ADFSPathError(f"'{filename}' not found")

        # The convention replaces the access bits and keeps D from the
        # existing entry.
        updated_attrs = self.access_convention.from_canonical(
            Access(int(access)),
            AccessContext(is_directory=existing.attributes.directory),
            current=existing.attributes,
        )

        updated_entry = _ADFSDirectoryEntry(
            name=existing.name,
            load_address=existing.load_address,
            exec_address=existing.exec_address,
            length=existing.length,
            indirect_disc_address=existing.indirect_disc_address,
            sequence_number=existing.sequence_number,
            attributes=updated_attrs,
        )

        new_entries = tuple(
            updated_entry if _name_key(e.name) == _name_key(filename) else e
            for e in parent_dir.entries
        )
        new_seq = (parent_dir.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(parent_dir, new_entries, new_seq),
            parent_disc_address,
            path_parts[:-1],
        )

    def _set_load_address(self, path_parts: list[str], address: int) -> None:
        """Set load address on a file or directory."""
        filename = path_parts[-1]
        parent_dir, parent_disc_address = self._resolve_parent(path_parts)

        existing = parent_dir.find(filename)
        if existing is None:
            raise ADFSPathError(f"'{filename}' not found")

        updated_entry = _ADFSDirectoryEntry(
            name=existing.name,
            load_address=address,
            exec_address=existing.exec_address,
            length=existing.length,
            indirect_disc_address=existing.indirect_disc_address,
            sequence_number=existing.sequence_number,
            attributes=existing.attributes,
        )

        new_entries = tuple(
            updated_entry if _name_key(e.name) == _name_key(filename) else e
            for e in parent_dir.entries
        )
        new_seq = (parent_dir.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(parent_dir, new_entries, new_seq),
            parent_disc_address,
            path_parts[:-1],
        )

    def _set_exec_address(self, path_parts: list[str], address: int) -> None:
        """Set exec address on a file or directory."""
        filename = path_parts[-1]
        parent_dir, parent_disc_address = self._resolve_parent(path_parts)

        existing = parent_dir.find(filename)
        if existing is None:
            raise ADFSPathError(f"'{filename}' not found")

        updated_entry = _ADFSDirectoryEntry(
            name=existing.name,
            load_address=existing.load_address,
            exec_address=address,
            length=existing.length,
            indirect_disc_address=existing.indirect_disc_address,
            sequence_number=existing.sequence_number,
            attributes=existing.attributes,
        )

        new_entries = tuple(
            updated_entry if _name_key(e.name) == _name_key(filename) else e
            for e in parent_dir.entries
        )
        new_seq = (parent_dir.sequence_number + 1) & 0xFF
        self._persist_directory(
            self._with_entries(parent_dir, new_entries, new_seq),
            parent_disc_address,
            path_parts[:-1],
        )


def _assert_entries_sorted(entries: tuple[_ADFSDirectoryEntry, ...]) -> None:
    """Assert directory entries are case-insensitively sorted and unique.

    ADFS uses a linear scan with early termination for file lookup, so an
    out-of-order *or* duplicated entry is silently unreachable. Both are
    caught at write time rather than surfacing as mysterious "Not found"
    errors on real hardware. (Sorting alone permits equal — i.e.
    duplicate — names, so uniqueness is asserted separately.)
    """
    key = _name_key
    assert_no_duplicate_names([entry.name for entry in entries], where="ADFS directory", key=key)
    for i in range(1, len(entries)):
        prev = key(entries[i - 1].name)
        curr = key(entries[i].name)
        assert prev <= curr, (
            f"ADFS directory entries out of order: "
            f"{entries[i - 1].name!r} (#{i - 1}) > {entries[i].name!r} (#{i})"
        )


def _insert_sorted(
    entries: tuple[_ADFSDirectoryEntry, ...],
    new_entry: _ADFSDirectoryEntry,
) -> tuple[_ADFSDirectoryEntry, ...]:
    """Insert a directory entry in case-insensitive sorted order.

    ADFS directories must be sorted ascending by name because the
    ROM uses a linear scan with early termination for file lookup.
    Inserting out of order makes files unreachable.
    """
    key = _name_key(new_entry.name)
    items = list(entries)
    pos = len(items)
    for i, existing in enumerate(items):
        if _name_key(existing.name) > key:
            pos = i
            break
    items.insert(pos, new_entry)
    return tuple(items)


#: The emulator-header offset some hard disc images (``.hdf``/``.hd4``) prepend:
#: the whole FileCore disc is shifted by this many bytes (modulo the disc size).
_HDF_HEADER_OFFSET = 0x200


def _try_new_map(unified: UnifiedDisc) -> "NewMap | None":
    """Return a :class:`NewMap` if this disc uses the New Map, else ``None``.

    Probes for the FileCore disc record at the disc start and, failing that, at
    the 0x200 emulator-header offset that some hard disc images prepend.
    """
    for base_offset in (0, _HDF_HEADER_OFFSET):
        new_map = _try_new_map_at(unified, base_offset)
        if new_map is not None:
            return new_map
    return None


def _try_new_map_at(unified: UnifiedDisc, base_offset: int) -> "NewMap | None":
    """Try to read a New Map whose disc starts *base_offset* bytes into the image.

    Confirms a plausible disc record with the relevant zone check, so an Old-map
    disc (whose leading sectors are a free-space map, not a disc record) or a
    wrong header offset is not misread.
    """
    from oaknut.adfs.new_map import calculate_zone_check, compute_bootmap

    base = base_offset // _ADFS_BYTES_PER_SECTOR
    if unified.num_sectors < base + _bytes_to_sectors(0xE00):
        return None

    # Single-zone (E/E+): disc record at 0x04, zone 0 at the disc start.
    single = DiscRecord.parse(unified.sector_range(base, 1), offset=0x04)
    if single.looks_valid() and single.nzones == 1:
        sectors = single.sector_size // _ADFS_BYTES_PER_SECTOR
        zone0 = unified.sector_range(base, sectors)
        if zone0[0x00] == calculate_zone_check(zone0, 0, single.log2_sector_size):
            return _new_map_over(unified, single, base_offset)

    # Multi-zone (F/F+/hard disc): a partial disc record in the boot block at
    # 0xDC0 locates the mid-disc map and the full disc record.
    boot = unified.sector_range(base, _bytes_to_sectors(0xE00))
    partial = DiscRecord.parse(boot, offset=0xDC0)
    if partial.looks_valid() and partial.nzones > 1:
        bootmap = compute_bootmap(partial)
        physical = bootmap + base_offset
        first = physical // _ADFS_BYTES_PER_SECTOR
        map_sectors = 2 * partial.nzones * partial.sector_size // _ADFS_BYTES_PER_SECTOR
        if physical % _ADFS_BYTES_PER_SECTOR == 0 and first + map_sectors <= unified.num_sectors:
            drview = unified.sector_range(first, _bytes_to_sectors(0x100))
            full = DiscRecord.parse(drview, offset=0x04)
            if full.looks_valid() and full.nzones == partial.nzones:
                map_sectors = full.nzones * full.sector_size // _ADFS_BYTES_PER_SECTOR
                map_view = unified.sector_range(first, map_sectors)
                if all(
                    map_view[zone * full.sector_size]
                    == calculate_zone_check(map_view, zone, full.log2_sector_size)
                    for zone in range(full.nzones)
                ):
                    return _new_map_over(unified, full, base_offset)

    return None


def _bytes_to_sectors(num_bytes: int) -> int:
    """Number of 256-byte sectors needed to cover *num_bytes*."""
    return (num_bytes + _ADFS_BYTES_PER_SECTOR - 1) // _ADFS_BYTES_PER_SECTOR


def _new_map_over(unified: UnifiedDisc, disc_record: DiscRecord, base_offset: int = 0) -> NewMap:
    """Build a :class:`NewMap` over *unified* using *disc_record*.

    Shared by New Map detection and blank-image creation. The map view spans
    both zone-0 copies (primary + duplicate) so mutations can refresh the copy.
    *base_offset* is the emulator-header shift (0 for a plain image, 0x200 for a
    ``.hdf``): every disc address is translated to a physical image offset by
    adding it modulo the disc size, so an object at the very end that wraps into
    the header region is still read correctly. The read/write closures resolve
    those physical offsets to the covering sectors, for any map granularity.
    """
    from oaknut.adfs.new_map import compute_bootmap

    secsize = disc_record.sector_size
    disc_size = disc_record.disc_size
    bootmap = compute_bootmap(disc_record)
    # Both map copies: nzones zones × 2 copies, starting at bootmap.
    map_sectors = (2 * disc_record.nzones * secsize) // _ADFS_BYTES_PER_SECTOR
    map_view = unified.sector_range((bootmap + base_offset) // _ADFS_BYTES_PER_SECTOR, map_sectors)

    def _read_physical(physical: int, length: int) -> bytes:
        first = physical // _ADFS_BYTES_PER_SECTOR
        count = (physical + length + _ADFS_BYTES_PER_SECTOR - 1) // _ADFS_BYTES_PER_SECTOR - first
        if first + count > unified.num_sectors:
            raise ADFSBeyondImageError("data", first, count, unified.num_sectors)
        data = unified.sector_range(first, count)
        start = physical - first * _ADFS_BYTES_PER_SECTOR
        return bytes(data[start : start + length])

    def read_bytes(disc_address: int, length: int) -> bytes:
        physical = (disc_address + base_offset) % disc_size
        if physical + length <= disc_size:
            return _read_physical(physical, length)
        head = disc_size - physical
        return _read_physical(physical, head) + _read_physical(0, length - head)

    def _write_physical(physical: int, data: bytes) -> None:
        first = physical // _ADFS_BYTES_PER_SECTOR
        end = physical + len(data) + _ADFS_BYTES_PER_SECTOR - 1
        count = end // _ADFS_BYTES_PER_SECTOR - first
        view = unified.sector_range(first, count)
        start = physical - first * _ADFS_BYTES_PER_SECTOR
        view[start : start + len(data)] = data

    def write_bytes(disc_address: int, data: bytes) -> None:
        physical = (disc_address + base_offset) % disc_size
        if physical + len(data) <= disc_size:
            _write_physical(physical, data)
            return
        head = disc_size - physical
        _write_physical(physical, data[:head])
        _write_physical(0, data[head:])

    return NewMap(map_view, disc_record, read_bytes, write_bytes, base_offset=base_offset)


def _detect_directory_layout(unified: UnifiedDisc) -> tuple[ADFSDirectoryFormat, int]:
    """Detect the directory format and root sector for an old-map disc.

    Returns ``(format, root_sector)``:

      * Old directory (S/M/L) — root at sector 2 (0x200);
      * New directory (D) — root at sector 4 (0x400).

    Each candidate is confirmed by parsing it in full (signature, tail and,
    for the New directory, the ROR-13 check byte), so a "Hugo"/"Nick" byte
    pattern that is really file data cannot be mistaken for a root.

    Raises:
        ADFSError: If neither layout yields a valid root directory.
    """
    old = OldDirectoryFormat()
    try:
        old_data = unified.sector_range(_OLD_MAP_ROOT_SECTOR, old.size_in_sectors)
        old.parse(old_data, _OLD_MAP_ROOT_SECTOR)
        return old, _OLD_MAP_ROOT_SECTOR
    except ADFSDirectoryError:
        pass

    new = NewDirectoryFormat()
    try:
        new_data = unified.sector_range(_D_MAP_ROOT_SECTOR, new.size_in_sectors)
        new.parse(new_data, _D_MAP_ROOT_SECTOR)
        return new, _D_MAP_ROOT_SECTOR
    except ADFSDirectoryError:
        pass

    sig2 = bytes(unified.sector_range(_OLD_MAP_ROOT_SECTOR, 1)[1:5])
    sig4 = bytes(unified.sector_range(_D_MAP_ROOT_SECTOR, 1)[1:5])
    raise ADFSError(
        "no ADFS root directory: expected 'Hugo' at &201 or 'Hugo'/'Nick' at &401, "
        f"found {describe_bytes(sig2)} and {describe_bytes(sig4)}"
    )
