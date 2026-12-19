"""AFS as an oaknut.filesystem extension.

The Acorn Level 3 File Server region is found by the coordinator
*recursing* into the reserved tail an ADFS host exposes: this filesystem
is handed a window over that region, not the whole disc. AFS on-disc
addresses are absolute physical-disc sectors, so the underlying AFS
class is mounted with a ``region_base`` (the window's absolute start =
``start_cylinder * sectors_per_cylinder``) that it subtracts at the
disc-access chokepoints — letting the same class serve both a
whole-disc open (base 0) and this windowed one.

Part of Phase B of the filesystem-extensibility refactor.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from exit_codes import ExitCode
from oaknut.afs.access import AFS_ACCESS
from oaknut.afs.afs import AFS as _AFSRegion
from oaknut.afs.directory import AFS_NAME_GRAMMAR
from oaknut.afs.exceptions import AFSInfoSectorError
from oaknut.afs.info_sector import INFO_SECTOR_SIZE, MAGIC, InfoSector
from oaknut.afs.passwords import PASSWORDS_FILENAME
from oaknut.discimage import BYTES_PER_SECTOR, DiscImage, SurfaceSpec, UnifiedDisc
from oaknut.file import AcornMeta
from oaknut.filesystem import (
    WINCHESTER,
    Aspect,
    Confidence,
    Entry,
    Filesystem,
    FilesystemError,
    Geometry,
    GeometryGrammar,
    Identification,
    ImageReader,
    Rejection,
    VolumeFact,
    describe_bytes,
)
from oaknut.filesystem.wildcards import ACORN_WILDCARDS, AcornWildcards

# The info sector sits at sector 1 of the AFS region (start_cylinder*spc
# + 1). The coordinator hands AFS a window starting at the region base,
# so the info sector is at this fixed offset. Requiring it here means AFS
# matches only a region-aligned window — never the whole disc, where this
# offset holds the ADFS map — so AFS is a tail filesystem, not a top-level one.
_INFO_SECTOR_OFFSET = INFO_SECTOR_SIZE


def _read_info(reader: ImageReader) -> InfoSector | str:
    """The AFS info sector at the region's sector 1, or why it is not AFS."""
    needed = _INFO_SECTOR_OFFSET + INFO_SECTOR_SIZE
    if reader.size < needed:
        return f"image too small for an AFS info sector: {reader.size} bytes, needs {needed}"
    sector = reader.read(_INFO_SECTOR_OFFSET, INFO_SECTOR_SIZE)
    if sector[:4] != MAGIC:
        return (
            f"no AFS0 info sector: sector 1 starts with {describe_bytes(sector[:4])}, "
            f"not {describe_bytes(MAGIC)}"
        )
    try:
        return InfoSector.from_bytes(sector)
    except (AFSInfoSectorError, ValueError) as exc:
        return f"AFS0 info sector in sector 1 is malformed: {exc}"


def _window_disc(reader: ImageReader) -> UnifiedDisc:
    """A UnifiedDisc over the whole region in *reader*, as linear sectors.

    Built over the reader's ``buffer()``, so when the region is a writable
    window onto the host (an AFS tail on a hard disc) AFS's mutations
    reach the file; on a read-only reader it is a private copy.
    """
    sectors = reader.size // BYTES_PER_SECTOR
    # The whole lent buffer, not a slice of it: the spec bounds the disc to
    # whole sectors, and a slice would be a view the reader cannot revoke.
    buffer = reader.buffer()
    spec = SurfaceSpec(
        num_tracks=1,
        sectors_per_track=sectors,
        bytes_per_sector=BYTES_PER_SECTOR,
        track_zero_offset_bytes=0,
        track_stride_bytes=sectors * BYTES_PER_SECTOR,
    )
    return UnifiedDisc(DiscImage(buffer, [spec]))


class _AFSMount(AcornWildcards):
    """A :class:`~oaknut.filesystem.Mount` over an AFS region.

    Implements the core plus ``HierarchicalDirectories``,
    ``AcornMetadata``, ``UserDatabase`` and ``VolumeFacts``.
    """

    #: How this filing system's access maps to and from the canonical word.
    access_convention = AFS_ACCESS

    #: The codec this filing system's names are stored in, for INF name fields.
    name_encoding = AFS_NAME_GRAMMAR.codec

    #: AFS load/exec are full 32-bit fields; display them as eight hex
    #: digits, as RISC OS ``*Info`` does.
    address_hex_digits = 8

    def __init__(self, afs: _AFSRegion, disc: UnifiedDisc | None = None):
        self._afs = afs
        # The window disc the mount built over the reader, which it owns.
        self._disc = disc

    def close(self) -> None:
        """Commit pending writes, then release the window disc's view. Idempotent."""
        try:
            self._afs.close()
        finally:
            if self._disc is not None:
                self._disc.close()

    def __enter__(self) -> "_AFSMount":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def path_root(self) -> str:
        return "$"

    def default_directory(self) -> str:
        return self.path_root()

    def _navigate(self, path: str):
        root = self._afs.root
        stripped = path.strip()
        if stripped in ("", "$"):
            return root
        if stripped.startswith("$."):
            stripped = stripped[2:]
        target = root
        for component in stripped.split("."):
            if component:
                target = target / component
        return target

    def _is_root(self, path: str) -> bool:
        return path.strip() in ("", "$")

    def stat(self, path: str) -> Entry:
        if self._is_root(path):
            return Entry(name="$", is_dir=True, length=0, path="$")
        target = self._navigate(path)
        st = target.stat()
        return Entry(name=st.name, is_dir=st.is_directory, length=st.length, path=target.path)

    def join(self, parent: str, name: str) -> str:
        return (self._navigate(parent) / name).path

    def iter_entries(self, path: str) -> Iterable[Entry]:
        for child in self._navigate(path).iterdir():
            st = child.stat()
            yield Entry(name=st.name, is_dir=st.is_directory, length=st.length, path=child.path)

    def exists(self, path: str) -> bool:
        return self._is_root(path) or self._navigate(path).exists()

    def read_bytes(self, path: str) -> bytes:
        return self._navigate(path).read_bytes()

    def write_bytes(self, path: str, data: bytes) -> None:
        self._navigate(path).write_bytes(data)
        # AFS buffers writes; flush so the mutation reaches the (live)
        # disc buffer immediately, matching the write-through DFS/ADFS
        # mounts. On a writable host window this reaches the file.
        self._afs.flush()

    def remove(self, path: str, *, force: bool = False) -> None:
        from oaknut.afs.exceptions import AFSFileLockedError

        target = self._navigate(path)
        delete = target.rmdir if target.stat().is_directory else target.unlink
        try:
            delete()
        except AFSFileLockedError:
            if not force:
                raise
            target.unlock()
            delete()
        self._afs.flush()

    def rename(self, old_path: str, new_path: str) -> None:
        self._navigate(old_path).rename(new_path)
        self._afs.flush()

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
        if title is not None:
            # Reject before creating anything, so a failed title does not
            # leave an untitled directory behind. AFS directories have none.
            from oaknut.file import TitleNotSupportedError

            raise TitleNotSupportedError("only ADFS directories carry a title")
        # Build the date before creating anything, so an out-of-range
        # datestamp leaves no undated directory behind. None dates the
        # directory today.
        date = self._afs_date(datestamp) if datestamp is not None else None
        self._navigate(path).mkdir(parents=parents, exist_ok=exist_ok, date=date)
        self._afs.flush()

    # -- AcornMetadata --
    def acorn_meta(self, path: str) -> AcornMeta:
        if self._is_root(path):
            return AcornMeta()  # the root has no directory entry to hold any
        stat = self._navigate(path).stat()
        return AcornMeta(
            load_address=stat.load_address,
            exec_address=stat.exec_address,
            access=int(stat.access),
        )

    def set_acorn_meta(self, path: str, meta: AcornMeta) -> None:
        target = self._navigate(path)
        if meta.load_address is not None:
            target.set_load_address(meta.load_address)
        if meta.exec_address is not None:
            target.set_exec_address(meta.exec_address)
        if meta.access is not None:
            target.chmod(int(meta.access))
        self._afs.flush()

    # -- Datestamped --
    #
    # AFS keeps a native per-entry date (separate from its load/exec
    # addresses, which stay real addresses), so it does not implement
    # Filetyped. The native field has calendar-day resolution only.
    @property
    def datestamp_resolution(self) -> timedelta:
        return timedelta(days=1)

    def datestamp(self, path: str) -> datetime | None:
        afs_date = self._navigate(path).stat().date
        if afs_date is None:
            return None
        return datetime(afs_date.date.year, afs_date.date.month, afs_date.date.day)

    def set_datestamp(self, path: str, when: datetime) -> None:
        afs_date = self._afs_date(when)
        self._navigate(path).set_date(afs_date)
        self._afs.flush()

    @staticmethod
    def _afs_date(when: datetime):
        """The :class:`AfsDate` for *when*, raising a clean error out of range."""
        from oaknut.afs.exceptions import AFSError
        from oaknut.afs.types import AfsDate

        try:
            return AfsDate(when.date())  # AFS resolution is the day
        except ValueError as error:
            raise AFSError(str(error), exit_code=ExitCode.OS_FILE) from error

    # -- Titled --
    @property
    def title(self) -> str:
        return self._afs.title

    def set_title(self, title: str) -> None:
        self._afs.title = title
        self._afs.flush()

    # -- FreeSpace --
    def free_bytes(self) -> int:
        return self._afs.free_sectors * 256

    def _region_cylinders(self) -> int:
        """Cylinders the AFS partition occupies (the tail, not the disc)."""
        geom = self._afs.geometry
        return geom.cylinders - self._afs.start_cylinder

    # -- Sized --
    def size_bytes(self) -> int:
        # The AFS tail slice — geometry.total_sectors counts the whole
        # disc, so derive the partition's own span from its cylinders.
        return self._region_cylinders() * self._afs.geometry.sectors_per_cylinder * 256

    # -- PhysicalGeometry --
    def disc_geometry(self):
        from oaknut.filesystem import DiscGeometry

        spc = self._afs.geometry.sectors_per_cylinder
        cylinders = self._region_cylinders()
        return DiscGeometry(
            label=f"{cylinders} cylinders × {spc} sectors/cylinder",
            sectors_per_cylinder=spc,
            total_sectors=cylinders * spc,
        )

    # -- FreeMap --
    def free_map(self):
        from oaknut.filesystem import FreeMapData

        shadow = self._afs._bitmap_shadow()
        geom = self._afs.geometry
        spc = geom.sectors_per_cylinder
        num_cylinders = geom.cylinders - self._afs.start_cylinder

        # Coalesce the per-cylinder bitmaps into partition-relative free
        # runs over a flat [0, num_cylinders*spc) sector space.
        regions: list[tuple[int, int]] = []
        run_start: int | None = None
        index = 0
        for cylinder in range(num_cylinders):
            bitmap = shadow.bitmap_for(cylinder)
            for sector in range(spc):
                if bitmap.is_free(sector):
                    if run_start is None:
                        run_start = index
                elif run_start is not None:
                    regions.append((run_start, index - run_start))
                    run_start = None
                index += 1
        if run_start is not None:
            regions.append((run_start, index - run_start))
        return FreeMapData(free_regions=tuple(regions), total_sectors=num_cylinders * spc)

    # AFS compaction is not implemented, so the mount deliberately does not
    # expose ``compact`` — advertising Compactable it cannot honour would
    # make ``disc compact`` offer the operation and then fail.

    # -- UserDatabase --
    def user_names(self) -> tuple[str, ...]:
        return tuple(record.full_id for record in self._afs.users)

    # -- VolumeFacts --
    def volume_facts(self) -> tuple[VolumeFact, ...]:
        facts = [
            VolumeFact("creation date", self._afs.info_sector.date.date.isoformat(), Aspect.DATES)
        ]
        for record in sorted(self._afs.users.active, key=lambda record: record.full_id):
            user = f"user {record.full_id}"
            facts.append(VolumeFact(user, "present", Aspect.USERS))
            for name, value in (
                ("password", record.password),
                ("quota", str(record.free_space)),
                ("system privilege", "yes" if record.is_system else "no"),
                ("privileges locked", "yes" if record.is_privileges_locked else "no"),
                ("boot option", record.boot_option.name),
            ):
                facts.append(
                    VolumeFact(
                        f"{user} {name}",
                        value,
                        Aspect.USERS,
                        about=user,
                        is_secret=name == "password",
                    )
                )
        return tuple(facts)

    def files_holding_facts(self) -> tuple[str, ...]:
        return (f"{self.path_root()}.{PASSWORDS_FILENAME}",)


class AFS(Filesystem):
    """AFS — the Acorn Level 3 File Server's private on-disc format.

    Recognised by the AFS0 info sector in the tail region of an ADFS
    hard disc, with a redundant second copy one cylinder on. The
    coordinator finds it by recursing into the region ADFS reserves, so
    this filesystem operates on a window of just that region.
    """

    wildcard_syntax = ACORN_WILDCARDS
    name_grammar = AFS_NAME_GRAMMAR
    extensions = frozenset({".dat"})

    def probe(self, reader: ImageReader) -> Identification | Rejection:
        info = _read_info(reader)
        if isinstance(info, str):
            return Rejection(self.name, info)
        spc = info.sectors_per_cylinder
        verified = spc > 0 and reader.read(
            (1 + spc) * INFO_SECTOR_SIZE, INFO_SECTOR_SIZE
        ) == reader.read(_INFO_SECTOR_OFFSET, INFO_SECTOR_SIZE)
        evidence = [f"AFS0 info sector (disc {info.disc_name!r})"]
        evidence.append("redundant copy verified" if verified else "single info-sector copy")
        return Identification(
            filesystem=self.name,
            confidence=Confidence.CERTAIN if verified else Confidence.STRONG,
            evidence=tuple(evidence),
        )

    def open(
        self, reader: ImageReader, geometry: Geometry | None = None, *, surface: int = 0
    ) -> _AFSMount:
        # AFS is a single volume with no per-surface drive; *surface* is
        # accepted for contract uniformity and ignored.
        info = _read_info(reader)
        if isinstance(info, str):
            raise FilesystemError(info)
        spc = info.sectors_per_cylinder
        # On-disc addresses are absolute physical-disc sectors; the window
        # starts at the region base (start_cylinder * spc), which AFS
        # subtracts. The info sector is at region sector 1.
        region_base = info.start_cylinder * spc
        sec1 = region_base + 1
        sec2 = sec1 + spc
        disc = _window_disc(reader)
        return _AFSMount(_AFSRegion(disc, sec1, sec2, region_base=region_base), disc)

    def geometry_grammar(self) -> GeometryGrammar:
        # AFS geometry is dictated by its host, not independently chosen.
        return GeometryGrammar(kinds=(WINCHESTER,))

    def create(
        self, filepath, geometry: Geometry, *, title: str, sidecars: tuple[str, ...] = ("dsc",)
    ) -> None:
        # AFS is not a standalone image — it lives in the tail of an ADFS
        # disc, added with afs-init.
        raise FilesystemError(
            "an AFS partition is created inside an ADFS disc with `disc afs-init`, "
            "not with `disc create`"
        )
