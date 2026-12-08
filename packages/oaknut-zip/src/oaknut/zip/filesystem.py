"""ZIP archives as an oaknut.filesystem extension.

A ZIP is a *container* — it may hold Acorn files with RISC OS metadata —
rather than an Acorn disc, so it has no geometry and is read-only. But it
*is* a browsable hierarchy of files carrying load/exec/access/filetype,
so the mount presents one: ``disc ls`` / ``tree`` / ``cat`` / ``get``
work, and the Acorn metadata recovered from SparkFS extras, ``.inf``
sidecars, and filename encoding surfaces through the
:class:`~oaknut.filesystem.AcornMetadata` and
:class:`~oaknut.filesystem.Filetyped` capabilities. Because those files
are RISC OS types, the mount declares the ``type-date``
:class:`~oaknut.filesystem.Lens`, so an unqualified listing decodes the
filetype rather than showing the raw filetyped load address.

The mount is a thin adapter over this package's archive API: member
enumeration and metadata resolution are :func:`oaknut.zip.api.resolved_entries`;
the mount only adds the directory tree that a ZIP's flat namespace
implies.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import NoReturn

from oaknut.file import AcornMeta
from oaknut.filesystem import (
    Confidence,
    Entry,
    Filesystem,
    Geometry,
    GeometryGrammar,
    Identification,
    ImageReader,
    Lens,
    ReadOnlyFilesystemError,
    Rejection,
    describe_bytes,
)
from oaknut.filesystem.wildcards import ACORN_WILDCARDS, AcornWildcards

from .api import resolved_entries

#: A member's access when it records none: WR/WR (J.G. Harston).
_DEFAULT_ACCESS = 0x33

_SIGNATURES = {
    b"PK\x03\x04": "local file header",
    b"PK\x05\x06": "empty archive",
    b"PK\x07\x08": "spanned archive",
}


def _read_only(action: str) -> NoReturn:
    """Refuse a mutating operation — the ZIP mount is read-only.

    Raises :class:`~oaknut.filesystem.ReadOnlyFilesystemError` (not a bare
    ``NotImplementedError``) so the CLI boundary reports a clear message
    and a "not permitted" exit code rather than a traceback.
    """
    raise ReadOnlyFilesystemError(f"cannot {action}: ZIP archives are read-only")


def _swap_separators(name: str) -> str:
    """Swap ``.`` and ``/`` in one name component.

    A ZIP member path separates directories with ``/`` and may hold ``.``
    within a name (``readme.txt``); a RISC OS path separates with ``.`` and
    writes a host ``.`` as ``/`` (``readme/txt``). SparkFS and RISC OS
    Info-ZIP translate each name this way, in both directions.
    """
    return name.translate(_SEPARATOR_SWAP)


_SEPARATOR_SWAP = str.maketrans("./", "/.")


@dataclass(eq=False)
class _Node:
    """A file or directory of the archive, as the mount presents it.

    A file read from the archive keeps its *member* name and reads its
    bytes from there; *data*, once set, replaces them. *meta* is the
    Acorn metadata recovered for it, or ``None`` when it carries none.
    *date_time* is the member's ZIP timestamp, when it came from one.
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
            return "$"
        return f"{self.parent.path}.{self.name}"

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

    def entry(self) -> Entry:
        return Entry(name=self.name, is_dir=self.is_dir, length=self.length, path=self.path)


class _ZipMount(AcornWildcards):
    """A :class:`~oaknut.filesystem.Mount` over a ZIP archive, seen as RISC OS sees it.

    Paths are RISC OS paths: a ``$`` root, ``.`` between directories, and
    a member's ``.`` shown as ``/`` (``Docs/ReadMe.txt`` is
    ``$.Docs.ReadMe/txt``). A filename-encoded suffix such as ``,ff9`` is
    stripped from the name it addresses. The ``$.`` may be left off, and
    names match ignoring case. The flat ZIP namespace is presented as a
    directory tree, synthesising directories the archive does not store
    explicitly.
    """

    #: RISC OS files carry full 32-bit load/exec; display them as eight
    #: hex digits, as RISC OS ``*Info`` does.
    address_hex_digits = 8

    def __init__(self, archive: zipfile.ZipFile):
        self._archive = archive
        self._root = _Node(name="$", is_dir=True)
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
            meta = (
                resolved.meta if resolved.meta is not None and resolved.meta.has_metadata else None
            )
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
        """Split a RISC OS *path* into its names, the root ``$`` dropped."""
        if path in ("", "$"):
            return []
        if path.startswith("$."):
            path = path[2:]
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

    def path_root(self) -> str:
        return "$"

    def stat(self, path: str) -> Entry:
        return self._node(path).entry()

    def join(self, parent: str, name: str) -> str:
        if parent in ("", "$"):
            return f"$.{name}"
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
        if node.data is not None:
            return node.data
        return self._archive.read(node.member)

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
        _read_only("change metadata")

    @property
    def metadata_lens(self) -> Lens:
        # A ZIP holds RISC OS files whose load/exec carry a filetype, so the
        # type-date reading is the useful default — the raw filetyped load
        # address is only an encoding.
        return Lens.TYPE_DATE

    def filetype(self, path: str) -> int | None:
        # The filetype rides in the load address (the 0xFFF marker) or a
        # separate field recovered from the ,xxx suffix / .inf; infer_filetype
        # reads whichever is present.
        return self.acorn_meta(path).infer_filetype()

    def set_filetype(self, path: str, filetype: int) -> None:
        _read_only("set a filetype")

    def write_bytes(self, path: str, data: bytes) -> None:
        _read_only("write files")

    def remove(self, path: str, *, force: bool = False) -> None:
        _read_only("remove files")

    def rename(self, old_path: str, new_path: str) -> None:
        _read_only("rename files")


class Zip(Filesystem):
    """ZIP — archives that may carry Acorn files (SparkFS extras, RISC OS types).

    Detected by the unambiguous PK signature. The mount browses the
    archive read-only and surfaces the Acorn metadata this package's
    archive API recovers.
    """

    wildcard_syntax = ACORN_WILDCARDS
    extensions = frozenset({".zip"})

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
        # for contract uniformity and ignored.
        data = reader.read(0, reader.size)
        return _ZipMount(zipfile.ZipFile(io.BytesIO(data)))

    def geometry_grammar(self) -> GeometryGrammar:
        # A ZIP has no disc geometry.
        return GeometryGrammar()
