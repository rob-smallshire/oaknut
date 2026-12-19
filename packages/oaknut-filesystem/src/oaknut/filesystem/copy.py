"""Copy files and directory trees between mounted filesystems.

A copy runs in two phases. :func:`plan_copy` walks the source once and
reads everything it will need — data, load/exec, access, and the logical
filetype and datestamp — into a :class:`CopyPlan`. :func:`apply_copy` then
writes the plan to the destination. Buffering the whole source first is
what makes a copy within one image safe: every original byte is read
before anything is written.

Metadata crosses filesystems through the capabilities rather than as raw
fields, so each destination re-encodes it in its own form: ADFS folds a
filetype and datestamp into load/exec, AFS keeps a native date beside
real addresses, DFS keeps neither. Where ADFS must choose between a real
address and a datestamp in the one field, the datestamp wins.

Datestamps are **preserved** — files and directories alike keep the
datestamp of the object they were copied from, as RISC OS ``*Copy`` does
by default. An object with no datestamp to carry takes the destination's
default for a new object. Passing ``datestamp=`` to :func:`apply_copy`
restamps every object the copy writes instead, as ``*Copy``'s ``S``
option does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from oaknut.exception import ExitCode
from oaknut.file import names_parent
from oaknut.filesystem.capabilities import (
    AcornMetadata,
    Datestamped,
    Filetyped,
    HierarchicalDirectories,
    StorageOrdered,
    WildcardMatching,
)
from oaknut.filesystem.exceptions import FilesystemError
from oaknut.filesystem.wildcards import UNIX_MATCHER

__all__ = [
    "CopyError",
    "CopyPlan",
    "DirectoryCopy",
    "FileCopy",
    "apply_copy",
    "destination_access",
    "plan_copy",
    "wildcard_matcher",
]


class CopyError(FilesystemError):
    """A copy cannot be planned or applied as asked."""


@dataclass(frozen=True)
class DirectoryCopy:
    """A directory the copy creates at *dst*.

    *src* is the source directory it stands for, or ``None`` for a
    container the copy needs but no source directory corresponds to.
    *datestamp* is the source directory's datestamp, if it has one.
    """

    dst: str
    src: str | None = None
    datestamp: datetime | None = None


@dataclass(frozen=True)
class FileCopy:
    """A file the copy writes at *dst*, with everything read from *src*.

    A ``None`` address is one the source does not supply — it records no
    Acorn metadata, or its load/exec hold a filetype rather than addresses —
    so the destination's own default for a new file stands.
    """

    src: str
    dst: str
    data: bytes
    load_address: int | None
    exec_address: int | None
    access: int | None
    filetype: int | None
    datestamp: datetime | None
    storage_key: Any = None
    verbatim_name: bool = False


@dataclass
class CopyPlan:
    """The objects a copy will write, in order, read from the source.

    *skipped* lists source directories left out because the copy was not
    recursive.
    """

    items: list[DirectoryCopy | FileCopy] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def wildcard_matcher(mount):
    """The mount's own wildcard matcher, or the Unix default (``*`` / ``?``).

    Wildcard rules belong to the filesystem: an Acorn name globs with
    ``*`` and ``#`` (``?`` an ordinary character), a DOS one with ``*``
    and ``?``. A mount that declares no syntax falls back to Unix wildcards.
    """
    return mount if isinstance(mount, WildcardMatching) else UNIX_MATCHER


def destination_access(
    mount,
    access,
    *,
    is_directory: bool = False,
    override=None,
    warn: Callable[[str], None] | None = None,
) -> int:
    """The access byte *mount* will hold for an object given canonical *access*.

    Routes every write of access through
    :func:`~oaknut.file.translate_access` and the mount's own access
    convention. *override* is an access-spec transform (see
    :func:`~oaknut.file.parse_access_spec`). *warn* receives a message for
    each lossy translation. A mount without an access convention takes the
    value as given.
    """
    from oaknut.file import Access, AccessContext, translate_access

    convention = getattr(mount, "access_convention", None)
    if convention is None:
        result = Access(access)
        return int(override(result) if override is not None else result)
    return int(
        translate_access(
            Access(access),
            destination=convention,
            context=AccessContext(is_directory=is_directory),
            override=override,
            warn=warn if warn is not None else (lambda message: None),
        )
    )


# -- Planning ----------------------------------------------------------------


def plan_copy(
    src_mount,
    src_path: str,
    dst_mount,
    dst_path: str,
    *,
    into_directory: bool = False,
    recursive: bool = False,
    wildcards: bool = True,
) -> CopyPlan:
    """Walk the source once and return the plan for copying it.

    *src_path* names a file or directory on *src_mount*, or — unless
    *wildcards* is false — a pattern in its last component. *dst_path*
    names the destination on *dst_mount*; *into_directory* marks it as a
    directory to copy into, even when it does not yet exist. When the
    source expands to several objects or contains directories the
    destination must be a directory. Directories are copied only when
    *recursive*; others are listed in :attr:`CopyPlan.skipped`.

    File items come out in the source's whole-disc storage order where the
    source reports one, so the copy lays files down in the same order.
    """
    plan = CopyPlan()
    _collect(
        plan,
        src_mount,
        src_path,
        dst_mount=dst_mount,
        dst_path=dst_path,
        into_directory=into_directory,
        recursive=recursive,
        wildcards=wildcards,
    )
    if _uses_dfs_paths(dst_mount):
        _validate_dfs_items(plan.items, src_is_dfs=_uses_dfs_paths(src_mount))
    for item in plan.items:
        _parent, leaf = _split_parent_leaf(item.dst)
        if names_parent(leaf):
            raise CopyError(
                f"cannot copy {item.src!r}: its new name, {leaf!r}, means the parent directory"
            )
    plan.items = _in_global_storage_order(src_mount, plan.items)
    return plan


def _collect(
    plan: CopyPlan,
    src_mount,
    src_bare: str,
    *,
    dst_mount,
    dst_path: str,
    into_directory: bool,
    recursive: bool,
    wildcards: bool,
) -> None:
    items = plan.items
    src_is_dfs = _uses_dfs_paths(src_mount)
    dst_bare = dst_path

    if wildcards and wildcard_matcher(src_mount).is_pattern(src_bare):
        matches = _expand_glob(src_mount, src_bare)
        if not matches:
            raise CopyError(f"no matches for {src_bare!r}")
        dst_must_be_dir = len(matches) > 1 or any(src_mount.stat(m).is_dir for m in matches)
        _check_dst_is_dir(dst_mount, dst_bare, into_directory, required=dst_must_be_dir)
        if dst_must_be_dir or into_directory:
            items.append(DirectoryCopy(dst_bare))
        for match in matches:
            entry = src_mount.stat(match)
            # DFS "$" globbed as a parent? Flatten onto dst_bare.
            transparent = src_is_dfs and entry.is_dir and entry.name == "$"
            sub_dst = dst_bare if transparent else _join(dst_bare, entry.name)
            if entry.is_dir:
                if not recursive:
                    plan.skipped.append(match)
                    continue
                if not transparent:
                    items.append(_directory_item(src_mount, match, sub_dst))
                _walk_tree(src_mount, match, sub_dst, items, src_is_dfs=src_is_dfs)
            else:
                items.append(_file_item(src_mount, match, sub_dst))
        return

    # Non-glob: single source.
    if not src_mount.exists(src_bare):
        raise CopyError(f"path not found: {src_bare}")
    source = src_mount.stat(src_bare)

    # Is the destination a directory to copy "into", or the full target path?
    dst_is_dir_like = into_directory or _names_directory(dst_mount, dst_bare)

    if source.is_dir:
        if not recursive:
            raise CopyError(f"'{src_bare}' is a directory (use -r to copy recursively)")
        # A source that IS the root (ADFS/AFS ``$``, or the DFS virtual
        # root whose children are directory letters) is transparent —
        # there's no sensible subdirectory to wrap it in; its contents
        # land at dst_bare directly. The DFS ``$`` directory behaves the
        # same (it maps one-for-one onto ADFS ``$``, issue #6).
        transparent = source.name in ("", "$")
        if transparent:
            rel = dst_bare
            items.append(DirectoryCopy(dst_bare))
        elif dst_is_dir_like:
            rel = _join(dst_bare, source.name)
            items.append(DirectoryCopy(dst_bare))
            items.append(_directory_item(src_mount, src_bare, rel))
        else:
            rel = dst_bare
            items.append(_directory_item(src_mount, src_bare, rel))
        _walk_tree(src_mount, src_bare, rel, items, src_is_dfs=src_is_dfs)
        return

    # Source is a file.
    if dst_is_dir_like:
        items.append(DirectoryCopy(dst_bare))
        rel = _join(dst_bare, source.name)
    else:
        rel = dst_bare
    items.append(_file_item(src_mount, src_bare, rel))


def _walk_tree(src_mount, dir_path: str, dst_prefix: str, items: list, *, src_is_dfs: bool):
    """Depth-first walk of *dir_path*: an item per directory and per file.

    When the source is DFS, a child directory named ``$`` is transparent
    — its contents land at ``dst_prefix`` rather than under a ``$``
    subdirectory — so the DFS default directory collapses onto the
    destination root in a DFS → ADFS/AFS copy. DFS's other letters become
    subdirectories as usual.
    """
    for child in src_mount.iter_entries(dir_path):
        if src_is_dfs and child.is_dir and child.name == "$":
            _walk_tree(src_mount, child.path, dst_prefix, items, src_is_dfs=src_is_dfs)
            continue
        rel = _join(dst_prefix, child.name)
        if child.is_dir:
            items.append(_directory_item(src_mount, child.path, rel))
            _walk_tree(src_mount, child.path, rel, items, src_is_dfs=src_is_dfs)
        else:
            items.append(_file_item(src_mount, child.path, rel))


def _directory_item(src_mount, src_path: str, rel_dst: str) -> DirectoryCopy:
    datestamp = src_mount.datestamp(src_path) if isinstance(src_mount, Datestamped) else None
    return DirectoryCopy(rel_dst, src=src_path, datestamp=datestamp)


def _file_item(src_mount, src_path: str, rel_dst: str) -> FileCopy:
    """Build a file item, reading data and metadata from the mount."""
    # Addresses and access stay None when the source records none (a ZIP
    # member without Acorn attributes), so the destination's default for a
    # new file applies.
    load = exec_addr = None
    access = None
    if isinstance(src_mount, AcornMetadata):
        meta = src_mount.acorn_meta(src_path)
        load = meta.load_address
        exec_addr = meta.exec_address
        access = int(meta.access) if meta.access is not None else None
    # Read the *logical* filetype/datestamp through the capabilities so a
    # cross-filesystem copy can re-encode them the destination's own way,
    # instead of copying raw load/exec (which mean different things on ADFS
    # and AFS). A typed file's load/exec hold the encoding, not a real
    # address, so do not carry them to a filesystem that stores addresses.
    filetype = src_mount.filetype(src_path) if isinstance(src_mount, Filetyped) else None
    datestamp = src_mount.datestamp(src_path) if isinstance(src_mount, Datestamped) else None
    if filetype is not None:
        load = exec_addr = None
    return FileCopy(
        src=src_path,
        dst=rel_dst,
        data=src_mount.read_bytes(src_path),
        load_address=load,
        exec_address=exec_addr,
        access=access,
        filetype=filetype,
        datestamp=datestamp,
        # The source's whole-disc position, so the write phase can lay files
        # down in storage order across directories.
        storage_key=src_mount.storage_key(src_path)
        if isinstance(src_mount, StorageOrdered)
        else None,
    )


def _in_global_storage_order(src_mount, items: list) -> list:
    """Order a plan's file items by the source's whole-disc storage order.

    Storage order spans the *whole medium*, not one directory: a flat DFS
    catalogue lists files highest-sector-first, and its files interleave
    across directory letters by sector. So the file items are sorted by
    the source's opaque storage key globally. Directory items keep their
    order and run first, so every parent exists before a file lands. A
    source that does not advertise ``StorageOrdered`` keeps the plan's
    natural order (which on a sequential medium already is its storage
    order).
    """
    if not isinstance(src_mount, StorageOrdered):
        return items
    directories = [item for item in items if isinstance(item, DirectoryCopy)]
    files = sorted(
        (item for item in items if isinstance(item, FileCopy)),
        key=lambda item: item.storage_key,
    )
    return [*directories, *files]


def _expand_glob(src_mount, src_bare: str) -> list[str]:
    """Paths of children of the literal parent matching the leaf pattern.

    Only the leaf component of ``src_bare`` may contain wildcards; the
    parent directory path is navigated literally.
    """
    matcher = wildcard_matcher(src_mount)
    parent, leaf_pattern = _split_parent_leaf(src_bare)
    if matcher.is_pattern(parent):
        raise CopyError(f"wildcards in directory components are not supported: {src_bare!r}")
    parent = parent or src_mount.path_root()
    if not src_mount.exists(parent) or not src_mount.stat(parent).is_dir:
        raise CopyError(f"parent directory of glob does not exist: {parent or '$'!r}")
    return [e.path for e in src_mount.iter_entries(parent) if matcher.matches(leaf_pattern, e.name)]


def _check_dst_is_dir(mount, bare: str, into_directory: bool, *, required: bool) -> None:
    """Enforce the "destination must be a directory" rule."""
    if into_directory or _names_directory(mount, bare):
        return
    if required:
        raise CopyError(
            f"destination {bare!r} must be a directory "
            "(end with '.' or '/', or pre-create it) when the source expands "
            "to multiple items or contains directories"
        )


# -- DFS destinations --------------------------------------------------------


def _uses_dfs_paths(mount) -> bool:
    """Whether *mount* uses DFS's ``$.``-rooted, single-letter-directory paths.

    A copy flattens ADFS-style paths onto that model for a DFS destination,
    but must not impose it on a filesystem that is merely *flat*. A
    DFS-family mount names a default directory for a root-level file,
    whereas a truly flat filesystem (ROMFS) has none. Hierarchical
    filesystems are never DFS.
    """
    if isinstance(mount, HierarchicalDirectories):
        return False
    return bool(mount.default_directory())


def _map_dst_path_for_dfs(path: str) -> str:
    """Map an ADFS-style absolute path to a DFS path.

    ``$.F`` stays as ``$.F``.  ``$.D.F`` maps to ``D.F`` — the single
    ADFS subdirectory level flattens onto DFS's single-letter directory
    prefix.  Anything deeper, or with a multi-character subdirectory
    name, can't be represented on DFS and raises.
    """
    if path == "$":
        return "$"
    rest = path[2:] if path.startswith("$.") else path
    dot_count = rest.count(".")
    if dot_count == 0:
        return f"$.{rest}"
    if dot_count == 1:
        dir_part, file_part = rest.split(".")
        if len(dir_part) != 1:
            raise CopyError(
                f"cannot map {path!r} to DFS: directory name "
                f"{dir_part!r} is longer than one character"
            )
        return f"{dir_part}.{file_part}"
    raise CopyError(
        f"cannot map {path!r} to DFS: path is nested deeper than "
        "DFS's single directory-letter model allows"
    )


def _validate_dfs_items(items: list, *, src_is_dfs: bool) -> None:
    """Rewrite a plan in place for a DFS destination.

    Drops directory items (DFS has no directory objects to create) after
    validating them, and rewrites each file's destination to DFS form. A
    file copied from DFS that keeps its source's directory is marked
    ``verbatim_name``: its name exists on a DFS disc already, so it keeps
    a directory DFS commands cannot create (the ``&`` some discs used as
    copy protection). A name given a new directory keeps the command rules.
    """
    out: list = []
    for item in items:
        if isinstance(item, DirectoryCopy):
            # Validate but don't materialise — a directory at an
            # unrepresentable path still means the source tree is too
            # deep for DFS, so let the mapper raise on it.
            _map_dst_path_for_dfs(item.dst)
            continue
        dst = _map_dst_path_for_dfs(item.dst)
        verbatim = src_is_dfs and _dfs_directory(dst) == _dfs_directory(item.src)
        out.append(replace(item, dst=dst, verbatim_name=verbatim))
    items[:] = out


def _dfs_directory(path: str) -> str:
    """The directory of a DFS path, ``$`` for a bare name."""
    return path.split(".", 1)[0] if "." in path else "$"


# -- Applying ----------------------------------------------------------------


def apply_copy(
    plan: CopyPlan,
    dst_mount,
    *,
    overwrite: bool = False,
    access_override=None,
    datestamp: datetime | None = None,
    warn: Callable[[str], None] | None = None,
) -> None:
    """Write *plan* to *dst_mount*.

    An existing file at a destination path is an error unless *overwrite*.
    *access_override* is a compiled access spec applied to the access each
    file would otherwise get. *warn* receives a message for each lossy
    access translation.

    Each object keeps the datestamp of the object it was copied from; one
    with none to carry takes the destination's default for a new object.
    A *datestamp* restamps every file and directory the copy writes
    instead — a destination that keeps no datestamps rejects it before
    anything is written.
    """
    if datestamp is not None and not isinstance(dst_mount, Datestamped):
        raise CopyError(
            "the destination filesystem keeps no datestamps",
            exit_code=ExitCode.OS_FILE,
        )
    for item in plan.items:
        if isinstance(item, DirectoryCopy):
            _apply_directory(dst_mount, item, restamp=datestamp)
        else:
            _apply_file(
                dst_mount,
                item,
                overwrite=overwrite,
                access_override=access_override,
                restamp=datestamp,
                warn=warn,
            )


def _apply_directory(dst_mount, item: DirectoryCopy, *, restamp: datetime | None) -> None:
    """Create *item*'s directory, carrying its datestamp.

    A flat catalogue (DFS) has no true subdirectories — nothing to do. A
    directory that already exists is merged into: one standing for a
    source directory takes that directory's datestamp (or the restamp);
    a container keeps its own.
    """
    if not isinstance(dst_mount, HierarchicalDirectories):
        return
    if not item.dst or item.dst == "$":
        return
    when = restamp if restamp is not None else item.datestamp
    if _path_is_existing_dir(dst_mount, item.dst):
        if item.src is not None and when is not None and isinstance(dst_mount, Datestamped):
            dst_mount.set_datestamp(item.dst, when)
        return
    parent, _leaf = _split_parent_leaf(item.dst)
    _ensure_dir_chain(dst_mount, parent, restamp=restamp)
    dst_mount.make_directory(item.dst, exist_ok=True, datestamp=when)


def _ensure_dir_chain(dst_mount, bare: str, *, restamp: datetime | None) -> None:
    """Create *bare* and any missing parents, as new directories."""
    if not bare or bare == "$" or _path_is_existing_dir(dst_mount, bare):
        return
    dst_mount.make_directory(bare, parents=True, exist_ok=True, datestamp=restamp)


def _apply_file(
    dst_mount,
    item: FileCopy,
    *,
    overwrite: bool,
    access_override,
    restamp: datetime | None,
    warn,
) -> None:
    from oaknut.file import AcornMeta

    # Ensure the parent exists for hierarchical destinations; on a flat
    # catalogue the letter prefix appears when a file claims it (and the
    # plan has already been validated against DFS's shape).
    parent, _leaf = _split_parent_leaf(item.dst)
    if parent and isinstance(dst_mount, HierarchicalDirectories):
        _ensure_dir_chain(dst_mount, parent, restamp=restamp)

    if dst_mount.exists(item.dst):
        if not overwrite:
            raise CopyError(f"'{item.dst}' already exists (use -f to overwrite)")
        dst_mount.remove(item.dst, force=True)

    if item.verbatim_name:
        dst_mount.write_bytes(item.dst, item.data, verbatim_name=True)
    else:
        dst_mount.write_bytes(item.dst, item.data)
    if isinstance(dst_mount, AcornMetadata):
        # Unknown source access keeps the destination's default, which an
        # access override may still edit.
        access = item.access
        if access is None and access_override is not None:
            access = dst_mount.acorn_meta(item.dst).access or 0
        dst_mount.set_acorn_meta(
            item.dst,
            AcornMeta(
                load_address=item.load_address,
                exec_address=item.exec_address,
                access=None
                if access is None
                else destination_access(dst_mount, access, override=access_override, warn=warn),
            ),
        )
    # Re-encode the logical filetype/datestamp in the destination's own form.
    # Filetype first, so a following datestamp preserves it; on ADFS each of
    # these overwrites the load/exec fields with the 0xFFF encoding (where the
    # datestamp therefore wins over a real address it cannot also hold).
    if item.filetype is not None and isinstance(dst_mount, Filetyped):
        dst_mount.set_filetype(item.dst, item.filetype)
    when = restamp if restamp is not None else item.datestamp
    if when is not None and isinstance(dst_mount, Datestamped):
        dst_mount.set_datestamp(item.dst, when)


# -- Paths -------------------------------------------------------------------


def _split_parent_leaf(bare: str) -> tuple[str, str]:
    """Split a path at its last ``.`` into ``(parent, leaf)``."""
    if "." in bare:
        parent, leaf = bare.rsplit(".", 1)
        return parent, leaf
    return "", bare


def _join(parent: str, leaf: str) -> str:
    if not parent or parent == "$":
        return f"$.{leaf}" if parent == "$" else leaf
    return f"{parent}.{leaf}"


def _path_is_existing_dir(mount, bare: str) -> bool:
    return mount.exists(bare) and mount.stat(bare).is_dir


def _names_directory(mount, bare: str) -> bool:
    """Whether a destination *bare* can only mean a directory to copy into.

    The default directory always does, though it need not exist: a DFS
    ``$`` with no files in it is not on the disc.
    """
    return bare in ("", mount.default_directory()) or _path_is_existing_dir(mount, bare)
