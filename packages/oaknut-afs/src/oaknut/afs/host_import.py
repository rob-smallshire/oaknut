"""Host directory tree → AFS image import.

Phase 18 of the oaknut-afs build. Walks a host-side directory
(optionally resolving per-file metadata via
:mod:`oaknut.file.host_bridge`) and drops every file and sub-dir
into the target AFS region through the public write path.

Mostly used by the ``scripts/build_library_images.py`` helper that
assembles the shipped ``.adl`` assets from
``/Users/rjs/Code/beebium/discs/l3fs/libraries/econet-fs.tar``, but
also usable directly for ad-hoc bulk imports.

Names are filtered to AFS's 10-char character set: any character
forbidden by :class:`oaknut.afs.path.AFSPath` is replaced with
``_`` and the name is truncated to :data:`MAX_NAME_LENGTH`
characters. Files whose sanitised name would collide with an
existing entry in the same directory raise
:class:`AFSHostImportError` unless ``on_collision="skip"``.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from oaknut.afs.access import AFS_ACCESS, AFSAccess
from oaknut.afs.directory import MAX_NAME_LENGTH
from oaknut.afs.exceptions import AFSHostImportError
from oaknut.afs.types import AfsDate
from oaknut.file import Access, AcornMeta
from oaknut.file.host_bridge import import_with_metadata

if TYPE_CHECKING:
    from oaknut.afs.afs import AFS
    from oaknut.afs.path import AFSPath


CollisionPolicy = Literal["error", "skip", "overwrite"]


def _sanitise_name(host_name: str) -> str:
    """Convert a host filename to a valid AFS name."""
    forbidden = set(". :/")
    cleaned = "".join("_" if ch in forbidden else ch for ch in host_name)
    # Strip trailing / leading whitespace or non-printable.
    cleaned = "".join(ch for ch in cleaned if 0x21 <= ord(ch) <= 0x7E)
    if not cleaned:
        cleaned = "UNNAMED"
    return cleaned[:MAX_NAME_LENGTH]


def _meta_to_access(meta: AcornMeta) -> AFSAccess:
    """Convert an :class:`AcornMeta` to an AFS access byte.

    ``AcornMeta.access`` is the canonical attribute byte as read from the
    host sidecar or xattr, translated by the AFS access convention. Falls
    back to ``WR/`` (owner R+W) when no attribute info is present.
    """
    if meta.access is None:
        return AFSAccess.from_string("WR/")
    return AFS_ACCESS.from_canonical(Access(meta.access))


def import_host_tree(
    target: "AFS",
    *,
    source: Path,
    target_path: "AFSPath | None" = None,
    on_collision: CollisionPolicy = "error",
    date: AfsDate | None = None,
) -> None:
    """Pull the host directory at ``source`` into ``target_path``.

    - ``source`` must be an existing directory on the host.
    - ``target_path`` defaults to the AFS root; must be a directory
      (created via ``mkdir`` if it doesn't yet exist).
    - Per-file metadata is resolved through
      :func:`oaknut.file.host_bridge.import_with_metadata` so INF
      sidecars and xattr-based schemes populate load/exec/access
      automatically.
    - Names longer than 10 chars or containing forbidden chars
      (``.``, ``:``, space) are sanitised.
    - Each entry keeps its date: a RISC OS datestamp its metadata
      encodes, else the host modification time (read as UTC). ``date``
      restamps every entry imported instead.
    """
    if target_path is None:
        target_path = target.root
    if not source.is_dir():
        raise AFSHostImportError(f"source {source} is not a directory")
    if target_path.afs is not target:
        raise AFSHostImportError("target_path must be bound to the target AFS handle")

    # Ensure the landing directory exists.
    if not target_path.is_root():
        target_path.mkdir(exist_ok=True)

    for entry in sorted(source.iterdir()):
        name = _sanitise_name(entry.name)
        child_path = target_path / name
        if child_path.exists():
            if on_collision == "error":
                raise AFSHostImportError(f"target {child_path} already exists for host {entry}")
            if on_collision == "skip":
                continue
            if on_collision == "overwrite":
                child_path.unlink()

        if entry.is_dir():
            child_path.mkdir(date=date or _host_date(entry, AcornMeta()))
            import_host_tree(
                target,
                source=entry,
                target_path=child_path,
                on_collision=on_collision,
                date=date,
            )
            continue

        # File: resolve metadata + content.
        clean_path, _label, meta = import_with_metadata(entry)
        data = clean_path.read_bytes()
        load = meta.load_address if meta.load_address is not None else 0
        exec_ = meta.exec_address if meta.exec_address is not None else 0
        access = _meta_to_access(meta)
        child_path.write_bytes(
            data,
            load_address=load,
            exec_address=exec_,
            access=access,
            date=date or _host_date(entry, meta),
        )


def _host_date(host_path: Path, meta: AcornMeta) -> AfsDate:
    """The AFS date for an entry imported from *host_path* with *meta*.

    A RISC OS datestamp *meta* encodes in load/exec wins — a genuine one,
    not the zero date a ``,xxx`` filetype suffix implies — else the host
    modification time. A date AFS cannot represent falls back to today.
    """
    from oaknut.file import host_datestamp
    from oaknut.file.datestamp import RISCOS_EPOCH, decode_datestamp

    when = None
    if meta.load_address is not None:
        when = decode_datestamp(meta.load_address, meta.exec_address)
    if when is None or when == RISCOS_EPOCH:
        when = host_datestamp(host_path)
    try:
        return AfsDate(when.date())
    except ValueError:
        return AfsDate(datetime.date.today())
