"""ROMFS as an oaknut.filesystem extension.

Adapts the native :class:`~oaknut.romfs.romfs.ROMFS` class to the
:class:`~oaknut.filesystem.Filesystem` contract: identification via the
paged-ROM header and a CRC-validated block chain, a
:class:`~oaknut.filesystem.Mount` over the file list, and a trivial linear
geometry (a ROM is a flat byte range, not a sectored disc).

ROMFS is flat, so the mount does not advertise
:class:`~oaknut.filesystem.HierarchicalDirectories`; it provides the
``AcornMetadata`` (load/exec + the `*RUN`-only copy-protection bit, surfaced
as owner ``E`` without ``R``) and ``Titled`` capabilities. Writes are
supported on
*plain* ROMFS images; a *composite* ROM (one carrying a service handler or
language after the filing system) is read-only, so its trailing code is
never corrupted.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

from oaknut.discimage import BYTES_PER_SECTOR, SurfaceSpec
from oaknut.file import Access, AcornMeta
from oaknut.file.integrity import assert_no_duplicate_names
from oaknut.filesystem import (
    Confidence,
    Entry,
    Filesystem,
    Geometry,
    GeometryGrammar,
    Identification,
    ImageReader,
    InvalidNameError,
    InvalidTitleError,
    NameGrammar,
    Rejection,
)
from oaknut.filesystem.exceptions import ReadOnlyFilesystemError
from oaknut.filesystem.wildcards import ACORN_WILDCARDS, AcornWildcards
from oaknut.romfs.access import ACORN_ROMFS_ACCESS
from oaknut.romfs.block import MAX_NAME_LENGTH
from oaknut.romfs.exceptions import CRCError, NotAROMFSError, ROMFSError, TruncatedROMError
from oaknut.romfs.romfs import MAX_TITLE_LENGTH, ROMFS, ROMFSFile, build_rom_image

#: ROMFS images conventionally use this extension.
_EXTENSIONS = frozenset({".rom"})

#: ROMFS stores CFS-format names: up to ten bytes, GSREAD-parsed, so
#: eight-bit and case-sensitive (the cassette filing system compares
#: names byte-for-byte). The OS 1.20 ROM rejects an eleventh character
#: with a "Bad String" error rather than truncating, so over-length is an
#: error here too. ROMFS is flat — it has no directories — so ``.`` and
#: ``/`` are ordinary name characters, not separators, and nothing but
#: length and codec bounds the name. See
#: :class:`oaknut.filesystem.NameGrammar`.
ROMFS_NAME_GRAMMAR = NameGrammar(
    max_length=MAX_NAME_LENGTH,
    forbidden="",
    seven_bit=False,
    allow_control=True,
    case="sensitive",
    codec="latin-1",
    notes=("Flat namespace: . and / are ordinary name characters, not separators.",),
)

#: The name comparator for this filesystem — ROMFS matches byte-for-byte
#: (its grammar is case-sensitive), so this is identity, but lookups route
#: through it rather than ``==`` so the policy lives in one place.
_name_key = ROMFS_NAME_GRAMMAR.name_key


def _validate_romfs_name(name: str) -> None:
    """Validate *name* against :data:`ROMFS_NAME_GRAMMAR`.

    The grammar raises :class:`~oaknut.filesystem.InvalidNameError`;
    re-raise it as a :class:`ROMFSError`, keeping its exit code, so the
    filesystem's error type is unchanged and a refused name exits with
    ``USAGE``.
    """
    try:
        ROMFS_NAME_GRAMMAR.validate(name)
    except InvalidNameError as exc:
        raise ROMFSError(str(exc), exit_code=exc.exit_code) from exc


def _check_title(title: str) -> str:
    """The title block name for *title*, ``*title*``; raise if it cannot be stored.

    The title is stored as the name of a title block, wrapped in asterisks,
    so the name rules (length, character set, forbidden characters) apply.
    """
    wrapped = f"*{title}*"
    if len(wrapped) > MAX_NAME_LENGTH:
        raise InvalidTitleError(
            f"ROMFS title is too long: {title!r} would not fit in "
            f"{MAX_NAME_LENGTH} characters once wrapped in asterisks"
        )
    try:
        ROMFS_NAME_GRAMMAR.validate(wrapped)
    except InvalidNameError as exc:
        raise InvalidTitleError(f"ROMFS title {title!r} cannot be stored: {exc}") from None
    return wrapped


def _linear_geometry(size: int) -> Geometry:
    """A single linear surface spanning a *size*-byte ROM.

    ROMFS has no real disc geometry; this models the ROM as one flat run of
    256-byte sectors so the framework has a geometry to carry.
    """
    sectors = max(1, size // BYTES_PER_SECTOR)
    spec = SurfaceSpec(
        num_tracks=1,
        sectors_per_track=sectors,
        bytes_per_sector=BYTES_PER_SECTOR,
        track_zero_offset_bytes=0,
        track_stride_bytes=size,
    )
    kib = size // 1024
    return Geometry((spec,), label=f"{kib} KiB ROM" if kib else f"{size}-byte ROM")


#: The largest paged-ROM bank, and so the largest ROMFS image.
_MAX_ROM_SIZE = 16 * 1024

_GEOMETRY_PRESETS = {
    "8k": _linear_geometry(8 * 1024),
    "16k": _linear_geometry(16 * 1024),
}


def _block_range(first: int, count: int) -> str:
    last = first + count - 1
    return f"block {first}" if count == 1 else f"blocks {first}–{last}"


def _span_descriptions(romfs: ROMFS) -> list[str]:
    """How *romfs* shares files with its neighbours in a multi-ROM set."""
    descriptions = []
    leading = romfs.leading_fragment
    if leading is not None:
        blocks = _block_range(leading.first_block_number, leading.block_count)
        description = f"{leading.name} continues from the previous ROM, with {blocks} here"
        if not leading.ends_file:
            description += " and on into the next ROM"
        descriptions.append(description)
    trailing = romfs.trailing_fragment
    if trailing is not None:
        blocks = _block_range(trailing.first_block_number, trailing.block_count)
        descriptions.append(f"{trailing.name} continues in the next ROM, with {blocks} here")
    return descriptions


class _ROMFSMount(AcornWildcards):
    """A :class:`~oaknut.filesystem.Mount` over a :class:`ROMFS` instance.

    Implements the flat core plus ``AcornMetadata`` and ``Titled``. The
    ``*…*`` title block is surfaced through :attr:`title`, not listed as a
    file. Mutating operations rebuild the whole ROM and write it back
    through the reader; they refuse a composite or read-only image.
    """

    #: How this filing system's access maps to and from the canonical word.
    access_convention = ACORN_ROMFS_ACCESS

    #: The codec this filing system's names are stored in, for INF name fields.
    name_encoding = ROMFS_NAME_GRAMMAR.codec

    def __init__(self, romfs: ROMFS, reader: ImageReader):
        self._romfs = romfs
        self._reader = reader

    # -- helpers --
    def _data_files(self) -> tuple[ROMFSFile, ...]:
        return self._romfs.data_files

    def _find(self, path: str) -> ROMFSFile | None:
        target = _name_key(path)
        for f in self._data_files():
            if _name_key(f.name) == target:
                return f
        return None

    def _entry(self, file: ROMFSFile) -> Entry:
        return Entry(name=file.name, is_dir=False, length=file.length, path=file.name)

    def _require_writable(self) -> None:
        if not self._romfs.is_complete:
            raise ReadOnlyFilesystemError(
                "this ROM has no end marker — it is a truncated or damaged "
                "image; ROMFS writes are refused"
            )
        if self._romfs.is_set_member:
            raise ReadOnlyFilesystemError(
                "this ROM shares a file with another ROM of a multi-ROM set: "
                f"{'; '.join(_span_descriptions(self._romfs))}. ROMFS writes are "
                "refused, since rewriting it would break that file"
            )
        if not self._romfs.is_plain:
            raise ReadOnlyFilesystemError(
                "this ROM carries code after the filing system (e.g. a *HELP "
                "handler or a language); ROMFS writes are refused to avoid "
                "corrupting it"
            )
        if not self._reader.writable:
            raise ReadOnlyFilesystemError("the image was opened read-only")

    def _commit(self, files: tuple[ROMFSFile, ...]) -> None:
        self._require_writable()
        # Post-condition backstop: every mutation funnels through here, so a
        # duplicate name in the rebuilt file list is corruption caught at
        # source rather than written to the ROM.
        assert_no_duplicate_names(
            [f.name for f in files], where="ROMFS", key=ROMFS_NAME_GRAMMAR.name_key
        )
        rebuilt = self._romfs.with_files(files)
        image = rebuilt.to_bytes()  # may raise ROMFullError before any write
        self._reader.write(0, image)
        self._romfs = rebuilt

    # -- core Mount --
    def path_root(self) -> str:
        # ROMFS is flat: a nameless root holding the files as siblings.
        return ""

    def default_directory(self) -> str:
        return ""

    def stat(self, path: str) -> Entry:
        if path == "":
            return Entry(name="", is_dir=True, length=0, path="")
        file = self._find(path)
        if file is None:
            raise ROMFSError(f"no file named {path!r}")
        return self._entry(file)

    def join(self, parent: str, name: str) -> str:
        return name

    def iter_entries(self, path: str) -> Iterable[Entry]:
        if path != "":
            raise ROMFSError(f"ROMFS is flat; {path!r} is not a directory")
        return [self._entry(f) for f in self._data_files()]

    def exists(self, path: str) -> bool:
        return path == "" or self._find(path) is not None

    def read_bytes(self, path: str) -> bytes:
        file = self._find(path)
        if file is None:
            raise ROMFSError(f"no file named {path!r}")
        return file.data

    def write_bytes(self, path: str, data: bytes) -> None:
        _validate_romfs_name(path)
        existing = self._find(path)
        if existing is not None:
            replacement = ROMFSFile(
                path, existing.load_address, existing.exec_address, existing.run_only, bytes(data)
            )
            files = tuple(replacement if f is existing else f for f in self._romfs.files)
        else:
            files = self._romfs.files + (ROMFSFile(path, 0, 0, False, bytes(data)),)
        self._commit(files)

    def remove(self, path: str, *, force: bool = False) -> None:
        file = self._find(path)
        if file is None:
            raise ROMFSError(f"no file named {path!r}")
        # No lock gate: a ROMFS file's protection bit is *RUN-only copy
        # protection, not a delete-lock, and ROMFS has no delete-protection
        # concept at all (the medium is rebuilt wholesale). *force* is accepted
        # for the Mount contract but has nothing to override.
        self._commit(tuple(f for f in self._romfs.files if f is not file))

    def rename(self, old_path: str, new_path: str) -> None:
        file = self._find(old_path)
        if file is None:
            raise ROMFSError(f"no file named {old_path!r}")
        _validate_romfs_name(new_path)
        clash = self._find(new_path)
        if clash is not None and clash is not file:
            raise ROMFSError(f"a file named {new_path!r} already exists")
        # Only the name changes; keep every other field (including the
        # preserved flag bits) so an otherwise-untouched file stays byte-exact.
        renamed = replace(file, name=new_path)
        self._commit(tuple(renamed if f is file else f for f in self._romfs.files))

    # -- StorageOrdered --
    def storage_key(self, path: str) -> int:
        # ROMFS stores its files sequentially in the ROM (a CFS block
        # stream), so a file's position in that stream is its storage
        # order — also the order *LOAD/*RUN reads them, there being no
        # seeks on a ROM.
        target = _name_key(path)
        for index, file in enumerate(self._data_files()):
            if _name_key(file.name) == target:
                return index
        raise ROMFSError(f"no file named {path!r}")

    # -- AcornMetadata --
    def acorn_meta(self, path: str) -> AcornMeta:
        file = self._find(path)
        if file is None:
            raise ROMFSError(f"no file named {path!r}")
        access = self.access_convention.to_canonical(file.run_only)
        return AcornMeta(
            load_address=file.load_address, exec_address=file.exec_address, access=int(access)
        )

    def set_acorn_meta(self, path: str, meta: AcornMeta) -> None:
        file = self._find(path)
        if file is None:
            raise ROMFSError(f"no file named {path!r}")
        load = file.load_address if meta.load_address is None else meta.load_address
        execa = file.exec_address if meta.exec_address is None else meta.exec_address
        # The run-only (copy-protection) bit is its own access axis — owner E
        # without R — NOT the disc filing systems' delete-lock Access.L. So a
        # ROMFS→ROMFS copy preserves it, while a locked DFS/ADFS file imported
        # here does not become *RUN-only (which would otherwise make it
        # unloadable: *EXEC / CHAIN would fail with "Locked").
        run_only = (
            file.run_only
            if meta.access is None
            else self.access_convention.from_canonical(Access(meta.access))
        )
        updated = replace(file, load_address=load, exec_address=execa, run_only=run_only)
        self._commit(tuple(updated if f is file else f for f in self._romfs.files))

    # -- StatusReporting --
    def status_notes(self) -> tuple[str, ...]:
        if not self._romfs.is_complete:
            return ("incomplete — no end marker; truncated or damaged (read-only)",)
        if self._romfs.is_set_member:
            return tuple(
                f"multi-ROM set member — {description} (read-only)"
                for description in _span_descriptions(self._romfs)
            )
        if not self._romfs.is_plain:
            return ("composite — carries code after the filing system (read-only)",)
        return ()

    # -- Titled --
    @property
    def title(self) -> str:
        return self._romfs.title

    def set_title(self, title: str) -> None:
        wrapped = _check_title(title)
        title_block = ROMFSFile(wrapped, 0, 0, True, b"")
        files = self._romfs.files
        if self._romfs.title_block is not None:
            files = (title_block,) + files[1:]
        else:
            files = (title_block,) + files
        self._commit(files)


class AcornROMFS(Filesystem):
    """Acorn ROM Filing System — the cassette filing system on a paged ROM.

    The filing system used by BBC Micro and Acorn Electron sideways ROMs and
    cartridges. Files are stored in Cassette Filing System block format with
    Acorn load/exec addresses and a lock bit; the medium is read-only ROM,
    so the filing system is flat (no directories). Up to a 16 KiB image.
    """

    wildcard_syntax = ACORN_WILDCARDS
    name_grammar = ROMFS_NAME_GRAMMAR
    extensions = _EXTENSIONS
    #: ROMFS is the default creator for `.rom` images.
    creates = _EXTENSIONS

    def __init__(self, name: str = "acorn-romfs", **kwargs):
        super().__init__(name=name, **kwargs)

    def probe(self, reader: ImageReader) -> Identification | Rejection:
        # A paged-ROM bank is at most 16 KiB. A larger image is a disc or
        # some other medium, in which a chance &2A sync with a valid header
        # CRC is all but certain to turn up (#94).
        if reader.size > _MAX_ROM_SIZE:
            return Rejection(
                self.name,
                f"image is {reader.size} bytes; a paged ROM is at most 16 KiB",
            )
        try:
            romfs = ROMFS.from_bytes(reader.read(0, reader.size))
        except (NotAROMFSError, CRCError, TruncatedROMError) as exc:
            return Rejection(self.name, str(exc))

        data_files = romfs.data_files
        evidence = [
            f"ROM type &{romfs.rom_type:02X}"
            + (" (service entry)" if romfs.has_service_entry else ""),
            f"copyright {romfs.copyright!r}",
            f"{len(data_files)} file(s), all block CRCs valid",
        ]
        if romfs.title:
            evidence.append(f"title {romfs.title!r}")
        # A CRC-validated block chain plus an Acorn (C) copyright string is a
        # strong, integrity-checked match; without the copyright it is merely
        # a well-formed chain. An image with no end marker is incomplete —
        # truncated or damaged — so it is demoted and flagged: it is
        # identified and read, but never written. A member of a multi-ROM set
        # sharing a file with a neighbour is well-formed, so it keeps its
        # confidence; the evidence names the shared file.
        has_copyright = romfs.copyright.startswith("(C)")
        confident = romfs.has_service_entry and has_copyright
        if not has_copyright:
            # The MOS ignores a sideways ROM without its (C) marker, so a
            # ROM lacking one could never have been mounted as ROMFS.
            evidence.append("no (C) copyright marker, which the MOS requires")
        if not romfs.is_complete:
            evidence.append("no end marker — incomplete (truncated or damaged); read-only")
        for description in _span_descriptions(romfs):
            evidence.append(f"{description}; read-only")
        if not has_copyright:
            confidence = Confidence.POSSIBLE
        elif confident and romfs.is_complete:
            confidence = Confidence.STRONG
        else:
            confidence = Confidence.PROBABLE
        return Identification(
            filesystem=self.name,
            confidence=confidence,
            evidence=tuple(evidence),
            geometry=_linear_geometry(reader.size),
        )

    def open(self, reader: ImageReader, geometry: Geometry, *, surface: int = 0) -> _ROMFSMount:
        romfs = ROMFS.from_bytes(reader.read(0, reader.size))
        return _ROMFSMount(romfs, reader)

    def geometry_grammar(self) -> GeometryGrammar:
        return GeometryGrammar(presets=dict(_GEOMETRY_PRESETS), kinds=())

    def default_geometry(self, suffix: str) -> Geometry | None:
        # A paged ROM is conventionally 16 KiB; 8 KiB is offered as a preset.
        return _GEOMETRY_PRESETS["16k"] if suffix.lower() == ".rom" else None

    def create(
        self, filepath, geometry: Geometry, *, title: str, sidecars: tuple[str, ...] = ("dsc",)
    ) -> None:
        # ROMFS images have no hard-disc geometry sidecar; *sidecars* is ignored.
        # The title block is stored as `*title*`, so it is capped shorter than
        # a full CFS name. A given title must fit; one derived from the file's
        # stem is truncated to fit.
        if title:
            _check_title(title)
            name = title
        else:
            name = filepath.stem[:MAX_TITLE_LENGTH] or "ROMFS"
        image = build_rom_image(title=name, size=geometry.image_size)
        filepath.write_bytes(image)
