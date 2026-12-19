"""ADFS as an oaknut.filesystem extension.

Adapts the existing :class:`~oaknut.adfs.ADFS` class to the
:class:`~oaknut.filesystem.Filesystem` contract. ADFS hosts a *reserved
tail* region (where an AFS or DRDOS-FAT filesystem may live), which it
exposes generically via :class:`~oaknut.filesystem.RegionHost` and in
:meth:`probe`'s ``reserved_regions`` — computed from ADFS's *own*
old-map extent, with no knowledge of what occupies the tail. The
coordinator recurses into it.

Part of Phase B of the filesystem-extensibility refactor.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from oaknut.adfs.adfs import ADFS as _ADFSDisc
from oaknut.adfs.directory import ADFS_NAME_GRAMMAR
from oaknut.adfs.exceptions import ADFSError
from oaknut.adfs.free_space_map import _calculate_old_map_checksum
from oaknut.discimage import BYTES_PER_SECTOR
from oaknut.file import AcornMeta
from oaknut.file.datestamp import decode_datestamp, encode_datestamp, is_datestamped
from oaknut.filesystem import (
    FLOPPY,
    WINCHESTER,
    Confidence,
    Entry,
    Filesystem,
    FilesystemError,
    Geometry,
    GeometryGrammar,
    Identification,
    ImageReader,
    Lens,
    Partition,
    Rejection,
    floppy_geometry,
)
from oaknut.filesystem.wildcards import ACORN_WILDCARDS, AcornWildcards

# The old free-space map occupies sectors 0–1.
_MAP_BYTES = 512


# ADFS floppy geometries. The old-map S/M/L discs use 256-byte sectors (16
# per track); the New-map/New-directory family (D onwards) uses 1024-byte
# sectors. D, E and E+ share a physical size (800K), as do F/F+ (1.6M) and
# G/G+ (3.2M), so each carries a ``variant`` tag that ``create`` reads to
# pick the on-disc layout — geometry alone cannot tell them apart.
def _adfs_new_floppy(variant: str, *, sectors_per_track: int, label: str) -> Geometry:
    return floppy_geometry(
        tracks=80,
        sides=2,
        sectors_per_track=sectors_per_track,
        bytes_per_sector=1024,
        label=label,
        variant=variant,
    )


_ADFS_PRESETS = {
    "s": floppy_geometry(tracks=40, sides=1, sectors_per_track=16, label="ADFS S (40T SS)"),
    "m": floppy_geometry(tracks=80, sides=1, sectors_per_track=16, label="ADFS M (80T SS)"),
    "l": floppy_geometry(tracks=80, sides=2, sectors_per_track=16, label="ADFS L (80T DS)"),
    "d": _adfs_new_floppy("d", sectors_per_track=5, label="ADFS D (800K, New dir)"),
    "e": _adfs_new_floppy("e", sectors_per_track=5, label="ADFS E (800K, New map)"),
    "e+": _adfs_new_floppy("e+", sectors_per_track=5, label="ADFS E+ (800K, Big dir)"),
    "f": _adfs_new_floppy("f", sectors_per_track=10, label="ADFS F (1.6M, New map)"),
    "f+": _adfs_new_floppy("f+", sectors_per_track=10, label="ADFS F+ (1.6M, Big dir)"),
    "g": _adfs_new_floppy("g", sectors_per_track=20, label="ADFS G (3.2M, New map)"),
    "g+": _adfs_new_floppy("g+", sectors_per_track=20, label="ADFS G+ (3.2M, Big dir)"),
}


def _propose_geometry(size: int) -> Geometry | None:
    """The floppy geometry matching *size*, or None for a hard disc.

    Hard-disc geometry (cylinders/heads/SPT) is not derivable from the
    image alone — it needs the ``.dsc`` sidecar — so it is left
    unresolved here.
    """
    for geometry in _ADFS_PRESETS.values():
        if size == geometry.image_size:
            return geometry
    return None


# The old map records a reserved-tail info-sector pointer at &F6 of
# sector 0 (the gap after the 82-entry free-start table). It is the
# logical sector of the tail filesystem's info sector; the region
# begins one sector before it. Zero on a disc with no reserved tail.
# This is ADFS's own reservation record — read without interpreting
# what occupies the region (AFS, DRDOS-FAT, …). Works for both a hard
# disc (tail beyond the ADFS extent) and a floppy (tail carved within).
_RESERVED_TAIL_POINTER_OFFSET = 0xF6


def _reserved_regions(reader: ImageReader) -> tuple[Partition, ...]:
    """The tail region ADFS reserves for another filesystem, in logical sectors."""
    sector0 = reader.read(0, BYTES_PER_SECTOR)
    if len(sector0) < BYTES_PER_SECTOR:
        return ()
    pointer = int.from_bytes(
        sector0[_RESERVED_TAIL_POINTER_OFFSET : _RESERVED_TAIL_POINTER_OFFSET + 4],
        "little",
    )
    if pointer <= 0:
        return ()
    start_sector = pointer - 1
    total_sectors = reader.size // BYTES_PER_SECTOR
    if 0 < start_sector < total_sectors:
        return (Partition("", start_sector, total_sectors - start_sector),)
    return ()


class _ADFSMount(AcornWildcards):
    """A :class:`~oaknut.filesystem.Mount` over an :class:`ADFS` instance.

    Implements the core plus ``HierarchicalDirectories``, ``AcornMetadata``,
    ``Titled``, ``Bootable``, ``FreeSpace`` and ``RegionHost``.
    """

    #: ADFS load/exec are full 32-bit fields; display them as eight hex
    #: digits, as RISC OS ``*Info`` does.
    address_hex_digits = 8

    def __init__(
        self,
        adfs: _ADFSDisc,
        reserved: tuple[Partition, ...],
        geometry: "Geometry | None" = None,
    ):
        self._adfs = adfs
        self._reserved = reserved
        # The geometry the disc was opened with — carries hard-disc CHS
        # from a .dsc sidecar that the content alone cannot supply.
        self._geometry = geometry

    def close(self) -> None:
        """Close the disc, releasing its view of the reader's buffer. Idempotent."""
        self._adfs.close()

    def __enter__(self) -> "_ADFSMount":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    @property
    def access_convention(self):
        """How this disc's access maps to and from the canonical word.

        Depends on the directory format: see :attr:`ADFS.access_convention`.
        """
        return self._adfs.access_convention

    @property
    def name_encoding(self) -> str:
        """The codec this disc's names are stored in, for INF name fields.

        Depends on the directory format: ASCII for Old and New
        directories, Latin-1 for Big ones.
        """
        return self._adfs._name_grammar.codec

    def path_root(self) -> str:
        return "$"

    def default_directory(self) -> str:
        return self.path_root()

    def _navigate(self, path: str):
        return self._adfs.path(path)

    def stat(self, path: str) -> Entry:
        target = self._navigate(path)
        st = target.stat()
        return Entry(name=target.name, is_dir=st.is_directory, length=st.length, path=target.path)

    def join(self, parent: str, name: str) -> str:
        return self._navigate(parent)._join_name(name).path

    def iter_entries(self, path: str) -> Iterable[Entry]:
        for child in self._navigate(path).iterdir():
            st = child.stat()
            yield Entry(name=child.name, is_dir=st.is_directory, length=st.length, path=child.path)

    def exists(self, path: str) -> bool:
        return self._navigate(path).exists()

    def read_bytes(self, path: str) -> bytes:
        return self._navigate(path).read_bytes()

    def write_bytes(self, path: str, data: bytes) -> None:
        self._navigate(path).write_bytes(data)

    def remove(self, path: str, *, force: bool = False) -> None:
        from oaknut.adfs.exceptions import ADFSFileLockedError

        target = self._navigate(path)
        delete = target.rmdir if target.is_dir() else target.unlink
        try:
            delete()
        except ADFSFileLockedError:
            if not force:
                raise
            target.unlock()
            delete()

    def rename(self, old_path: str, new_path: str) -> None:
        self._navigate(old_path).rename(new_path)

    # -- HierarchicalDirectories --
    def make_directory(
        self,
        path: str,
        *,
        parents: bool = False,
        exist_ok: bool = False,
        title: str | None = None,
        datestamp: datetime | None = None,
    ) -> None:
        target = self._navigate(path)
        target.mkdir(parents=parents, exist_ok=exist_ok, datestamp=datestamp)
        # ADFS directories carry a title.
        if title is not None:
            target.title = title

    # -- AcornMetadata --
    def acorn_meta(self, path: str) -> AcornMeta:
        stat = self._navigate(path).stat()
        return AcornMeta(
            load_address=stat.load_address,
            exec_address=stat.exec_address,
            access=int(stat.access),
        )

    def _navigate_to_entry(self, path: str, change: str):
        """The object at *path*, refusing the root, which has no directory entry.

        *change* says what its entry was wanted for, for the message.
        """
        from oaknut.adfs.exceptions import ADFSPathError

        target = self._navigate(path)
        if target.path == self.path_root():
            raise ADFSPathError(f"cannot {change} the root directory")
        return target

    def set_acorn_meta(self, path: str, meta: AcornMeta) -> None:
        target = self._navigate_to_entry(path, "set the attributes of")
        if meta.load_address is not None:
            target.set_load_address(meta.load_address)
        if meta.exec_address is not None:
            target.set_exec_address(meta.exec_address)
        if meta.access is not None:
            target.chmod(int(meta.access))

    # -- Filetyped / Datestamped --
    #
    @property
    def metadata_lens(self) -> Lens:
        # The Arthur/RISC OS shapes fold a filetype and datestamp into
        # load/exec by default; the 8-bit S/M/L shapes keep addresses there.
        return Lens.TYPE_DATE if self._adfs.uses_typed_metadata else Lens.ADDRESSES

    # Both are encoded in the load/exec fields under the 0xFFF marker, so
    # setting one preserves the other; adopting the marker on a plain
    # addressed file uses deterministic defaults (epoch date, Data type).
    @property
    def datestamp_resolution(self) -> timedelta:
        return timedelta(milliseconds=10)  # ADFS keeps centiseconds

    def filetype(self, path: str) -> int | None:
        stat = self._navigate(path).stat()
        if not is_datestamped(stat.load_address, stat.exec_address):
            return None
        return (stat.load_address >> 8) & 0xFFF

    def set_filetype(self, path: str, filetype: int) -> None:
        target = self._navigate_to_entry(path, "set a filetype on")
        stat = target.stat()
        if is_datestamped(stat.load_address, stat.exec_address):
            date_high = stat.load_address & 0xFF  # preserve the existing date
        else:
            date_high = 0x00  # plain file: deterministic epoch date
            target.set_exec_address(0x00000000)
        target.set_load_address(0xFFF00000 | ((filetype & 0xFFF) << 8) | date_high)

    def datestamp(self, path: str) -> datetime | None:
        stat = self._navigate(path).stat()
        return decode_datestamp(stat.load_address, stat.exec_address)

    def set_datestamp(self, path: str, when: datetime) -> None:
        target = self._navigate_to_entry(path, "set a datestamp on")
        stat = target.stat()
        if is_datestamped(stat.load_address, stat.exec_address):
            filetype = (stat.load_address >> 8) & 0xFFF  # preserve the type
        else:
            filetype = 0xFFD  # plain file: default to Data
        date_high, exec_word = encode_datestamp(when)
        target.set_load_address(0xFFF00000 | (filetype << 8) | date_high)
        target.set_exec_address(exec_word)

    # -- Titled / Bootable --
    @property
    def title(self) -> str:
        return self._adfs.title

    def set_title(self, title: str) -> None:
        self._adfs.title = title

    # -- DirectoryTitled --
    def directory_title(self, path: str) -> str:
        return self._navigate(path).title

    def set_directory_title(self, path: str, title: str) -> None:
        self._navigate(path).title = title

    @property
    def boot_option(self):
        return self._adfs.boot_option

    def set_boot_option(self, option) -> None:
        self._adfs.boot_option = option

    # -- FreeSpace --
    def free_bytes(self) -> int:
        return self._adfs.free_space

    # -- Sized --
    def size_bytes(self) -> int:
        # The ADFS slice — excludes any reserved AFS tail — so partition
        # sizes sum to the whole disc.
        return self._adfs.total_size

    # -- PhysicalGeometry --
    def disc_geometry(self):
        from oaknut.filesystem import DiscGeometry

        # A hard disc carries its CHS only in the .dsc sidecar, surfaced
        # through the opened geometry; a floppy's CHS is implied by its
        # size and recorded on the disc itself.
        opened = self._geometry
        if opened is not None and opened.cylinders is not None:
            cylinders, heads, spt = (
                opened.cylinders,
                opened.heads,
                opened.sectors_per_track,
            )
        else:
            geom = self._adfs.geometry
            cylinders, heads, spt = geom.cylinders, geom.heads, geom.sectors_per_track
        return DiscGeometry(
            label=f"{cylinders} cylinders × {heads} heads × {spt} sectors/track",
            sectors_per_cylinder=heads * spt,
            total_sectors=cylinders * heads * spt,
        )

    # -- FreeMap --
    def free_map(self):
        from oaknut.filesystem import FreeMapData

        fsm = self._adfs._fsm
        regions = tuple((start // 256, length // 256) for start, length in fsm.free_space_entries())
        return FreeMapData(free_regions=regions, total_sectors=fsm.total_sectors)

    # -- Compactable --
    def compact(self, *, order=()) -> int:
        if order:
            raise ValueError("ADFS compaction does not support an explicit file order")
        return self._adfs.compact()

    # -- Validatable --
    def validate(self) -> list:
        return self._adfs.validate()

    # -- RegionHost --
    def reserved_regions(self) -> tuple[Partition, ...]:
        return self._reserved


class ADFS(Filesystem):
    """ADFS — Acorn's hierarchical filing system (floppies and hard discs).

    Detects the Old map (S, M, L, D) by its root-directory signature
    ('Hugo' or 'Nick'), corroborated by the free-space-map checksums, and
    the FileCore New map (E, F, G, the + formats and hard discs) by its
    disc record and zone check. A reserved tail region — where an AFS (Level 3 File
    Server) or DRDOS FAT filesystem may live — is reported for the
    coordinator to recurse into; ADFS itself stays ignorant of it.
    """

    wildcard_syntax = ACORN_WILDCARDS
    name_grammar = ADFS_NAME_GRAMMAR

    #: Recognised suffixes. Identification is content-first, so the emulator
    #: and SCSI-adaptor raw hard-disc images (Arculator .hdf, BlueSCSI
    #: .hdf/.hda) open regardless of suffix; listing them here only makes the
    #: extension a positive tie-breaker when another filesystem probes equally.
    extensions = frozenset({".adf", ".ads", ".adm", ".adl", ".dat", ".hdf", ".hda"})
    #: ADFS is the default creator for all its extensions, including the
    #: hard-disc .dat (AFS, which also reads .dat, is made inside an ADFS
    #: disc by afs-init, not by `disc create`).
    creates = frozenset({".adf", ".ads", ".adm", ".adl", ".dat"})
    repairs = (
        "A stale check byte on an old-format (S/M/L) directory — typically a "
        "RISC OS checksum that 8-bit ADFS kept when it changed the directory — "
        "is set to the directory's true checksum.",
        "On an image truncated short of its disc, a directory or file lying "
        "wholly past the end is removed from its directory, a file running past "
        "the end is cut to the part the image holds, and the disc size is set to "
        "the image's. An image that merely stops after its last object in use is "
        "left alone.",
    )

    def probe(self, reader: ImageReader) -> Identification | Rejection:
        if reader.size < _MAP_BYTES:
            return Rejection(
                self.name,
                f"image too small for an ADFS free-space map: {reader.size} bytes, "
                f"needs {_MAP_BYTES}",
            )

        # Recognise exactly what ``open`` can read: the content detector
        # handles every layout (Old map with Old or New directories, and the
        # New map — single-zone, multi-zone and hard disc). It validates the
        # FileCore disc record and zone check (New map) or the directory root
        # (Old map), and rejects non-ADFS data, so a clean parse is the
        # recognition signal — no separate signature pre-check that could drift
        # from what the reader actually supports.
        # The disc is read through a borrowed view of the reader's buffer,
        # released as identification finishes: on a writable reader that
        # view is live onto the mapping, which cannot close while it lives.
        with reader.buffer() as buffer:
            try:
                adfs = _ADFSDisc.from_buffer(buffer)
            except ADFSError as exc:
                # The reader's own reason for refusing the disc is the user's.
                return Rejection(self.name, str(exc))
            with adfs:
                return self._identification(adfs, reader)

    def _identification(self, adfs: _ADFSDisc, reader: ImageReader) -> Identification:
        """What *adfs*, read from *reader*, shows about the disc."""
        if adfs.is_new_map:
            dr = adfs._map.disc_record
            layout = "Big directories" if dr.uses_big_directories else "New directories"
            zones = "single-zone" if dr.nzones == 1 else f"{dr.nzones}-zone"
            evidence = [f"New map FileCore disc record and zone check valid ({zones}, {layout})"]
            structurally_strong = True
        else:
            sectors = reader.read(0, _MAP_BYTES)
            has_hugo = reader.read(0x201, 4) == b"Hugo"
            # A New directory root sits one sector later and may carry either
            # the BBC ('Hugo') or Acorn ('Nick') signature.
            new_root_signature = reader.read(0x401, 4)
            has_new_directory = new_root_signature in (b"Hugo", b"Nick")
            map_valid = (
                _calculate_old_map_checksum(sectors, 0) == sectors[0xFF]
                and _calculate_old_map_checksum(sectors, 0x100) == sectors[0x1FF]
            )
            if has_hugo:
                evidence = ["Old-format root directory ('Hugo')"]
            elif has_new_directory:
                signature = new_root_signature.decode("latin-1")
                evidence = [f"New-directory root ('{signature}') on the Old map"]
            else:
                evidence = ["ADFS root directory"]
            if map_valid:
                evidence.append("Old-map free-space-map checksums valid")
            structurally_strong = map_valid

        # A valid root and map do not guarantee the disc can be walked: a
        # corrupt subdirectory only surfaces on descent. Don't claim STRONG for
        # an image a single ``ls`` would fail to traverse.
        traverses = not adfs._directory_tree_errors()
        if not traverses:
            evidence.append("directory tree is not fully traversable")
        confidence = (
            Confidence.STRONG if (structurally_strong and traverses) else Confidence.PROBABLE
        )

        return Identification(
            filesystem=self.name,
            confidence=confidence,
            evidence=tuple(evidence),
            geometry=_propose_geometry(reader.size),
            reserved_regions=_reserved_regions(reader),
        )

    def open(
        self, reader: ImageReader, geometry: Geometry | None = None, *, surface: int = 0
    ) -> _ADFSMount:
        # ADFS is a single logical volume spanning all physical surfaces, so
        # it has no per-surface drive; *surface* is accepted for contract
        # uniformity and ignored.
        # ADFS addresses sectors linearly, so the disc reads correctly from
        # the buffer regardless of geometry; the geometry is retained so
        # the mount can *report* the hard-disc CHS a .dsc sidecar supplies.
        # Building over the reader's buffer() means mutations persist to the
        # file when the reader is writable, and run against a private copy
        # when it is not.
        return _ADFSMount(
            _ADFSDisc.from_buffer(reader.buffer()), _reserved_regions(reader), geometry
        )

    def geometry_grammar(self) -> GeometryGrammar:
        return GeometryGrammar(presets=dict(_ADFS_PRESETS), kinds=(FLOPPY, WINCHESTER))

    def default_geometry(self, suffix: str) -> Geometry | None:
        # The single-shape floppy extensions map to their preset; .adf is
        # ambiguous (S or M) and .dat is an open-ended hard disc, so both
        # need an explicit --geometry.
        return {
            ".ads": _ADFS_PRESETS["s"],
            ".adm": _ADFS_PRESETS["m"],
            ".adl": _ADFS_PRESETS["l"],
        }.get(suffix.lower())

    def create(
        self, filepath, geometry: Geometry, *, title: str, sidecars: tuple[str, ...] = ("dsc",)
    ) -> None:
        from oaknut.adfs import (
            ADFS_D,
            ADFS_E,
            ADFS_E_PLUS,
            ADFS_F,
            ADFS_F_PLUS,
            ADFS_G,
            ADFS_G_PLUS,
            ADFS_L,
            ADFS_M,
            ADFS_S,
        )

        if geometry.cylinders is not None:
            # Hard disc: create from the CHS the geometry carries.
            with _ADFSDisc.create_file(
                filepath,
                cylinders=geometry.cylinders,
                heads=geometry.heads,
                sectors_per_track=geometry.sectors_per_track,
                title=title,
                sidecars=tuple(sidecars),
            ):
                pass
            return
        # Floppy. A variant tag names the exact format for the New-map/New-dir
        # family (whose members share a size); otherwise the old-map S/M/L
        # discs are unambiguous by size.
        by_variant = {
            "d": ADFS_D,
            "e": ADFS_E,
            "e+": ADFS_E_PLUS,
            "f": ADFS_F,
            "f+": ADFS_F_PLUS,
            "g": ADFS_G,
            "g+": ADFS_G_PLUS,
        }
        if geometry.variant is not None:
            adfs_format = by_variant.get(geometry.variant)
            if adfs_format is None:
                raise FilesystemError(f"unknown ADFS format variant {geometry.variant!r}")
        else:
            by_size = {fmt.total_bytes: fmt for fmt in (ADFS_S, ADFS_M, ADFS_L)}
            adfs_format = by_size.get(geometry.image_size)
            if adfs_format is None:
                raise FilesystemError(
                    f"no ADFS floppy format for a {geometry.image_size}-byte image"
                )
        with _ADFSDisc.create_file(filepath, adfs_format, title=title):
            pass
