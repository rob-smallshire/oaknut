"""ZIP archives as an oaknut.filesystem extension.

A ZIP is a *container* — it may hold Acorn files with RISC OS metadata —
rather than an Acorn disc, so it has no geometry. But it *is* a hierarchy
of files carrying load/exec/access/filetype, so the mount presents one,
as RISC OS does: ``disc ls`` / ``tree`` / ``cat`` / ``get`` work, and the
Acorn metadata recovered from SparkFS extras, ``.inf`` sidecars, and
filename encoding surfaces through the
:class:`~oaknut.filesystem.AcornMetadata`,
:class:`~oaknut.filesystem.Filetyped` and
:class:`~oaknut.filesystem.Datestamped` capabilities. Because those files
are RISC OS types, the mount declares the ``type-date``
:class:`~oaknut.filesystem.Lens`, so an unqualified listing decodes the
filetype rather than showing the raw filetyped load address.

Opened over a writable reader, the mount can also be written: ``disc
create``, ``put``, ``cp``, ``gather``, ``import``, ``mkdir``, ``mv`` and
``rm`` all work on it. An archive cannot be edited in place, so the mount
keeps its edits in memory and hands back a whole new archive
(:class:`~oaknut.filesystem.RewritesImage`), written as RISC OS writes
one: each member carries the SparkFS ``ARC0`` extra field, the host
system is RISC OS, and names swap ``.`` and ``/``. Members that were
already in the archive are rewritten in the same form, so ``.inf``
sidecars and ``,xxx`` suffixes become extra fields.

Member enumeration and metadata resolution are
:func:`oaknut.zip.api.resolved_entries`; the mount adds the directory
tree that a ZIP's flat namespace implies.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import NoReturn

from oaknut.file import AcornMeta, TitleNotSupportedError
from oaknut.file.datestamp import decode_datestamp, encode_datestamp, is_datestamped
from oaknut.filesystem import (
    Confidence,
    Entry,
    Filesystem,
    FilesystemError,
    Geometry,
    GeometryGrammar,
    Identification,
    ImageReader,
    InvalidNameError,
    Lens,
    NameGrammar,
    ReadOnlyFilesystemError,
    Rejection,
    describe_bytes,
)
from oaknut.filesystem.wildcards import ACORN_WILDCARDS, AcornWildcards

from .api import resolved_entries
from .archive import open_archive
from .parsing import build_sparkfs_extra

#: A member's access when it records none: WR/WR (J.G. Harston).
_DEFAULT_ACCESS = 0x33

#: A new file's access, as RISC OS gives one: WR/R.
_NEW_FILE_ACCESS = 0x13

#: A new directory's access, as the RISC OS ZIP tools record one.
_NEW_DIRECTORY_ACCESS = 0x03

#: The RISC OS filetype a new file or directory is stamped with: Data.
_DATA_FILETYPE = 0xFFD

#: The ZIP "version made by" host system for Acorn RISC OS.
_RISC_OS_HOST_SYSTEM = 13

#: The MS-DOS directory attribute, set on a directory member.
_MSDOS_DIRECTORY = 0x10

#: The earliest instant a ZIP header's MS-DOS timestamp can hold.
_EARLIEST_ZIP_TIME = datetime(1980, 1, 1)

#: The access bit that locks a file against deletion.
_LOCKED = 0x08

_SIGNATURES = {
    b"PK\x03\x04": "local file header",
    b"PK\x05\x06": "empty archive",
    b"PK\x07\x08": "spanned archive",
}


def _read_only(action: str) -> NoReturn:
    """Refuse a mutating operation on a mount opened read-only.

    Raises :class:`~oaknut.filesystem.ReadOnlyFilesystemError` (not a bare
    ``NotImplementedError``) so the CLI boundary reports a clear message
    and a "not permitted" exit code rather than a traceback.
    """
    raise ReadOnlyFilesystemError(f"cannot {action}: the ZIP archive was opened read-only")


def _swap_separators(name: str) -> str:
    """Swap ``.`` and ``/`` in one name component.

    A ZIP member path separates directories with ``/`` and may hold ``.``
    within a name (``readme.txt``); a RISC OS path separates with ``.`` and
    writes a host ``.`` as ``/`` (``readme/txt``). SparkFS and RISC OS
    Info-ZIP translate each name this way, in both directions.
    """
    return name.translate(_SEPARATOR_SWAP)


_SEPARATOR_SWAP = str.maketrans("./", "/.")


def _stamped(when: datetime, filetype: int = _DATA_FILETYPE) -> tuple[int, int]:
    """The load/exec pair of a *filetype* file stamped at *when*."""
    date_high, exec_word = encode_datestamp(when)
    return 0xFFF00000 | (filetype << 8) | date_high, exec_word


def _zip_time(when: datetime) -> tuple[int, int, int, int, int, int]:
    """*when* as a ZIP header timestamp, clamped to the earliest it can hold."""
    when = max(when, _EARLIEST_ZIP_TIME)
    return (when.year, when.month, when.day, when.hour, when.minute, when.second)


@dataclass(eq=False)
class _Node:
    """A file or directory of the archive, as the mount presents it.

    A file read from the archive keeps its *member* name and reads its
    bytes from there; *data*, once set, replaces them. *meta* is the
    Acorn metadata recovered for it, or ``None`` when it carries none.
    *date_time* is its ZIP header timestamp.
    """

    name: str
    is_dir: bool
    parent: _Node | None = None
    member: str | None = None
    data: bytes | None = None
    length: int = 0
    meta: AcornMeta | None = None
    date_time: tuple[int, int, int, int, int, int] | None = None
    children: dict[str, _Node] = field(default_factory=dict)

    @property
    def path(self) -> str:
        if self.parent is None:
            return ""
        if self.parent.parent is None:
            return self.name
        return f"{self.parent.path}.{self.name}"

    @property
    def member_name(self) -> str:
        """The ZIP member name this node is written under."""
        names = []
        node = self
        while node.parent is not None:
            names.append(_swap_separators(node.name))
            node = node.parent
        name = "/".join(reversed(names))
        return f"{name}/" if self.is_dir else name

    def child(self, name: str) -> _Node | None:
        """The child called *name*, matched as RISC OS does: exactly, else
        ignoring case."""
        found = self.children.get(name)
        if found is not None:
            return found
        folded = name.casefold()
        for candidate_name, candidate in self.children.items():
            if candidate_name.casefold() == folded:
                return candidate
        return None

    def detach(self) -> None:
        """Remove this node from its parent directory."""
        for key, candidate in list(self.parent.children.items()):
            if candidate is self:
                del self.parent.children[key]
                return

    def walk(self) -> Iterator[_Node]:
        """This node's descendants, each directory before its contents."""
        for child in self.children.values():
            yield child
            if child.is_dir:
                yield from child.walk()

    def entry(self) -> Entry:
        return Entry(name=self.name, is_dir=self.is_dir, length=self.length, path=self.path)


@dataclass(frozen=True)
class _ZipNameGrammar(NameGrammar):
    """The ZIP name rules, with one more: a leaf is not all slashes.

    Each slash is stored as a ``.`` (the RISC OS swap), so such a leaf
    would become a ``.`` or ``..`` member path component.
    """

    def validate(self, name: str) -> None:
        super().validate(name)
        if not name.strip("/"):
            raise InvalidNameError(
                f"Filename {name!r} would be stored as {_swap_separators(name)!r}, "
                "a path that leaves the directory it is unpacked into"
            )


#: What a leaf written into a ZIP may hold. The archive is meant for RISC
#: OS, and must unpack inside the directory it is unpacked into, wherever
#: that is: so no path separator of oaknut, RISC OS or Windows, none of the
#: RISC OS path characters (``^`` alone is the parent directory), no
#: control characters, and no leaf of slashes (see :class:`_ZipNameGrammar`).
#: Names already in an archive are read whatever they hold.
ZIP_NAME_GRAMMAR = _ZipNameGrammar(
    max_length=255,
    forbidden=".:\\$&@^%",
    forbidden_reason=("the path separators . : and \\, and the RISC OS path characters $ & @ ^ %"),
    seven_bit=False,
    allow_control=False,
    case="insensitive",
    codec=None,
    notes=(
        "A leaf made only of slashes is refused: each / is stored as . in the "
        "member path, so it would name the directory itself or its parent.",
        "Names already in an archive are read whatever they hold; an archive "
        "holding a member path that leaves its directory (an absolute path, "
        "or one with a . or .. component or a backslash) is not written back.",
    ),
)


def _unsafe_member_name(member_name: str) -> bool:
    """Whether *member_name* could unpack outside its target directory."""
    if member_name.startswith("/") or "\\" in member_name:
        return True
    return any(not part.strip(".") for part in member_name.rstrip("/").split("/"))


class _ZipMount(AcornWildcards):
    """A :class:`~oaknut.filesystem.Mount` over a ZIP archive, seen as RISC OS sees it.

    Paths are RISC OS paths, as RISC OS presents those inside an image
    file: the archive itself is the top-level directory, with no root name
    of its own (the root path is empty, and member paths are relative),
    ``.`` between directories, and a member's ``.`` shown as ``/``
    (``Docs/ReadMe.txt`` is ``Docs.ReadMe/txt``). A ``$`` is an ordinary
    name. A filename-encoded suffix such as ``,ff9`` is stripped from the
    name it addresses, and names match ignoring case. The flat ZIP namespace is presented as a
    directory tree, synthesising directories the archive does not store
    explicitly.

    When *writable*, edits are kept in memory and
    :meth:`rewritten_image` hands back the whole new archive.
    """

    #: RISC OS files carry full 32-bit load/exec; display them as eight
    #: hex digits, as RISC OS ``*Info`` does.
    address_hex_digits = 8

    def __init__(self, archive: zipfile.ZipFile, *, writable: bool = False):
        self._archive = archive
        self._writable = writable
        self._changed = False
        self._root = _Node(name="", is_dir=True)
        self._build()

    def _build(self) -> None:
        for resolved in resolved_entries(self._archive):
            components = [_swap_separators(part) for part in resolved.name.split("/") if part]
            if not components:
                continue
            date_time = self._archive.getinfo(resolved.member).date_time
            parent = self._directory_chain(components[:-1])
            if resolved.is_dir:
                directory = self._directory_chain(components)
                directory.date_time = date_time
                if resolved.meta is not None:
                    directory.meta = resolved.meta
                continue
            name = components[-1]
            meta = resolved.meta
            if meta is not None and not meta.has_metadata:
                meta = None
            parent.children[name] = _Node(
                name=name,
                is_dir=False,
                parent=parent,
                member=resolved.member,
                length=resolved.file_size,
                meta=meta,
                date_time=date_time,
            )

    def _directory_chain(self, components: list[str]) -> _Node:
        """The directory at *components*, creating any that are missing."""
        node = self._root
        for name in components:
            found = node.child(name)
            if found is None or not found.is_dir:
                found = _Node(name=name, is_dir=True, parent=node)
                node.children[name] = found
            node = found
        return node

    @staticmethod
    def _components(path: str) -> list[str]:
        """Split a RISC OS *path*, relative to the archive, into its names."""
        if not path:
            return []
        return path.split(".")

    def _find(self, path: str) -> _Node | None:
        node = self._root
        for name in self._components(path):
            if not node.is_dir:
                return None
            node = node.child(name)
            if node is None:
                return None
        return node

    def _node(self, path: str) -> _Node:
        node = self._find(path)
        if node is None:
            raise FileNotFoundError(path)
        return node

    def _parent_and_name(self, path: str) -> tuple[_Node, str]:
        """The existing directory *path* lies in, and its last name."""
        components = self._components(path)
        if not components:
            raise InvalidNameError(f"{path!r} names the root, not an object in it")
        name = components[-1]
        if not name:
            raise InvalidNameError(f"{path!r} has an empty name")
        parent = self._root
        for component in components[:-1]:
            found = parent.child(component) if parent.is_dir else None
            if found is None or not found.is_dir:
                raise FilesystemError(f"no directory to hold {path!r}")
            parent = found
        return parent, name

    def _mutating(self, action: str) -> None:
        """Refuse *action* on a read-only mount, else note the archive changed."""
        if not self._writable:
            _read_only(action)
        self._changed = True

    # -- Mount --

    def path_root(self) -> str:
        return ""

    def default_directory(self) -> str:
        return ""

    def stat(self, path: str) -> Entry:
        return self._node(path).entry()

    def join(self, parent: str, name: str) -> str:
        if not parent:
            return name
        return f"{parent}.{name}"

    def iter_entries(self, path: str) -> Iterable[Entry]:
        node = self._find(path)
        if node is None or not node.is_dir:
            return ()
        return tuple(child.entry() for child in node.children.values())

    def exists(self, path: str) -> bool:
        return self._find(path) is not None

    def read_bytes(self, path: str) -> bytes:
        node = self._node(path)
        if node.is_dir:
            raise IsADirectoryError(path)
        return self._data(node)

    def _data(self, node: _Node) -> bytes:
        if node.data is not None:
            return node.data
        return self._archive.read(node.member)

    def write_bytes(self, path: str, data: bytes) -> None:
        self._mutating("write files")
        parent, name = self._parent_and_name(path)
        node = parent.child(name)
        if node is None:
            ZIP_NAME_GRAMMAR.validate(name)
            load_address, exec_address = _stamped(datetime.now())
            node = _Node(
                name=name,
                is_dir=False,
                parent=parent,
                meta=AcornMeta(
                    load_address=load_address,
                    exec_address=exec_address,
                    access=_NEW_FILE_ACCESS,
                ),
            )
            parent.children[name] = node
        elif node.is_dir:
            raise IsADirectoryError(path)
        node.data = bytes(data)
        node.length = len(node.data)

    def remove(self, path: str, *, force: bool = False) -> None:
        self._mutating("remove files")
        node = self._node(path)
        if node.parent is None:
            raise FilesystemError("cannot remove the root directory")
        if node.is_dir and node.children:
            raise FilesystemError(f"directory {node.path!r} is not empty")
        if not force and (self.acorn_meta(node.path).access or 0) & _LOCKED:
            raise FilesystemError(f"{node.path!r} is locked")
        node.detach()

    def rename(self, old_path: str, new_path: str) -> None:
        self._mutating("rename files")
        node = self._node(old_path)
        if node.parent is None:
            raise FilesystemError("cannot rename the root directory")
        parent, name = self._parent_and_name(new_path)
        ZIP_NAME_GRAMMAR.validate(name)
        existing = parent.child(name)
        if existing is not None and existing is not node:
            raise FilesystemError(f"{existing.path!r} already exists")
        ancestor = parent
        while ancestor is not None:
            if ancestor is node:
                raise FilesystemError(f"cannot move {node.path!r} inside itself")
            ancestor = ancestor.parent
        node.detach()
        node.name = name
        node.parent = parent
        parent.children[name] = node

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
            raise TitleNotSupportedError("a directory in a ZIP archive carries no title")
        self._mutating("make directories")
        when = datestamp if datestamp is not None else datetime.now()
        node = self._root
        components = self._components(path)
        if not components:
            if exist_ok:
                return
            raise FilesystemError("the root directory already exists")
        for index, name in enumerate(components):
            if not name:
                raise InvalidNameError(f"{path!r} has an empty name")
            last = index == len(components) - 1
            found = node.child(name)
            if found is not None:
                if not found.is_dir:
                    raise FilesystemError(f"{found.path!r} is a file, not a directory")
                if last and not exist_ok:
                    raise FilesystemError(f"{found.path!r} already exists")
                node = found
                continue
            if not last and not parents:
                raise FilesystemError(f"no directory to hold {path!r}")
            ZIP_NAME_GRAMMAR.validate(name)
            load_address, exec_address = _stamped(when)
            found = _Node(
                name=name,
                is_dir=True,
                parent=node,
                meta=AcornMeta(
                    load_address=load_address,
                    exec_address=exec_address,
                    access=_NEW_DIRECTORY_ACCESS,
                ),
            )
            node.children[name] = found
            node = found

    # -- AcornMetadata --

    def acorn_meta(self, path: str) -> AcornMeta:
        # J.G. Harston's ZIP rules (mdfs.net Docs/Comp/BBC/Filing/Metadata):
        # a member without an access byte has &33 (WR/WR), and one without
        # an exec address executes at its load address.
        meta = self._node(path).meta
        if meta is None:
            return AcornMeta(access=_DEFAULT_ACCESS)
        updates = {}
        if meta.access is None:
            updates["access"] = _DEFAULT_ACCESS
        if meta.exec_address is None and meta.load_address is not None:
            updates["exec_address"] = meta.load_address
        return replace(meta, **updates) if updates else meta

    def set_acorn_meta(self, path: str, meta: AcornMeta) -> None:
        self._mutating("change metadata")
        node = self._node(path)
        current = self.acorn_meta(path)
        node.meta = AcornMeta(
            load_address=meta.load_address
            if meta.load_address is not None
            else current.load_address or 0,
            exec_address=meta.exec_address
            if meta.exec_address is not None
            else current.exec_address or 0,
            access=meta.access if meta.access is not None else current.access,
        )

    def _load_exec(self, node: _Node) -> tuple[int, int]:
        meta = self.acorn_meta(node.path)
        return meta.load_address or 0, meta.exec_address or 0

    def _set_load_exec(self, node: _Node, load_address: int, exec_address: int) -> None:
        access = self.acorn_meta(node.path).access
        node.meta = AcornMeta(load_address=load_address, exec_address=exec_address, access=access)

    # -- Filetyped / Datestamped --
    #
    # Both are encoded in the load/exec fields under the 0xFFF marker, as on
    # a RISC OS disc, so setting one preserves the other.

    @property
    def metadata_lens(self) -> Lens:
        # A ZIP holds RISC OS files whose load/exec carry a filetype, so the
        # type-date reading is the useful default — the raw filetyped load
        # address is only an encoding.
        return Lens.TYPE_DATE

    @property
    def datestamp_resolution(self) -> timedelta:
        return timedelta(milliseconds=10)  # the ARC0 field keeps centiseconds

    def filetype(self, path: str) -> int | None:
        # The filetype rides in the load address (the 0xFFF marker) or a
        # separate field recovered from the ,xxx suffix / .inf; infer_filetype
        # reads whichever is present.
        return self.acorn_meta(path).infer_filetype()

    def set_filetype(self, path: str, filetype: int) -> None:
        self._mutating("set a filetype")
        node = self._node(path)
        load_address, exec_address = self._load_exec(node)
        if is_datestamped(load_address, exec_address):
            date_high = load_address & 0xFF  # preserve the existing date
        else:
            date_high, exec_address = 0x00, 0x00000000  # deterministic epoch date
        self._set_load_exec(node, 0xFFF00000 | ((filetype & 0xFFF) << 8) | date_high, exec_address)

    def datestamp(self, path: str) -> datetime | None:
        meta = self.acorn_meta(path)
        if meta.load_address is None:
            return None
        return decode_datestamp(meta.load_address, meta.exec_address or 0)

    def set_datestamp(self, path: str, when: datetime) -> None:
        self._mutating("set a datestamp")
        node = self._node(path)
        load_address, exec_address = self._load_exec(node)
        if is_datestamped(load_address, exec_address):
            filetype = (load_address >> 8) & 0xFFF  # preserve the type
        else:
            filetype = _DATA_FILETYPE
        self._set_load_exec(node, *_stamped(when, filetype))

    # -- RewritesImage --

    def rewritten_image(self) -> bytes | None:
        """The whole archive as edited, or ``None`` when nothing changed."""
        if not self._changed:
            return None
        unsafe = [n.member_name for n in self._root.walk() if _unsafe_member_name(n.member_name)]
        if unsafe:
            raise FilesystemError(
                "the archive holds member paths that leave the directory it is "
                f"unpacked into, so is not written back: {', '.join(map(repr, unsafe))}"
            )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.comment = self._archive.comment
            for node in self._root.walk():
                info = zipfile.ZipInfo(node.member_name, date_time=self._zip_time(node))
                info.create_system = _RISC_OS_HOST_SYSTEM
                if node.meta is not None:
                    info.extra = build_sparkfs_extra(self.acorn_meta(node.path))
                if node.is_dir:
                    info.external_attr = _MSDOS_DIRECTORY
                    archive.writestr(info, b"")
                else:
                    info.compress_type = zipfile.ZIP_DEFLATED
                    archive.writestr(info, self._data(node))
        return buffer.getvalue()

    def _zip_time(self, node: _Node) -> tuple[int, int, int, int, int, int]:
        """The ZIP header timestamp of *node*: its datestamp, if it has one."""
        when = self.datestamp(node.path) if node.meta is not None else None
        if when is not None:
            return _zip_time(when)
        if node.date_time is not None:
            return node.date_time
        return _zip_time(datetime.now())


class Zip(Filesystem):
    """ZIP — archives that may carry Acorn files (SparkFS extras, RISC OS types).

    Detected by the unambiguous PK signature. The mount presents the
    archive as RISC OS does, surfaces the Acorn metadata this package's
    archive API recovers and, when opened for writing, writes the archive
    back with SparkFS extra fields.
    """

    wildcard_syntax = ACORN_WILDCARDS
    name_grammar = ZIP_NAME_GRAMMAR
    extensions = frozenset({".zip"})
    creates = frozenset({".zip"})

    def probe(self, reader: ImageReader) -> Identification | Rejection:
        found = reader.read(0, 4)
        kind = _SIGNATURES.get(found)
        if kind is None:
            return Rejection(
                self.name,
                f"no ZIP signature at offset 0: found {describe_bytes(found)}, not 'PK'",
            )
        return Identification(
            filesystem=self.name,
            confidence=Confidence.CERTAIN,
            evidence=(f"ZIP signature ({kind}) at offset 0",),
        )

    def open(
        self, reader: ImageReader, geometry: Geometry | None = None, *, surface: int = 0
    ) -> _ZipMount:
        # A ZIP is a single volume with no surfaces; *surface* is accepted
        # for contract uniformity and ignored. The mount works on a private
        # copy: a written archive is saved whole, not through the reader.
        data = reader.read(0, reader.size)
        try:
            archive = open_archive(bytes(data))
        except zipfile.BadZipFile as error:
            raise FilesystemError(f"the ZIP archive cannot be read: {error}") from error
        return _ZipMount(archive, writable=reader.writable)

    def geometry_grammar(self) -> GeometryGrammar:
        # A ZIP has no disc geometry.
        return GeometryGrammar()

    def create(
        self,
        filepath: Path,
        geometry: Geometry | None,
        *,
        title: str,
        sidecars: tuple[str, ...] = ("dsc",),
    ) -> None:
        """Create an empty ZIP archive at *filepath*.

        A ZIP has no geometry and no title, so *geometry* and *sidecars*
        are ignored and a non-empty *title* is refused.
        """
        if title:
            raise TitleNotSupportedError("a ZIP archive carries no title")
        with zipfile.ZipFile(filepath, "w"):
            pass
