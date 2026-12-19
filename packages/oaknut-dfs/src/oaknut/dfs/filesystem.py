"""DFS-family filesystems as oaknut.filesystem extensions.

Acorn DFS and Watford DFS are *peer* filesystems that share this
package's flat-catalogue implementation. Each is registered on the
``oaknut.filesystem`` axis (see ``pyproject.toml``); this module adapts
the existing :class:`~oaknut.dfs.DFS` class to the
:class:`~oaknut.filesystem.Filesystem` contract — detection via the
catalogue heuristics, a :class:`~oaknut.filesystem.Mount` over the DFS
API, and the floppy geometry grammar.

Part of Phase B of the filesystem-extensibility refactor: a thin
adapter over the proven class, to be refactored inward later.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from oaknut.dfs.access import ACORN_DFS_ACCESS
from oaknut.dfs.acorn_dfs_catalogue import AcornDFSCatalogue
from oaknut.dfs.catalogue import DEFAULT_DIRECTORY, DFS_NAME_GRAMMAR, Mismatch
from oaknut.dfs.dfs import DFS
from oaknut.dfs.watford_dfs_catalogue import WatfordDFSCatalogue
from oaknut.discimage import BYTES_PER_SECTOR, DiscFormat, DiscImage, SurfaceSpec
from oaknut.file import AcornMeta
from oaknut.filesystem import (
    FLOPPY,
    Confidence,
    Entry,
    Filesystem,
    Geometry,
    GeometryGrammar,
    Identification,
    ImageReader,
    Lens,
    Rejection,
    Volume,
    floppy_geometry,
)
from oaknut.filesystem.exceptions import NoSuchVolumeError, VolumeNotFormattedError
from oaknut.filesystem.wildcards import ACORN_WILDCARDS, AcornWildcards

# An Acorn DFS path may be prefixed with a drive — ``:N.`` (or bare ``:N``).
# The leading colon is what distinguishes a drive from a directory named
# with a digit (``2.FILE`` is directory ``2``; ``:2.FILE`` is drive 2).
_DRIVE_RE = re.compile(r"^:(\d+)(?:\.(.*))?$", re.DOTALL)

# The smallest DFS catalogue — Acorn's — is sectors 0–1, so two sectors
# is the floor for examining one at all. Watford's extended catalogue
# needs sectors 0–3, a minimum its own ``match_evidence`` enforces.
_MIN_SECTORS = 2

# Where side 2 begins in a double-sided image: after side 0's first track.
_SECOND_SIDE_SECTOR = 10

# Named floppy geometry presets the DFS filesystems offer.
_GEOMETRY_PRESETS = {
    "40t-ss": floppy_geometry(tracks=40, sides=1, label="40-track single-sided"),
    "80t-ss": floppy_geometry(tracks=80, sides=1, label="80-track single-sided"),
    "40t-ds": floppy_geometry(tracks=40, sides=2, label="40-track double-sided"),
    "80t-ds": floppy_geometry(tracks=80, sides=2, label="80-track double-sided"),
}


def _flat_surface(reader: ImageReader):
    """A single linear surface over the whole region for catalogue matching.

    DFS catalogue sectors sit at fixed low offsets regardless of the true
    track geometry, so a flat surface lets the catalogue heuristics run
    unchanged.
    """
    sectors = reader.size // BYTES_PER_SECTOR
    if sectors < _MIN_SECTORS:
        return None
    data = reader.read(0, sectors * BYTES_PER_SECTOR)
    buffer = memoryview(bytearray(data))
    spec = SurfaceSpec(
        num_tracks=1,
        sectors_per_track=sectors,
        bytes_per_sector=BYTES_PER_SECTOR,
        track_zero_offset_bytes=0,
        track_stride_bytes=sectors * BYTES_PER_SECTOR,
    )
    return DiscImage(buffer, [spec]).surface(0)


def _declared_total_sectors(surface) -> int:
    """The disc's own declared sector count, from catalogue sector 1.

    DFS records the full disc size in a 10-bit field (sector 1 bytes 6–7),
    shared by the Acorn and Watford layouts. It describes the whole disc
    regardless of how many sectors the image file physically carries — a
    writer that trims the image to the last file's last byte leaves this
    field intact, so it, not the byte length, is the disc's true size.
    """
    sector1 = surface.sector_range(1, 1)
    return ((sector1[6] & 0x03) << 8) | sector1[7]


def _double_sided_geometry(reader: ImageReader, declared_sectors: int) -> Geometry | None:
    """The double-sided geometry of the image in *reader*, or ``None``.

    For an image no longer than one 80-track side, whose length cannot say:
    an 80-track single-sided image is as long as a 40-track double-sided
    one, and either may be trimmed. The tracks of a double-sided image
    alternate between the sides, so side 2's catalogue follows side 0's
    first track. A catalogue there decides it, except where it is the
    start of a disc image stored as a file. A disc with a blank second side
    is told by declaring fewer sectors than the image holds, which a padded
    single-sided image does too; only there does the extension decide.
    """
    single_side = _GEOMETRY_PRESETS["40t-ss"].image_size // BYTES_PER_SECTOR
    tracks = 40 if 0 < declared_sectors <= single_side else 80
    geometry = _GEOMETRY_PRESETS[f"{tracks}t-ds"]
    held_sectors = reader.size // BYTES_PER_SECTOR
    if held_sectors < _SECOND_SIDE_SECTOR + _MIN_SECTORS:
        return None

    data = reader.read(0, geometry.image_size).ljust(geometry.image_size, b"\x00")
    disc = DiscImage(memoryview(bytearray(data)), list(geometry.surface_specs))
    front, back = disc.surface(0), disc.surface(1)
    holds_more_than_declared = declared_sectors > 0 and held_sectors > declared_sectors
    named_double_sided = reader.suffix == ".dsd"

    if AcornDFSCatalogue.matches(back) or WatfordDFSCatalogue.matches(back):
        sector1 = front.sector_range(1, 1)
        file_starts = {
            ((sector1[entry + 6] & 0x03) << 8) | sector1[entry + 7]
            for entry in range(8, 8 + (sector1[5] & 0xF8), 8)
        }
        if _SECOND_SIDE_SECTOR not in file_starts or holds_more_than_declared or named_double_sided:
            return geometry
        return None

    back_is_blank = len(set(back.sector_range(0, back.sectors_per_track))) == 1
    if back_is_blank and holds_more_than_declared and named_double_sided:
        return geometry
    return None


def _propose_geometry(
    size: int, declared_sectors: int = 0
) -> tuple[Geometry | None, tuple[Geometry, ...]]:
    """Best-guess geometry from image size, plus byte-identical alternatives.

    For an image that :func:`_double_sided_geometry` does not show to be
    double-sided. An 80-track single-sided image and a 40-track
    double-sided one are the same length, so the latter is still reported
    as an *ambiguity*.

    *declared_sectors* is the catalogue's own disc size (see
    :func:`_declared_total_sectors`). For a non-canonical image length it
    takes precedence over the physical byte count when it is plausible,
    so an image trimmed to the last file's last byte still presents its
    full declared disc (with the missing tail zero-filled on open).
    """
    if size == _GEOMETRY_PRESETS["40t-ss"].image_size:
        return _GEOMETRY_PRESETS["40t-ss"], ()
    if size == _GEOMETRY_PRESETS["80t-ss"].image_size:
        return _GEOMETRY_PRESETS["80t-ss"], (_GEOMETRY_PRESETS["40t-ds"],)
    if size == _GEOMETRY_PRESETS["80t-ds"].image_size:
        return _GEOMETRY_PRESETS["80t-ds"], ()

    # A non-canonical length is a trimmed image (short of a full disc) or
    # one carrying a sub-sector trailer past a whole disc. Trust the
    # catalogue's declared size when it is plausible — a positive multiple
    # of ten sectors, the same soft test ``match_evidence`` applies. That
    # honours a trimmed image's full declared disc (hicomal.ssd, stardot
    # p492650) and floors a trailer (the Oxford Pascal 40-track disc is
    # 400 whole sectors plus a 128-byte trailer) to the declared 400. When
    # the declared total is implausible (Owlet writes 3), fall back to
    # flooring the physical length to whole sectors as before.
    # No single-sided DFS floppy holds more than 800 sectors, so a longer
    # image is double-sided: an 80-track DSD trimmed short of a full disc
    # (the PanOS 1.40 installation discs stop at 407040 bytes) or carrying a
    # trailer. Each side's catalogue declares only that side's size, so the
    # declared count cannot say this.
    if size // BYTES_PER_SECTOR > _GEOMETRY_PRESETS["80t-ss"].image_size // BYTES_PER_SECTOR:
        return _GEOMETRY_PRESETS["80t-ds"], ()

    if declared_sectors >= 10 and declared_sectors % 10 == 0:
        sectors = declared_sectors
    else:
        sectors = size // BYTES_PER_SECTOR

    # Snap to a canonical single-sided floppy when the count lands on one,
    # so a trimmed disc presents exactly as its full-size sibling would.
    if sectors == _GEOMETRY_PRESETS["40t-ss"].image_size // BYTES_PER_SECTOR:
        return _GEOMETRY_PRESETS["40t-ss"], ()
    if sectors == _GEOMETRY_PRESETS["80t-ss"].image_size // BYTES_PER_SECTOR:
        return _GEOMETRY_PRESETS["80t-ss"], (_GEOMETRY_PRESETS["40t-ds"],)
    if sectors >= _MIN_SECTORS:
        usable = sectors * BYTES_PER_SECTOR
        spec = SurfaceSpec(1, sectors, BYTES_PER_SECTOR, 0, usable)
        return Geometry((spec,), label=f"{sectors} sectors, single-sided"), ()
    return None, ()


class _DFSMount(AcornWildcards):
    """A :class:`~oaknut.filesystem.Mount` over a :class:`DFS` instance.

    Implements the core plus ``AcornMetadata``, ``Titled``, ``Bootable``
    and ``FreeSpace``; DFS
    is flat (a fixed root/letter/file shape), so it does *not* advertise
    ``HierarchicalDirectories``.
    """

    #: How this filing system's access maps to and from the canonical word.
    access_convention = ACORN_DFS_ACCESS

    #: The codec this filing system's names are stored in, for INF name fields.
    name_encoding = DFS_NAME_GRAMMAR.codec

    #: DFS load/exec are 18-bit; MOS ``*INFO`` shows six hex digits.
    address_hex_digits = 6
    #: ...and only six: an I/O-processor address is the OSFILE value
    #: ``&FFFFxxxx``, of which ``*INFO`` prints the low three bytes.
    address_max_hex_digits = 6

    def __init__(self, dfs: DFS):
        self._dfs = dfs

    def close(self) -> None:
        """Release the underlying DFS (and its borrowed buffer). Idempotent."""
        self._dfs.close()

    def __enter__(self) -> "_DFSMount":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def path_root(self) -> str:
        # DFS has a *nameless* virtual root holding the populated
        # directory letters ($, A, B, …) as siblings; $ is just the
        # default one, not the root. So the root path is the empty
        # string — a bare ``ls`` lists the directory letters, and
        # ``:$`` drills into the default directory's files.
        return ""

    def default_directory(self) -> str:
        return DEFAULT_DIRECTORY

    def _navigate(self, path: str):
        return self._dfs.path(path)

    def stat(self, path: str) -> Entry:
        target = self._navigate(path)
        st = target.stat()
        return Entry(name=target.name, is_dir=st.is_directory, length=st.length, path=target.path)

    def join(self, parent: str, name: str) -> str:
        # DFS's root is the nameless catalogue; a file placed there lives
        # in the default $ directory. Qualify it as $.NAME so write and
        # lookup agree (a bare "NAME" writes to $ but doesn't resolve back).
        if parent == "":
            return f"{DEFAULT_DIRECTORY}.{name}"
        return (self._navigate(parent) / name).path

    def iter_entries(self, path: str) -> Iterable[Entry]:
        for child in self._navigate(path).iterdir():
            st = child.stat()
            yield Entry(name=child.name, is_dir=st.is_directory, length=st.length, path=child.path)

    def exists(self, path: str) -> bool:
        return self._navigate(path).exists()

    def read_bytes(self, path: str) -> bytes:
        return self._navigate(path).read_bytes()

    def write_bytes(self, path: str, data: bytes, *, verbatim_name: bool = False) -> None:
        """Write *data* to *path*.

        With *verbatim_name* the name is copied from another DFS catalogue
        and keeps a directory DFS commands cannot create (see
        :meth:`DFSPath.write_bytes`).
        """
        self._navigate(path).write_bytes(data, verbatim_name=verbatim_name)

    def remove(self, path: str, *, force: bool = False) -> None:
        from oaknut.dfs.exceptions import FileLocked

        target = self._navigate(path)
        # DFS directories are letter prefixes with no entry of their own;
        # they vanish once their files are gone, so removing one is a no-op.
        if target.is_dir():
            return
        try:
            target.unlink()
        except FileLocked:
            if not force:
                raise
            target.unlock()
            target.unlink()

    def rename(self, old_path: str, new_path: str) -> None:
        self._navigate(old_path).rename(new_path)

    @property
    def metadata_lens(self) -> Lens:
        # DFS load/exec are always genuine addresses — the filing system
        # has no RISC OS filetype/datestamp encoding.
        return Lens.ADDRESSES

    # -- AcornMetadata --
    def acorn_meta(self, path: str) -> AcornMeta:
        stat = self._navigate(path).stat()
        return AcornMeta(
            load_address=stat.load_address,
            exec_address=stat.exec_address,
            access=int(stat.access),
        )

    def set_acorn_meta(self, path: str, meta: AcornMeta) -> None:
        from oaknut.file import Access

        target = self._navigate(path)
        if meta.load_address is not None:
            target.set_load_address(meta.load_address)
        if meta.exec_address is not None:
            target.set_exec_address(meta.exec_address)
        # DFS records only the lock bit; the convention decides it. No access
        # means leave it alone, as for the addresses.
        if meta.access is None:
            return
        if self.access_convention.from_canonical(Access(meta.access)):
            target.lock()
        else:
            target.unlock()

    # -- Titled / Bootable --
    @property
    def title(self) -> str:
        return self._dfs.title

    def set_title(self, title: str) -> None:
        self._dfs.title = title

    @property
    def boot_option(self):
        return self._dfs.boot_option

    def set_boot_option(self, option) -> None:
        self._dfs.boot_option = option

    # -- FreeSpace --
    def free_bytes(self) -> int:
        return self._dfs.free_sectors * 256

    # -- Sized --
    def size_bytes(self) -> int:
        return self._dfs._catalogued_surface.usable_sectors * 256

    # -- FreeMap --
    def free_map(self):
        from oaknut.filesystem import FreeMapData

        surface = self._dfs._catalogued_surface
        regions = tuple(surface.get_free_map())  # already (start, length) in sectors
        return FreeMapData(free_regions=regions, total_sectors=surface.usable_sectors)

    # -- StatusReporting --
    def status_notes(self) -> tuple[str, ...]:
        """Say when the catalogue's sector count and the image disagree."""
        surface = self._dfs._catalogued_surface
        declared = surface.catalogue.get_disc_info().total_sectors
        held = surface.held_sectors
        if declared > held:
            return (
                f"the catalogue declares {declared} sectors but the image holds {held}; "
                f"sizes are those of the image",
            )
        if declared < held:
            return (
                f"the image holds {held} sectors but the catalogue declares {declared}, "
                f"which DFS uses",
            )
        return ()

    # -- StorageOrdered --
    def storage_key(self, path: str) -> int:
        # DFS lays each file's data in a contiguous run, so its start
        # sector totally orders the files by physical position. The
        # catalogue's own entry order does not (a real DFS lists files
        # highest-sector-first), so a caller wanting on-disc order must
        # sort by this rather than trust enumeration order.
        return self._navigate(path).stat().start_sector

    # -- Compactable --
    def compact(self, *, order=()) -> int:
        return self._dfs.compact(order=order)

    # -- Validatable --
    def validate(self) -> list:
        return self._dfs.validate()


class _BaseDFS(Filesystem):
    """Shared behaviour for the flat-catalogue DFS-family filesystems."""

    wildcard_syntax = ACORN_WILDCARDS
    name_grammar = DFS_NAME_GRAMMAR
    extensions = frozenset({".ssd", ".dsd"})

    #: The concrete catalogue class (subclass responsibility).
    _catalogue: type = AcornDFSCatalogue
    _confidence: Confidence = Confidence.PROBABLE

    def probe(self, reader: ImageReader) -> Identification | Rejection:
        surface = _flat_surface(reader)
        if surface is None:
            return Rejection(
                self.name,
                f"image too small for a DFS catalogue: {reader.size} bytes, "
                f"needs {_MIN_SECTORS * BYTES_PER_SECTOR}",
            )
        # assess() is the single source of truth: a Mismatch says which check
        # failed; otherwise it returns the verified signals to report.
        evidence = self._catalogue.assess(surface)
        if isinstance(evidence, Mismatch):
            return Rejection(self.name, evidence.reason)
        declared_sectors = _declared_total_sectors(surface)
        geometry, ambiguities = _propose_geometry(reader.size, declared_sectors)
        if geometry is not None and len(geometry.surface_specs) == 1:
            double_sided = _double_sided_geometry(reader, declared_sectors)
            if double_sided is not None:
                geometry, ambiguities = double_sided, ()
        return Identification(
            filesystem=self.name,
            confidence=self._confidence,
            evidence=tuple(evidence),
            geometry=geometry,
            ambiguities=ambiguities,
        )

    def open(self, reader: ImageReader, geometry: Geometry, *, surface: int = 0) -> _DFSMount:
        disc_format = DiscFormat(
            surface_specs=list(geometry.surface_specs),
            catalogue_name=self._catalogue.CATALOGUE_NAME,
        )
        # Building over the reader's buffer() means mutations persist to
        # the file when the reader is writable, and run against a private
        # copy when it is not. ``side=surface`` opens the chosen side of a
        # double-sided image in place, so each side is independently
        # writable.
        dfs = DFS.from_buffer(reader.buffer(), disc_format, side=surface)
        # A non-zero surface may have been *implied* from a length-ambiguous
        # image (an 80T-SS read as a 40T-DS); verify it really carries a
        # catalogue rather than presenting garbage, and name the side by its
        # designation, not the internal index.
        if surface != 0 and not self._catalogue.matches(dfs._catalogued_surface._surface):
            designation = self.designation_for(surface, geometry)
            raise VolumeNotFormattedError(
                f"side {designation} is not a valid {self.name} catalogue; "
                f"this image is single-sided"
            )
        return _DFSMount(dfs)

    volume_noun = "side"

    def volumes(self, geometry: Geometry) -> tuple[Volume, ...]:
        # Each surface of a double-sided floppy is an independent DFS
        # volume, designated by its Acorn drive number: side 0 is drive
        # ``:0``, side 1 is drive ``:2``. A single-sided image is one
        # undesignated volume (the base default).
        if len(geometry.surface_specs) >= 2:
            return (Volume(":0", 0), Volume(":2", 1))
        return (Volume("", 0),)

    def split_volume(
        self, inner_path: str, geometry: Geometry, ambiguities: tuple[Geometry, ...] = ()
    ) -> tuple[int, Geometry, str]:
        match = _DRIVE_RE.match(inner_path)
        if match is None:
            # No ``:drive.`` prefix — drive 0, the whole path unchanged.
            return 0, geometry, inner_path
        drive = int(match.group(1))
        residual = match.group(2) or ""
        if drive == 0:
            return 0, geometry, residual
        # Any non-zero drive is the second side (forgiving: :1/:2/:3 alike).
        if len(geometry.surface_specs) >= 2:
            return 1, geometry, residual
        # Single-sided proposed: a non-zero drive may *imply* the
        # double-sided reading of a length-ambiguous image. Promote to a
        # double-sided ambiguity if one exists; else there is no such side.
        for alternative in ambiguities:
            if len(alternative.surface_specs) >= 2:
                return 1, alternative, residual
        designation = self.designation_for(1, floppy_geometry(tracks=80, sides=2))
        raise NoSuchVolumeError(f"this image is single-sided; it has no side {designation}")

    def geometry_grammar(self) -> GeometryGrammar:
        return GeometryGrammar(presets=dict(_GEOMETRY_PRESETS), kinds=(FLOPPY,))

    def default_geometry(self, suffix: str) -> Geometry | None:
        # The conventional 80-track shapes; .ssd single-sided, .dsd double.
        return {
            ".ssd": _GEOMETRY_PRESETS["80t-ss"],
            ".dsd": _GEOMETRY_PRESETS["80t-ds"],
        }.get(suffix.lower())

    def create(
        self, filepath, geometry: Geometry, *, title: str, sidecars: tuple[str, ...] = ("dsc",)
    ) -> None:
        # DFS floppies have no hard-disc geometry sidecar; *sidecars* is ignored.
        disc_format = DiscFormat(
            surface_specs=list(geometry.surface_specs),
            catalogue_name=self._catalogue.CATALOGUE_NAME,
        )
        with DFS.create_file(filepath, disc_format, title=title):
            pass


class AcornDFS(_BaseDFS):
    """Acorn DFS — the standard flat-catalogue BBC floppy format.

    Up to 31 named files, each in one of 27 sibling directories
    ($ and A–Z). Directories are managed automatically: created when the
    first file is added and deleted when the last file is removed.
    """

    _catalogue = AcornDFSCatalogue
    _confidence = Confidence.PROBABLE
    #: The default creator for plain DFS floppies.
    creates = frozenset({".ssd", ".dsd"})
    repairs = (
        "A malformed sector count (reserved bits of &106 set, a total that is "
        "not a positive multiple of ten, or one files run past) is set to the "
        "side's true size.",
    )


class WatfordDFS(_BaseDFS):
    """Watford DFS — the 62-file extended-catalogue BBC floppy format.

    Up to 62 named files, each in one of 27 sibling directories
    ($ and A–Z). Directories are managed automatically: created when the
    first file is added and deleted when the last file is removed.
    """

    _catalogue = WatfordDFSCatalogue
    _confidence = Confidence.STRONG
    priority = 10
