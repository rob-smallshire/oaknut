"""Copy files and directory trees between a mount and the host filesystem.

Acorn metadata travels in the host side-channels of
:mod:`oaknut.file.host_bridge` — INF sidecars, extended attributes,
encoded filenames. A datestamp travels as the host object's modification
time, the naive Acorn value read as UTC (see
:func:`~oaknut.file.host_datestamp`).

Datestamps are **preserved** in both directions:

- **Export** sets each host file's and directory's mtime from the
  datestamp of the object it came from. A directory's mtime is set after
  its contents are written, since adding an entry would change it again.
- **Import** keeps a datestamp the metadata already carries (RISC OS
  load/exec encode one). Otherwise it takes the host mtime — except where
  that would cost something: on a disc whose load/exec hold addresses by
  default (8-bit ADFS), and on ADFS for a file whose metadata gives real
  load/exec addresses, which a datestamp would displace. AFS keeps its
  date beside the addresses, so it always takes one.

Passing ``datestamp=`` restamps every object an import writes instead.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from oaknut.exception import ExitCode
from oaknut.file import (
    AcornMeta,
    FSError,
    MetaFormat,
    acorn_to_host_filename,
    host_to_acorn_filename,
)
from oaknut.filesystem.capabilities import (
    AcornMetadata,
    Datestamped,
    Filetyped,
    HierarchicalDirectories,
    Lens,
    MetadataLensed,
)
from oaknut.filesystem.copy import destination_access

__all__ = [
    "export_datestamp",
    "export_host_file",
    "export_host_tree",
    "import_datestamp",
    "import_host_file",
    "import_host_tree",
]


def _name_encoding(mount) -> str:
    """The codec *mount* stores names in, for INF name fields.

    A filesystem without one gets the INF default, Latin-1.
    """
    from oaknut.file.inf import INF_ENCODING

    return getattr(mount, "name_encoding", None) or INF_ENCODING


def _typed_by_default(mount) -> bool:
    """Whether *mount*'s load/exec hold a filetype and datestamp by default."""
    return isinstance(mount, MetadataLensed) and mount.metadata_lens is Lens.TYPE_DATE


def _keeps_host_dates(mount) -> bool:
    """Whether a new object on *mount* can carry a host date at no cost.

    A Filetyped mount keeps its datestamp in load/exec, so only one whose
    load/exec hold a type and date by default (RISC OS ADFS) takes one;
    8-bit ADFS keeps plain addresses there. A mount whose date lives
    elsewhere (AFS) always can.
    """
    if not isinstance(mount, Datestamped):
        return False
    return not isinstance(mount, Filetyped) or _typed_by_default(mount)


# -- Datestamp rules ---------------------------------------------------------


def export_datestamp(mount, path: str, *, typed_metadata: bool | None = None) -> datetime | None:
    """The datestamp to give the host copy of *path*, or ``None`` for none.

    On a mount that encodes its datestamp in load/exec, the date is read
    only under the type-date reading — *typed_metadata*, which defaults
    to the mount's own lens — since under the addresses reading load/exec
    are addresses.
    """
    if not isinstance(mount, Datestamped):
        return None
    if typed_metadata is None:
        typed_metadata = not isinstance(mount, Filetyped) or _typed_by_default(mount)
    if isinstance(mount, Filetyped) and not typed_metadata:
        return None
    return mount.datestamp(path)


def import_datestamp(mount, host_path: Path | None, meta: AcornMeta) -> datetime | None:
    """The datestamp to give an object imported into *mount*, or ``None``.

    *meta* is the metadata found for the host object at *host_path*
    (``None`` for data with no host object, such as stdin). A datestamp
    *meta* encodes is kept; otherwise the host mtime is taken where the
    mount can carry it at no cost — never displacing real load/exec
    addresses on a mount that stores its date in them.
    """
    from oaknut.file import host_datestamp
    from oaknut.file.datestamp import RISCOS_EPOCH, decode_datestamp

    if not isinstance(mount, Datestamped):
        return None
    encoded = None
    if meta.load_address is not None:
        encoded = decode_datestamp(meta.load_address, meta.exec_address)
        # A filename ``,xxx`` suffix encodes only a filetype, its date the
        # zero of the epoch — no genuine Acorn date, so the host's stands.
        if encoded is not None and encoded != RISCOS_EPOCH:
            return encoded
    if host_path is None or not _keeps_host_dates(mount):
        return None
    has_real_addresses = meta.load_address is not None and encoded is None
    if isinstance(mount, Filetyped) and has_real_addresses:
        return None
    return host_datestamp(host_path)


# -- Export ------------------------------------------------------------------


def export_host_tree(
    mount,
    path: str,
    host_dirpath: Path,
    *,
    meta_format: MetaFormat | None,
    owner: int = 0,
    typed_metadata: bool | None = None,
    warn: Callable[[str], None] | None = None,
    on_exported: Callable[[str], None] | None = None,
) -> int:
    """Export everything under *path* in *mount* into *host_dirpath*.

    Metadata is written in *meta_format* (``None`` for none); *owner* is
    the Econet owner for PiEconetBridge formats; *typed_metadata* chooses
    the type-date reading of load/exec (defaulting to the mount's lens).
    Each host file and directory takes its source's datestamp as mtime.

    A directory or file the image cannot supply is skipped, reported to
    *warn*, and counted; the count is returned. *on_exported* receives the
    name of each file written.
    """
    from oaknut.file import set_host_datestamp

    host_dirpath = Path(host_dirpath)
    unexported = _export_directory(
        mount,
        path,
        host_dirpath,
        meta_format=meta_format,
        owner=owner,
        typed_metadata=typed_metadata,
        warn=warn,
        on_exported=on_exported,
    )
    if host_dirpath.is_dir() and path != mount.path_root():
        when = export_datestamp(mount, path, typed_metadata=typed_metadata)
        if when is not None:
            set_host_datestamp(host_dirpath, when)
    return unexported


def _export_directory(
    mount, path, host_dirpath, *, meta_format, owner, typed_metadata, warn, on_exported
) -> int:
    from oaknut.file import FSError, set_host_datestamp

    try:
        children = list(mount.iter_entries(path))
    except FSError as exc:
        _warn(warn, f"{path}: {exc}")
        return 1
    # Made only once the directory has been listed, so one that cannot be
    # read leaves nothing behind.
    host_dirpath.mkdir(parents=True, exist_ok=True)

    unexported = 0
    for child in children:
        # A ``/`` in an Acorn leaf is the host's separator: swap it for
        # ``.`` as RISC OS does; the sidecar keeps the true name.
        child_host_path = host_dirpath / acorn_to_host_filename(child.name)
        if child.is_dir:
            unexported += _export_directory(
                mount,
                child.path,
                child_host_path,
                meta_format=meta_format,
                owner=owner,
                typed_metadata=typed_metadata,
                warn=warn,
                on_exported=on_exported,
            )
            # After its contents, which would otherwise move its mtime on.
            when = export_datestamp(mount, child.path, typed_metadata=typed_metadata)
            if when is not None and child_host_path.is_dir():
                set_host_datestamp(child_host_path, when)
            continue
        try:
            _export_file(
                mount,
                child.path,
                child_host_path,
                child.name,
                meta_format=meta_format,
                owner=owner,
                typed_metadata=typed_metadata,
            )
        except FSError as exc:
            _warn(warn, f"{child.path}: {exc}")
            unexported += 1
            continue
        if on_exported is not None:
            on_exported(child.name)
    return unexported


def _export_file(
    mount, path, host_filepath, filename, *, meta_format, owner, typed_metadata
) -> Path:
    from oaknut.file import export_with_metadata, set_host_datestamp

    data = mount.read_bytes(path)
    if isinstance(mount, AcornMetadata):
        meta = mount.acorn_meta(path)
    else:
        meta = AcornMeta(load_address=None, exec_address=None, access=0)
    lens_typed = typed_metadata
    if lens_typed is None:
        lens_typed = not isinstance(mount, Filetyped) or _typed_by_default(mount)
    written_filepath = export_with_metadata(
        data,
        host_filepath,
        meta,
        meta_format=meta_format,
        owner=owner,
        filename=filename,
        name_encoding=_name_encoding(mount),
        typed_metadata=lens_typed,
    )
    when = export_datestamp(mount, path, typed_metadata=typed_metadata)
    if when is not None:
        set_host_datestamp(written_filepath, when)
    return written_filepath


def export_host_file(
    mount,
    path: str,
    host_filepath: Path,
    *,
    meta_format: MetaFormat | None,
    owner: int = 0,
    typed_metadata: bool | None = None,
) -> Path:
    """Export the file at *path* in *mount* to *host_filepath*.

    As for one file of :func:`export_host_tree`. Returns the path written,
    which differs from *host_filepath* when the metadata is encoded into
    the host filename.
    """
    return _export_file(
        mount,
        path,
        Path(host_filepath),
        mount.stat(path).name,
        meta_format=meta_format,
        owner=owner,
        typed_metadata=typed_metadata,
    )


# -- Import ------------------------------------------------------------------


def import_host_file(
    mount,
    target: str,
    data: bytes,
    meta: AcornMeta,
    *,
    host_filepath: Path | None = None,
    load_address: int | None = None,
    exec_address: int | None = None,
    access_override=None,
    filetype: int | None = None,
    datestamp: datetime | None = None,
    warn: Callable[[str], None] | None = None,
) -> None:
    """Write *data* into *mount* at *target* with the metadata found for it.

    *meta* is what the host side-channels gave (see
    :func:`~oaknut.file.import_with_metadata`); *host_filepath* is the
    host file it came from, whose mtime supplies a datestamp where
    :func:`import_datestamp` allows (``None`` for data with no host file).
    *load_address* / *exec_address* override the metadata's. The access is
    the metadata's when it gives one, else what the write establishes,
    then edited by *access_override*. *filetype* and *datestamp* override
    the type and date.
    """
    _check_typestamp(mount, filetype, datestamp)
    if load_address is not None:
        meta = replace(meta, load_address=load_address)
    if exec_address is not None:
        meta = replace(meta, exec_address=exec_address)
    preserved = import_datestamp(mount, host_filepath, meta) if datestamp is None else None
    mount.write_bytes(target, data)
    if isinstance(mount, AcornMetadata):
        access = mount.acorn_meta(target).access
        if meta.access is not None:
            access = destination_access(mount, meta.access, warn=warn)
        if access_override is not None:
            access = destination_access(mount, access or 0, override=access_override, warn=warn)
        # Addresses the metadata does not give keep what the write
        # established: plain zeros, or a new-file stamp where the
        # filesystem stamps files it creates.
        mount.set_acorn_meta(
            target,
            AcornMeta(
                load_address=meta.load_address,
                exec_address=meta.exec_address,
                access=access,
            ),
        )
    if filetype is not None:
        mount.set_filetype(target, filetype)
    when = datestamp if datestamp is not None else preserved
    if when is not None:
        mount.set_datestamp(target, when)


def import_host_tree(
    mount,
    path: str,
    host_dirpath: Path,
    *,
    meta_formats: Sequence[MetaFormat] | None = None,
    filetype: int | None = None,
    datestamp: datetime | None = None,
    warn: Callable[[str], None] | None = None,
    on_imported: Callable[[str], None] | None = None,
) -> None:
    """Import the host directory *host_dirpath* into *mount* under *path*.

    Metadata is read through *meta_formats* (default: the standard
    cascade). Hidden files and INF sidecars are skipped. On a flat
    catalogue (DFS), files in host subdirectories land in *path* itself.
    Each object keeps a datestamp as :func:`import_datestamp` describes,
    and each directory its host directory's mtime; *filetype* and
    *datestamp* override the type and date of everything written, and a
    filesystem that cannot hold them rejects them before anything is
    written. *on_imported* receives the name of each file written.
    """
    from oaknut.file import DEFAULT_IMPORT_META_FORMATS

    _check_typestamp(mount, filetype, datestamp)
    _import_directory(
        mount,
        path,
        Path(host_dirpath),
        meta_formats=tuple(meta_formats or DEFAULT_IMPORT_META_FORMATS),
        filetype=filetype,
        datestamp=datestamp,
        warn=warn,
        on_imported=on_imported,
    )


def _import_directory(
    mount, path, host_dirpath, *, meta_formats, filetype, datestamp, warn, on_imported
) -> None:
    from oaknut.file import host_datestamp, import_with_metadata

    flat = not isinstance(mount, HierarchicalDirectories)
    for entry in sorted(host_dirpath.iterdir()):
        if entry.name.startswith(".") or entry.suffix.lower() == ".inf":
            continue  # hidden files and INF sidecars
        if entry.is_file():
            _clean, _label, meta = import_with_metadata(
                entry, meta_formats=meta_formats, name_encoding=_name_encoding(mount)
            )
            # Prefer the Acorn name the metadata source carries (an INF
            # filename field, or a filename-encoded name) — it recovers a
            # name the host filename may have transliterated — falling back
            # to the host filename with any encoded suffix stripped.
            host_leaf = host_to_acorn_filename(entry.name.split(",", 1)[0])
            sidecar_leaf = meta.name.rsplit(".", 1)[-1] if meta.name else None
            leaf = sidecar_leaf or host_leaf
            import_host_file(
                mount,
                mount.join(path, leaf),
                entry.read_bytes(),
                meta,
                host_filepath=entry,
                filetype=filetype,
                datestamp=datestamp,
                warn=warn,
            )
            if on_imported is not None:
                on_imported(leaf)
        elif entry.is_dir():
            if flat:
                sub = path  # a flat catalogue gathers files into one directory
            else:
                sub = mount.join(path, host_to_acorn_filename(entry.name))
                when = datestamp
                if when is None and _keeps_host_dates(mount):
                    when = host_datestamp(entry)
                if mount.exists(sub) and mount.stat(sub).is_dir:
                    if when is not None:
                        mount.set_datestamp(sub, when)
                else:
                    mount.make_directory(sub, exist_ok=True, datestamp=when)
            _import_directory(
                mount,
                sub,
                entry,
                meta_formats=meta_formats,
                filetype=filetype,
                datestamp=datestamp,
                warn=warn,
                on_imported=on_imported,
            )


def _check_typestamp(mount, filetype, datestamp) -> None:
    """Refuse a filetype or datestamp override the mount cannot hold."""
    if filetype is not None and not isinstance(mount, Filetyped):
        raise FSError("this filesystem's files carry no filetype", exit_code=ExitCode.OS_FILE)
    if datestamp is not None and not isinstance(mount, Datestamped):
        raise FSError("this filesystem's files carry no datestamp", exit_code=ExitCode.OS_FILE)


def _warn(warn, message: str) -> None:
    if warn is not None:
        warn(message)
