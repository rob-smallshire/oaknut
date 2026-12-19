"""Decide whether two mounted volumes are equivalent to whoever uses them.

A comparison runs in two phases, as a copy does. :func:`take_snapshot`
reads everything a user of a volume can see into a :class:`Snapshot`, and
:func:`compare_snapshots` lists the :class:`Difference`\\ s between two.

What is compared is what the files *are*: names, contents, addresses,
access, dates, titles, boot option and user accounts. What is left out is
how the disc happens to hold them: directory sequence numbers, the free
space and its map, where each file lies, the order things were written in
and the size of the disc. So two discs built by different routes, or by
different versions of a tool, compare equal when nobody using them could
tell them apart, though their bytes differ.

A filetype and datestamp that RISC OS keeps in the load and execution
addresses are compared as a type and a date where the filesystem reads
them so. Attributes that only one of two different filesystems records
are passed over: that the filesystems differ is reported once.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from oaknut.filesystem.capabilities import (
    AcornMetadata,
    Aspect,
    Bootable,
    Datestamped,
    DirectoryTitled,
    Filetyped,
    HierarchicalDirectories,
    Lens,
    MetadataLensed,
    Titled,
    VolumeFact,
    VolumeFacts,
)

__all__ = ["Difference", "Snapshot", "compare_snapshots", "take_snapshot"]

#: Shown in place of a value that should not be displayed.
_HIDDEN = "(hidden)"


@dataclass(frozen=True)
class Difference:
    """One way in which two volumes differ.

    *left* and *right* are the two values as text, empty for the side
    that has nothing there.
    """

    #: The in-image path of the object, or empty for the volume itself.
    path: str
    #: What differs: ``"load"``, ``"access"``, ``"title"`` and so on;
    #: ``"entry"`` for an object only one side has, or that is a file on
    #: one and a directory on the other.
    attribute: str
    left: str
    right: str


@dataclass(frozen=True)
class _Object:
    """A file or directory, with what there is to compare about it."""

    path: str
    name: str
    is_dir: bool
    data: bytes | None = None
    load_address: int | None = None
    exec_address: int | None = None
    access: int | None = None
    #: Set only where load/exec hold a type and date, rather than addresses.
    filetype: int | None = None
    date: datetime | None = None
    date_resolution: timedelta | None = None
    title: str | None = None
    #: A flat catalogue's directory, which is only a prefix on its files.
    is_notional: bool = False
    children: tuple["_Object", ...] = ()

    @property
    def kind(self) -> str:
        return "dir" if self.is_dir else "file"


@dataclass(frozen=True)
class Snapshot:
    """What :func:`take_snapshot` read from a volume. Holds no mount open."""

    filesystem: str
    root: _Object
    #: Whether this is the whole volume rather than one object on it.
    is_whole: bool
    title: str | None = None
    boot_option: Any = None
    facts: dict[str, VolumeFact] = field(default_factory=dict)


def take_snapshot(mount, path: str = "", *, filesystem: str = "") -> Snapshot:
    """Read what there is to compare on *mount*.

    Given a *path* only the file, or the contents of the directory, at
    that path are read; otherwise the whole volume is, with its title,
    boot option and other facts. *filesystem* names the mount's
    filesystem, so that two different ones are told apart.
    """
    root_path = mount.path_root()
    is_whole = path in ("", root_path)
    raw_files: Collection[str] = frozenset()
    facts: dict[str, VolumeFact] = {}
    if isinstance(mount, VolumeFacts):
        facts = {fact.name: fact for fact in mount.volume_facts()}
        raw_files = {name.casefold() for name in mount.files_holding_facts()}

    if is_whole:
        root = _Object(
            path=root_path,
            name="",
            is_dir=True,
            title=_directory_title(mount, root_path),
            children=_children(mount, root_path, raw_files),
        )
    else:
        root = _read_object(mount, mount.stat(path), raw_files)
    return Snapshot(
        filesystem=filesystem,
        root=root,
        is_whole=is_whole,
        title=mount.title if isinstance(mount, Titled) else None,
        boot_option=mount.boot_option if isinstance(mount, Bootable) else None,
        facts=facts,
    )


def _children(mount, path: str, raw_files: Collection[str]) -> tuple[_Object, ...]:
    return tuple(_read_object(mount, entry, raw_files) for entry in mount.iter_entries(path))


def _directory_title(mount, path: str) -> str | None:
    return mount.directory_title(path) if isinstance(mount, DirectoryTitled) else None


def _read_object(mount, entry, raw_files: Collection[str]) -> _Object:
    path = entry.path
    if entry.is_dir and not isinstance(mount, HierarchicalDirectories):
        return _Object(
            path=path,
            name=entry.name,
            is_dir=True,
            is_notional=True,
            children=_children(mount, path, raw_files),
        )
    attributes: dict[str, Any] = {}
    if isinstance(mount, AcornMetadata):
        meta = mount.acorn_meta(path)
        attributes.update(
            load_address=meta.load_address, exec_address=meta.exec_address, access=meta.access
        )
    if isinstance(mount, Datestamped) and _has_date_apart_from_addresses(mount):
        attributes.update(date=mount.datestamp(path), date_resolution=mount.datestamp_resolution)
    elif isinstance(mount, Datestamped) and _reads_addresses_as_type_and_date(mount):
        filetype = mount.filetype(path)
        if filetype is not None:
            attributes.update(
                filetype=filetype,
                date=mount.datestamp(path),
                date_resolution=mount.datestamp_resolution,
            )
    if entry.is_dir:
        attributes["title"] = _directory_title(mount, path)
        attributes["children"] = _children(mount, path, raw_files)
    elif path.casefold() not in raw_files:
        attributes["data"] = mount.read_bytes(path)
    return _Object(path=path, name=entry.name, is_dir=entry.is_dir, **attributes)


def _has_date_apart_from_addresses(mount) -> bool:
    return not isinstance(mount, Filetyped)


def _reads_addresses_as_type_and_date(mount) -> bool:
    return isinstance(mount, MetadataLensed) and mount.metadata_lens is Lens.TYPE_DATE


def compare_snapshots(
    left: Snapshot, right: Snapshot, *, ignore: Collection[Aspect] = ()
) -> list[Difference]:
    """Every difference between two snapshots, in path order.

    An object on one side alone is reported once, by itself: what is in
    a directory the other side lacks is not listed too. Names are matched
    as Acorn filing systems match them, whatever their case, and a
    difference of case is then reported as one of *name*. An attribute
    in *ignore* is not compared.

    Where either snapshot is of a single object, two files are compared
    whatever their names, and two directories by their contents alone.
    """
    return list(_compare(left, right, frozenset(ignore)))


def _compare(left: Snapshot, right: Snapshot, ignore: frozenset[Aspect]) -> Iterator[Difference]:
    if left.filesystem != right.filesystem and Aspect.FILESYSTEM not in ignore:
        yield Difference("", "filesystem", left.filesystem, right.filesystem)
    if left.is_whole and right.is_whole:
        yield from _compare_volumes(left, right, ignore)
    if left.root.is_dir != right.root.is_dir:
        yield Difference(left.root.path, "entry", left.root.kind, right.root.kind)
    elif left.root.is_dir:
        yield from _compare_children(left.root, right.root, ignore)
    else:
        yield from _compare_attributes(left.root, right.root, ignore)


def _compare_volumes(
    left: Snapshot, right: Snapshot, ignore: frozenset[Aspect]
) -> Iterator[Difference]:
    if Aspect.TITLES not in ignore:
        titles = (left.title, right.title)
        root_titles = (left.root.title, right.root.title)
        if None not in titles and left.title != right.title:
            yield Difference("", "title", left.title, right.title)
        # On an 8-bit ADFS disc these are one and the same.
        if None not in root_titles and root_titles != titles and len(set(root_titles)) > 1:
            yield Difference(left.root.path, "directory title", *root_titles)
    if (
        Aspect.BOOT_OPTION not in ignore
        and None not in (left.boot_option, right.boot_option)
        and left.boot_option != right.boot_option
    ):
        yield Difference(
            "", "boot option", _boot_text(left.boot_option), _boot_text(right.boot_option)
        )
    if left.filesystem != right.filesystem:
        return  # facts are each filesystem's own
    for name in dict.fromkeys([*left.facts, *right.facts]):
        ours, theirs = left.facts.get(name), right.facts.get(name)
        fact = ours or theirs
        if fact.aspect in ignore or (
            fact.about and not (fact.about in left.facts and fact.about in right.facts)
        ):
            continue
        values = tuple("" if each is None else each.value for each in (ours, theirs))
        if values[0] != values[1]:
            yield Difference("", name, *((_HIDDEN, _HIDDEN) if fact.is_secret else values))


def _compare_children(
    left: _Object, right: _Object, ignore: frozenset[Aspect]
) -> Iterator[Difference]:
    for ours, theirs in _pair_by_name(left.children, right.children):
        if ours is None or theirs is None:
            yield from _unmatched(ours, theirs)
        elif ours.is_dir != theirs.is_dir:
            yield Difference(ours.path, "entry", ours.kind, theirs.kind)
        else:
            if ours.name != theirs.name:
                yield Difference(ours.path, "name", ours.name, theirs.name)
            yield from _compare_attributes(ours, theirs, ignore)
            if ours.is_dir:
                yield from _compare_children(ours, theirs, ignore)


def _pair_by_name(
    left: tuple[_Object, ...], right: tuple[_Object, ...]
) -> list[tuple[_Object | None, _Object | None]]:
    """Pair objects by exact name, then whatever is left regardless of case."""
    pairs: list[tuple[_Object | None, _Object | None]] = []
    unpaired_left = list(left)
    unpaired_right = list(right)
    for key in (str, str.casefold):
        candidates = {key(each.name): each for each in unpaired_right}
        still_unpaired = []
        for ours in unpaired_left:
            theirs = candidates.pop(key(ours.name), None)
            if theirs is None:
                still_unpaired.append(ours)
            else:
                pairs.append((ours, theirs))
                unpaired_right.remove(theirs)
        unpaired_left = still_unpaired
    pairs += [(ours, None) for ours in unpaired_left]
    pairs += [(None, theirs) for theirs in unpaired_right]
    return sorted(pairs, key=lambda pair: (pair[0] or pair[1]).name.casefold())


def _unmatched(ours: _Object | None, theirs: _Object | None) -> Iterator[Difference]:
    present = ours or theirs
    if present.is_notional:
        for child in present.children:
            yield from _unmatched(*((child, None) if ours else (None, child)))
        return
    yield Difference(
        present.path, "entry", ours.kind if ours else "", theirs.kind if theirs else ""
    )


def _compare_attributes(
    left: _Object, right: _Object, ignore: frozenset[Aspect]
) -> Iterator[Difference]:
    def differ(attribute: str, as_text) -> Iterator[Difference]:
        values = (getattr(left, attribute), getattr(right, attribute))
        if None not in values and values[0] != values[1]:
            name = attribute.removesuffix("_address")
            yield Difference(left.path, name, as_text(values[0]), as_text(values[1]))

    if Aspect.CONTENTS not in ignore and None not in (left.data, right.data):
        yield from _compare_contents(left, right)

    both_typed = left.filetype is not None and right.filetype is not None
    if Aspect.ADDRESSES not in ignore:
        if both_typed:
            yield from differ("filetype", lambda value: f"&{value:03X}")
        else:
            yield from differ("load_address", _address_text)
            yield from differ("exec_address", _address_text)
    if Aspect.DATES not in ignore and _dates_are_comparable(left, right, both_typed):
        yield from _compare_dates(left, right)
    if Aspect.ACCESS not in ignore and None not in (left.access, right.access):
        if left.access != right.access:
            yield Difference(left.path, "access", *_access_texts(left.access, right.access))
    if Aspect.TITLES not in ignore and None not in (left.title, right.title):
        if left.title != right.title:
            yield Difference(left.path, "directory title", left.title, right.title)


def _compare_contents(left: _Object, right: _Object) -> Iterator[Difference]:
    ours, theirs = left.data, right.data
    if len(ours) != len(theirs):
        yield Difference(left.path, "length", str(len(ours)), str(len(theirs)))
    elif ours != theirs:
        offset = next(i for i, (a, b) in enumerate(zip(ours, theirs)) if a != b)
        yield Difference(
            left.path,
            "contents",
            f"&{ours[offset]:02X} at offset &{offset:X}",
            f"&{theirs[offset]:02X} at offset &{offset:X}",
        )


def _dates_are_comparable(left: _Object, right: _Object, both_typed: bool) -> bool:
    """Whether each date stands apart from the addresses already compared."""
    if left.date is None or right.date is None:
        return False
    return both_typed or (left.filetype is None and right.filetype is None)


def _compare_dates(left: _Object, right: _Object) -> Iterator[Difference]:
    days_only = max(left.date_resolution, right.date_resolution) >= timedelta(days=1)

    def as_text(when: datetime) -> str:
        return when.date().isoformat() if days_only else when.isoformat(timespec="milliseconds")

    ours, theirs = as_text(left.date), as_text(right.date)
    if ours != theirs:
        yield Difference(left.path, "date", ours, theirs)


def _address_text(address: int) -> str:
    return f"&{address:08X}"


def _access_texts(left: int, right: int) -> tuple[str, str]:
    from oaknut.file import format_access_text

    texts = (format_access_text(left), format_access_text(right))
    if texts[0] != texts[1]:
        return texts
    # The usual form leaves some bits out, so show the value as well.
    return (f"{texts[0]} (&{left:02X})", f"{texts[1]} (&{right:02X})")


def _boot_text(option: Any) -> str:
    return getattr(option, "name", None) or str(option)
