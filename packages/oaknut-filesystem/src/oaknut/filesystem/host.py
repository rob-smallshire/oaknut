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

With traditional INF sidecars, the Stardot specification's extra info
fields carry what has no other home, as Disc Image Manager arranges it:

- ``!BOOT``'s sidecar carries the boot option as ``OPT4``;
- an export of a whole disc writes a *drive attribute file* beside the
  export directory (``out.inf`` for ``out``), with ``TITLE`` and ``OPT``;
- each directory of a hierarchical filesystem gets an attribute file
  beside it with its Acorn name, access and (where directories have one)
  ``DIRTITLE``.

Import applies these where the destination can hold them, and checks a
file's ``CRC`` or ``CRC32``, reporting a mismatch to *warn*.
"""

from __future__ import annotations

import binascii
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from oaknut.exception import ExitCode
from oaknut.file import (
    AcornMeta,
    BootOption,
    FSError,
    MetaFormat,
    acorn_to_host_filename,
    export_directory_metadata,
    host_to_acorn_filename,
    import_directory_metadata,
)
from oaknut.filesystem.capabilities import (
    AcornMetadata,
    Bootable,
    Datestamped,
    DirectoryTitled,
    Filetyped,
    HierarchicalDirectories,
    Lens,
    MetadataLensed,
    Titled,
)
from oaknut.filesystem.copy import destination_access
from oaknut.filesystem.exceptions import InvalidTitleError

__all__ = [
    "export_datestamp",
    "export_host_file",
    "export_host_tree",
    "import_datestamp",
    "import_host_file",
    "import_host_tree",
]

#: The name a drive attribute file records for the disc's root.
_DRIVE_NAME = "$"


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
    With :attr:`~oaknut.file.MetaFormat.INF_TRAD`, directories get
    attribute files, ``!BOOT`` carries ``OPT4``, and an export of the root
    writes the drive attribute file beside *host_dirpath* (see the module
    notes).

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
    if meta_format == MetaFormat.INF_TRAD and path == mount.path_root() and host_dirpath.is_dir():
        _export_drive_metadata(mount, host_dirpath)
    return unexported


def _export_drive_metadata(mount, host_dirpath: Path) -> None:
    """Write the drive attribute file beside *host_dirpath*: title and boot option."""
    extras = {}
    if isinstance(mount, Titled):
        extras["TITLE"] = mount.title
    if isinstance(mount, Bootable):
        extras["OPT"] = str(int(mount.boot_option))
    if not extras:
        return
    resolved_dirpath = host_dirpath.resolve()
    if not resolved_dirpath.name:
        return  # the host's own root has nowhere beside it
    access = None
    if isinstance(mount, HierarchicalDirectories) and isinstance(mount, AcornMetadata):
        access = mount.acorn_meta(mount.path_root()).access
    export_directory_metadata(
        resolved_dirpath,
        AcornMeta(access=access, extras=extras),
        filename=_DRIVE_NAME,
        name_encoding=_name_encoding(mount),
    )


def _export_directory_metadata(mount, path: str, name: str, host_dirpath: Path) -> None:
    """Write the attribute file for the exported directory *path*."""
    access = mount.acorn_meta(path).access if isinstance(mount, AcornMetadata) else None
    extras = {}
    if isinstance(mount, DirectoryTitled):
        extras["DIRTITLE"] = mount.directory_title(path)
    export_directory_metadata(
        host_dirpath,
        AcornMeta(access=access, extras=extras),
        filename=name,
        name_encoding=_name_encoding(mount),
    )


def _boot_filepath(mount) -> str | None:
    """The in-image path of the boot file whose sidecar carries ``OPT4``."""
    if not isinstance(mount, Bootable):
        return None
    return mount.join(mount.path_root(), "!BOOT")


def _is_boot_file(mount, path: str) -> bool:
    boot_path = _boot_filepath(mount)
    return boot_path is not None and path.casefold() == boot_path.casefold()


def _export_directory(
    mount, path, host_dirpath, *, meta_format, owner, typed_metadata, warn, on_exported
) -> int:
    from oaknut.file import FSError, set_host_datestamp

    try:
        children = list(mount.iter_entries(path))
    except FSError as exc:
        _warn(warn, _naming(path, exc))
        return 1
    # Made only once the directory has been listed, so one that cannot be
    # read leaves nothing behind.
    host_dirpath.mkdir(parents=True, exist_ok=True)

    unexported = 0
    for child in children:
        # A ``/`` in an Acorn leaf is the host's separator: swap it for
        # ``.`` as RISC OS does; the sidecar keeps the true name. A leaf
        # whose host name could leave *host_dirpath* (``..``, say, from a
        # crafted image) is skipped, with everything beneath it.
        try:
            child_host_path = host_dirpath / acorn_to_host_filename(child.name)
        except FSError as exc:
            _warn(warn, _naming(child.path, exc))
            unexported += 1
            continue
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
            if (
                meta_format == MetaFormat.INF_TRAD
                and isinstance(mount, HierarchicalDirectories)
                and child_host_path.is_dir()
            ):
                _export_directory_metadata(mount, child.path, child.name, child_host_path)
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
            _warn(warn, _naming(child.path, exc))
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
    if _is_boot_file(mount, path):
        meta = replace(meta, extras={**meta.extras, "OPT4": str(int(mount.boot_option))})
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
    the type and date. The metadata's ``CRC`` or ``CRC32`` is checked
    against *data*, and ``OPT4`` on the boot file sets the boot option;
    a mismatch, or an option the disc cannot take, goes to *warn*.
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
    _check_crcs(meta.extras, data, target, warn)
    if "OPT4" in meta.extras and _is_boot_file(mount, target):
        _set_boot_option(mount, meta.extras["OPT4"], f"{target}: OPT4", warn)


#: The CRCs an INF may carry: key, algorithm, hex digits.
_INF_CRCS = (
    ("CRC", lambda data: binascii.crc_hqx(data, 0), 4),
    ("CRC32", binascii.crc32, 8),
)


def _check_crcs(extras, data: bytes, target: str, warn) -> None:
    """Report to *warn* any CRC in *extras* that *data* does not match."""
    for key, algorithm, digits in _INF_CRCS:
        if key not in extras:
            continue
        try:
            expected = int(extras[key], 16)
        except ValueError:
            _warn(warn, f"{target}: unreadable {key} {extras[key]!r}")
            continue
        actual = algorithm(data)
        if expected != actual:
            _warn(
                warn,
                f"{target}: {key} {expected:0{digits}X} does not match the data "
                f"({actual:0{digits}X})",
            )


def _set_boot_option(mount, value: str, source: str, warn) -> None:
    """Set the boot option *value* (decimal text) from *source*, else warn."""
    try:
        option = BootOption(int(value))
    except ValueError:
        _warn(warn, f"{source}: {value!r} is not a boot option")
        return
    try:
        mount.set_boot_option(option)
    except FSError as exc:
        _warn(warn, f"{source}: {exc}")


def _set_title(setter, title: str, source: str, warn) -> None:
    """Apply *title* through *setter*, or warn if the filesystem refuses it."""
    try:
        setter(title)
    except InvalidTitleError as exc:
        _warn(warn, f"{source}: {exc}")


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

    Directory attribute files supply each directory's Acorn name, access
    and ``DIRTITLE``. A drive attribute file beside *host_dirpath* gives
    the disc title and ``OPT`` boot option when *path* is the root, or
    the title of the directory *path* otherwise. A value the destination
    cannot hold is reported to *warn* and skipped.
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
    drive_meta = import_directory_metadata(
        Path(host_dirpath).resolve(), name_encoding=_name_encoding(mount)
    )
    if drive_meta is not None:
        _import_drive_metadata(mount, path, drive_meta, warn)


def _import_drive_metadata(mount, path: str, meta: AcornMeta, warn) -> None:
    """Apply a drive attribute file's title and boot option to *path*."""
    title = meta.extras.get("TITLE", meta.extras.get("DIRTITLE"))
    if path == mount.path_root():
        if title is not None and isinstance(mount, Titled):
            _set_title(mount.set_title, title, "TITLE", warn)
        if "OPT" in meta.extras and isinstance(mount, Bootable):
            _set_boot_option(mount, meta.extras["OPT"], "OPT", warn)
    elif title is not None and isinstance(mount, DirectoryTitled):
        _set_title(lambda t: mount.set_directory_title(path, t), title, f"{path}: TITLE", warn)


def _import_directory_metadata(mount, path: str, meta: AcornMeta, warn) -> None:
    """Apply a directory attribute file's access and title to *path*."""
    if meta.access is not None and isinstance(mount, AcornMetadata):
        access = destination_access(mount, meta.access, warn=warn)
        mount.set_acorn_meta(path, AcornMeta(load_address=None, exec_address=None, access=access))
    title = meta.extras.get("DIRTITLE", meta.extras.get("TITLE"))
    if title is not None and isinstance(mount, DirectoryTitled):
        _set_title(lambda t: mount.set_directory_title(path, t), title, f"{path}: DIRTITLE", warn)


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
            dir_meta = None
            if flat:
                sub = path  # a flat catalogue gathers files into one directory
            else:
                dir_meta = import_directory_metadata(entry, name_encoding=_name_encoding(mount))
                # As for files, the attribute file's name recovers one the
                # host name may have transliterated.
                sidecar_leaf = (
                    dir_meta.name.rsplit(".", 1)[-1] if dir_meta and dir_meta.name else None
                )
                sub = mount.join(path, sidecar_leaf or host_to_acorn_filename(entry.name))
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
            # After its contents, so a lock cannot stand in their way.
            if dir_meta is not None:
                _import_directory_metadata(mount, sub, dir_meta, warn)


def _check_typestamp(mount, filetype, datestamp) -> None:
    """Refuse a filetype or datestamp override the mount cannot hold."""
    if filetype is not None and not isinstance(mount, Filetyped):
        raise FSError("this filesystem's files carry no filetype", exit_code=ExitCode.OS_FILE)
    if datestamp is not None and not isinstance(mount, Datestamped):
        raise FSError("this filesystem's files carry no datestamp", exit_code=ExitCode.OS_FILE)


def _naming(path: str, exc: Exception) -> str:
    """*exc*'s message, led by *path* unless it already names it."""
    message = str(exc)
    return message if message.startswith(f"{path}: ") else f"{path}: {message}"


def _warn(warn, message: str) -> None:
    if warn is not None:
        warn(message)
