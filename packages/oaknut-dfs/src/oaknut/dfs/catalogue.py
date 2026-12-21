"""Abstract base class for disk catalogs and related data structures."""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from oaknut.discimage.surface import Surface
from oaknut.file.integrity import assert_no_duplicate_names
from oaknut.filesystem import NameGrammar

#: The directory DFS assumes when a name gives none.
DEFAULT_DIRECTORY = "$"

#: The directories DFS commands (``*SAVE``, ``*DIR``, …) can name.
COMMAND_DIRECTORY_CHARS = "$ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def check_command_directory(directory: str) -> None:
    """Raise unless *directory* is one DFS commands can create: ``$`` or a letter."""
    from oaknut.dfs.exceptions import InvalidDirectoryError

    if len(directory) != 1:
        raise InvalidDirectoryError(f"Directory must be single character, got: '{directory}'")
    if directory.upper() not in COMMAND_DIRECTORY_CHARS:
        raise InvalidDirectoryError(f"Invalid directory '{directory}'. Must be $ or A-Z")


def check_stored_directory(directory: str) -> None:
    """Raise unless a catalogue entry can store *directory* and a path can name it.

    A catalogue entry's directory byte holds any seven-bit character
    (bit 7 is the lock), so discs carry directories DFS commands cannot
    create — the Econet Level 1 utilities disc uses ``&``, probably as
    copy protection. Only ``.`` and ``:``, which a path cannot name as a
    directory, are refused.
    """
    from oaknut.dfs.exceptions import InvalidDirectoryError

    if len(directory) != 1:
        raise InvalidDirectoryError(f"Directory must be single character, got: '{directory}'")
    if ord(directory) > 0x7F or directory in ".:":
        raise InvalidDirectoryError(
            f"Invalid directory {directory!r}: a DFS catalogue entry cannot hold it"
        )


if TYPE_CHECKING:
    from oaknut.dfs.exceptions import DFSValidationError


#: The shared name-storage grammar for the flat-catalogue DFS filesystems
#: (Acorn DFS and Watford DFS both use a seven-byte name field). Liberal:
#: gated by what the field can hold and DFS can read back, not by what its
#: command parser would type. The hard limits come from the DFS 2.24 ROM:
#: seven characters, and a seven-bit field — ``prtnam`` masks bit 7 of
#: each name byte on read (``AND #&7F``), so an eighth bit cannot survive.
#: The field is space-padded, so the wildcard metacharacters ``*`` / ``#``,
#: a non-leading ``!``, and control bytes are all valid name bytes the ROM
#: rejects only at the ``*`` prompt — real discs store them (Guardian's
#: ``GUARD#1`` / ``GUARD#2``). Only the ``.`` / ``:`` separators (oaknut's
#: path syntax) and the eighth bit are refused. See
#: :class:`oaknut.filesystem.NameGrammar`.
DFS_NAME_GRAMMAR = NameGrammar(
    max_length=7,
    forbidden=":.",
    forbidden_reason="the drive (:) and directory (.) separators",
    seven_bit=True,
    allow_control=True,
    case="insensitive",
    codec="acorn",
    notes=(
        "The wildcard characters * and # are stored literally; address "
        "such a file with --no-wildcards rather than by pattern.",
        "A separator (. or :) in a name cannot yet be expressed through the dotted-path syntax.",
        "A new file's directory is $ or a letter, as DFS commands allow. A copy "
        "from another DFS disc keeps any other directory its catalogue holds.",
    ),
)

#: The name comparator for the flat-catalogue DFS filesystems. Every name
#: equality, lookup and ordering routes through it (both catalogue
#: variants share this grammar), so the case policy lives only here.
_name_key = DFS_NAME_GRAMMAR.name_key


def expand_host_address(address: int) -> int:
    """Expand a DFS 18-bit load/exec address to the 32-bit OSFILE value.

    A DFS catalogue stores load and execution addresses as 18-bit values
    (16 bits in the entry plus two high bits packed into the shared "extra"
    byte). When those top two bits are both set the address denotes a host
    I/O-processor address, and DFS returns it through OSFILE with the high
    word set to ``FFFF`` (DFS 2.24 ``.decode``); any other pattern is a
    parasite address in ``&0``–``&2FFFF``, returned as it stands. This is
    not sign extension from bit 17: ``&2xxxx`` stays ``&0002xxxx``.

    ``*EX`` / ``*INFO`` print only the low three bytes, so ``&FFFF1900``
    shows as ``FF1900``; the DFS mount's display width reproduces that. The
    full value is what a 32-bit filing system must store to keep the file
    in the I/O processor, and it round-trips: writing it back masks down to
    the same two high bits.
    """
    if (address & 0x30000) == 0x30000:
        return 0xFFFF0000 | (address & 0xFFFF)
    return address


def read_name_field(field: Sequence[int]) -> tuple[str, int]:
    """The filename in a catalogue entry's seven-byte name field.

    Returns the name, and which of its characters have their top bit set as
    a mask with bit *i* for character *i*. The top bit is no part of the
    name: DFS ignores it when matching and leaves it out when printing.
    Discs set it on a first character to keep a file out of ``*CAT``.
    """
    top_bits = sum(1 << i for i, byte in enumerate(field) if byte & 0x80)
    return bytes(byte & 0x7F for byte in field).decode("acorn").rstrip(), top_bits


@dataclass(frozen=True)
class FileEntry:
    """File entry in a catalog."""

    filename: str  # 7 chars max (without directory)
    directory: str  # Single character (e.g., '$' or 'A')
    locked: bool
    load_address: int  # 18-bit or 32-bit
    exec_address: int
    length: int  # File size in bytes
    start_sector: int  # Where file starts
    #: Which filename characters are stored with their top bit set; see
    #: :func:`read_name_field`.
    name_top_bits: int = 0

    @property
    def name_field(self) -> bytes:
        """The seven bytes that store the filename, top bits included.

        DFS keeps the top bits when it rewrites a catalogue, and so must
        any rewrite here; only giving the file a new name clears them.
        """
        return bytes(
            byte | (0x80 if self.name_top_bits >> i & 1 else 0)
            for i, byte in enumerate(self.filename.ljust(7).encode("acorn"))
        )

    @property
    def path(self) -> str:
        """Return path like $.HELLO"""
        return f"{self.directory}.{self.filename}"

    @property
    def sectors_required(self) -> int:
        """Calculate number of sectors needed for file."""
        return (self.length + 255) // 256


def catalogue_order(files: Iterable[FileEntry]) -> list[FileEntry]:
    """*files* in the order an Acorn DFS catalogue keeps them.

    Descending by start sector, so that DFS can find the free space by
    walking the catalogue, taking the gap between each file's end and the
    start of the entry above. An empty file has a start sector but no
    sectors, so where one starts as another file does it goes below that
    file: above it, it would make the gap after that file negative.
    """
    return sorted(files, key=lambda f: (f.start_sector, f.sectors_required), reverse=True)


def misordered(files: Sequence[FileEntry]) -> tuple[FileEntry, FileEntry] | None:
    """The first entry of *files*, in slot order, that starts before the one below ends.

    Returned with the entry below it, or ``None`` if the catalogue is in
    an order DFS can walk.
    """
    for upper, lower in zip(files, files[1:]):
        upper_end = upper.start_sector + upper.sectors_required
        lower_end = lower.start_sector + lower.sectors_required
        overlap = upper.start_sector < lower_end and lower.start_sector < upper_end
        # Files sharing sectors are a different defect, which order cannot mend.
        if upper.start_sector < lower_end and not overlap:
            return upper, lower
    return None


@dataclass(frozen=True)
class DiscInfo:
    """Disk catalog metadata."""

    title: str
    cycle_number: int
    num_files: int
    total_sectors: int
    boot_option: int


@dataclass(frozen=True)
class Mismatch:
    """Why a surface is not a given catalogue format: the first check it failed.

    The :attr:`reason` names the field and its value in terms a user can
    act on (``"file count byte &0D at &105 is not a multiple of 8"``).
    """

    reason: str


@dataclass(frozen=True)
class ParsedFilename:
    """Validated and parsed filename components."""

    directory: str  # Single character (e.g., '$' or 'A')
    filename: str  # Name part (max 7 chars for Acorn DFS)

    @property
    def path(self) -> str:
        """Return full path like $.HELLO"""
        return f"{self.directory}.{self.filename}"


class Catalogue(ABC):
    """Abstract base class for disk catalogs."""

    # Class constants (must be defined by subclasses)
    CATALOG_START_SECTOR: int
    CATALOG_NUM_SECTORS: int
    CATALOGUE_NAME: str | None = None  # Must be overridden (e.g., "acorn-dfs", "watford-dfs")

    # Registry of catalogue subclasses for format identification
    _registry: dict[str, type["Catalogue"]] = {}

    def __init_subclass__(cls, **kwargs):
        """Register catalogue subclass for format identification."""
        super().__init_subclass__(**kwargs)
        # Subclasses must override CATALOGUE_NAME
        assert cls.CATALOGUE_NAME is not None, (
            f"{cls.__name__} must define CATALOGUE_NAME class attribute"
        )
        Catalogue._registry[cls.CATALOGUE_NAME] = cls

    def __init__(self, surface: Surface):
        """Initialize catalog with surface access."""
        self._surface = surface

    @classmethod
    def identify(cls, surface: Surface) -> Optional[type["Catalogue"]]:
        """
        Identify which catalogue type this surface uses.

        Tries each registered catalogue type's heuristic check to find
        the best match.

        Args:
            surface: The surface to identify

        Returns:
            Catalogue class that matches, or None if no match found
        """
        for catalogue_cls in cls._registry.values():
            if catalogue_cls.matches(surface):
                return catalogue_cls
        return None

    @classmethod
    @abstractmethod
    def initialise(
        cls,
        surface: Surface,
        total_sectors: int,
        title: str = "",
        boot_option: int = 0,
    ) -> None:
        """Initialise catalogue sectors on a blank surface.

        Writes the catalogue structure (headers, metadata, empty file list)
        to the appropriate sectors, producing a valid empty disc.

        Args:
            surface: The surface to initialise (must be writable).
            total_sectors: Total number of sectors on this side of the disc.
            title: Disc title (default empty).
            boot_option: Boot option 0–3 (default 0).
        """
        pass

    @classmethod
    @abstractmethod
    def assess(cls, surface: "Surface") -> list[str] | Mismatch:
        """Identification evidence for *surface*, or why it is not this format.

        This is the **single source of truth** for identification: one pass
        that gates the match, collects the human-readable signals reported
        by ``disc identify``, and — when a check fails — says which, for the
        user told an image is unrecognised. :meth:`match_evidence` and
        :meth:`matches` derive from it, so the decision, its evidence and
        its reason can never drift apart.

        A list is the verified signals (magic bytes, structural checks,
        per-disc details); a :class:`Mismatch` names the first
        disqualifying check.
        """
        raise NotImplementedError

    @classmethod
    def match_evidence(cls, surface: "Surface") -> list[str] | None:
        """Identification evidence for *surface*, or ``None`` if it is not
        this catalogue format. Derived from :meth:`assess`."""
        verdict = cls.assess(surface)
        return None if isinstance(verdict, Mismatch) else verdict

    @classmethod
    def matches(cls, surface: "Surface") -> bool:
        """Whether *surface* uses this catalogue format.

        Derived from :meth:`match_evidence` — there is no separate check.
        """
        return cls.match_evidence(surface) is not None

    @abstractmethod
    def get_disc_info(self) -> DiscInfo:
        """Read disk metadata from catalog."""
        pass

    @abstractmethod
    def list_files(self) -> list[FileEntry]:
        """List all files in catalog."""
        pass

    def find_file(self, filename: str) -> Optional[FileEntry]:
        """Find file by name (per the grammar's case policy)."""
        target = _name_key(filename)
        for entry in self.list_files():
            if _name_key(entry.path) == target:
                return entry
        return None

    def _assert_no_duplicate_entries(self) -> None:
        """Post-condition: no two catalogue entries share a path.

        DFS looks files up by name, so a duplicate makes one copy
        unreachable and corrupts the catalogue. Asserted after a mutating
        operation so a defect surfaces here, at its source, rather than as
        silent corruption (or a mysterious "not found") on real hardware.
        """
        assert_no_duplicate_names(
            [entry.path for entry in self.list_files()],
            where="DFS catalogue",
            key=_name_key,
        )

    def _ordered_files(self, files: list[FileEntry], order: Sequence[str]) -> list[FileEntry]:
        """Return *files* with the *order* paths first, the rest unchanged.

        *order* is a partial list of paths to lay down first, in the given
        order; any file it does not name keeps its current relative position
        after them. Each path is resolved against the catalogue's own naming
        (a bare name takes the default ``$`` directory), so ``"!BOOT"`` and
        ``"$.!BOOT"`` are the same file.

        Raises:
            FileNotFoundError: If *order* names a file not in *files*.
        """
        by_path = {_name_key(f.path): f for f in files}
        head: list[FileEntry] = []
        positioned: set[str] = set()
        for spec in order:
            key = _name_key(self.parse_filename(spec, verbatim=True).path)
            if key not in by_path:
                raise FileNotFoundError(f"File not found: {spec}")
            if key in positioned:
                continue
            positioned.add(key)
            head.append(by_path[key])
        tail = [f for f in files if _name_key(f.path) not in positioned]
        return head + tail

    def add_file_entry(
        self,
        filename: str,
        directory: str,
        load_address: int,
        exec_address: int,
        length: int,
        start_sector: int,
        locked: bool = False,
    ) -> None:
        """Add a new file entry to the catalogue.

        Template method: the format-specific write lives in
        :meth:`_add_file_entry_impl`; this wrapper asserts the
        no-duplicate-entries post-condition afterwards as a backstop.
        """
        self._add_file_entry_impl(
            filename=filename,
            directory=directory,
            load_address=load_address,
            exec_address=exec_address,
            length=length,
            start_sector=start_sector,
            locked=locked,
        )
        self._assert_no_duplicate_entries()

    @abstractmethod
    def _add_file_entry_impl(
        self,
        filename: str,
        directory: str,
        load_address: int,
        exec_address: int,
        length: int,
        start_sector: int,
        locked: bool = False,
    ) -> None:
        """Format-specific catalogue write for :meth:`add_file_entry`."""
        pass

    @abstractmethod
    def remove_file_entry(self, filename: str) -> None:
        """Remove file entry from catalog."""
        pass

    @abstractmethod
    def set_title(self, title: str) -> None:
        """Set disk title (max 12 chars)."""
        pass

    @abstractmethod
    def set_boot_option(self, option: int) -> None:
        """Set boot option (0-3)."""
        pass

    @abstractmethod
    def lock_file(self, filename: str) -> None:
        """Lock file to prevent deletion."""
        pass

    @abstractmethod
    def unlock_file(self, filename: str) -> None:
        """Unlock file."""
        pass

    def rename_file(self, old_name: str, new_name: str) -> None:
        """Rename a file, preserving all metadata and location.

        Template method: the format-specific catalogue write lives in
        :meth:`_rename_file_impl`. This wrapper guards it with a friendly
        precondition — the source must exist and the destination must not
        — so a clash is reported rather than silently producing a
        duplicate, and asserts the no-duplicates post-condition afterwards
        as a backstop.

        Raises:
            FileNotFoundError: If *old_name* does not exist.
            FileExistsError: If *new_name* already names a different file.
        """
        from oaknut.dfs.exceptions import FileExistsError as DFSFileExistsError

        if self.find_file(old_name) is None:
            raise FileNotFoundError(f"File not found: {old_name}")
        old_key = _name_key(self.parse_filename(old_name, verbatim=True).path)
        new_key = _name_key(self.parse_filename(new_name).path)
        if new_key != old_key and self.find_file(new_key) is not None:
            raise DFSFileExistsError(f"'{new_name}' already exists")

        self._rename_file_impl(old_name, new_name)
        self._assert_no_duplicate_entries()

    @abstractmethod
    def _rename_file_impl(self, old_name: str, new_name: str) -> None:
        """Format-specific catalogue write for :meth:`rename_file`."""
        pass

    @abstractmethod
    def set_load_address(self, filename: str, address: int) -> None:
        """Set load address for a file without rewriting its data."""
        pass

    @abstractmethod
    def set_exec_address(self, filename: str, address: int) -> None:
        """Set exec address for a file without rewriting its data."""
        pass

    @abstractmethod
    def parse_filename(self, path: str, *, verbatim: bool = False) -> ParsedFilename:
        """
        Parse and validate filename path.

        Args:
            path: Full path (e.g., "$.HELLO") or bare filename (defaults to $ directory)
            verbatim: The name exists already — it is being looked up, or
                copied from another catalogue — so its directory need only
                be one a catalogue entry can store
                (:func:`check_stored_directory`), not one DFS commands can
                create (:meth:`validate_directory`).

        Returns:
            ParsedFilename with validated components

        Raises:
            ValueError: If path is invalid for this catalogue type
        """
        pass

    @abstractmethod
    def validate_filename(self, filename: str) -> None:
        """
        Validate filename (without directory).

        Args:
            filename: Filename to validate (e.g., "HELLO")

        Raises:
            ValueError: If filename is invalid (too long, bad encoding, etc.)
        """
        pass

    @abstractmethod
    def validate_directory(self, directory: str) -> None:
        """
        Validate directory character.

        Args:
            directory: Directory character to validate (e.g., '$', 'A')

        Raises:
            ValueError: If directory is invalid
        """
        pass

    @classmethod
    @abstractmethod
    def validate_title(cls, title: str) -> None:
        """
        Validate disk title.

        Args:
            title: Title to validate

        Raises:
            ValueError: If title is invalid (too long, bad encoding, etc.)
        """
        pass

    def _default_parse_filename(self, path: str) -> tuple[str, str]:
        """
        Default parsing logic: split on first dot, default to $ directory.

        Subclasses can use this as starting point and then validate.
        """
        if "." in path:
            directory, filename = path.split(".", 1)
            return directory, filename
        return DEFAULT_DIRECTORY, path

    @property
    @abstractmethod
    def max_files(self) -> int:
        """Maximum number of files this catalog can hold."""
        pass

    @abstractmethod
    def validate(self) -> list["DFSValidationError"]:
        """Validate catalogue structure and integrity.

        Checks catalogue-specific constraints — max files, duplicate
        names, overlapping sectors, files exceeding disc bounds, and so
        on — and returns one :class:`oaknut.dfs.exceptions.DFSValidationError`
        per defect detected. An empty list means the catalogue is consistent.
        """
        pass

    @abstractmethod
    def compact(self) -> int:
        """
        Compact catalogue by removing fragmentation.

        Reads file data from sectors, then rewrites files sequentially.
        This consolidates free space at the end. Works at the sector level
        using only the surface abstraction.

        Returns:
            Number of files compacted
        """
        pass
