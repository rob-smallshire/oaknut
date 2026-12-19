"""Resolve a ``COMPOUND_PATH`` to a mounted partition — the CLI's open path.

Every command routes through :func:`resolve_mount` instead of opening a
specific filing system. It identifies the image by content (via the
``oaknut.filesystem`` coordinator), selects the addressed partition, and
returns a :class:`~oaknut.filesystem.Mount` plus the in-partition path —
importing and branching on no concrete filesystem. A path prefix selects
a *partition* (``afs:``, ``afs.1:``), never a format; ``--filesystem`` /
``--geometry`` force the interpretation.

The mount is currently read-only: the filesystem adapters open over a
private copy of the image bytes, so writes do not persist. Write-back is
added when the mutating commands are migrated.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import click
from oaknut.filesystem import (
    WINCHESTER,
    Geometry,
    Identification,
    Mount,
    Partition,
    Rejection,
    RewritesImage,
    Volume,
    create_filesystem,
    geometry_from_cfg,
    geometry_from_dsc,
    reader_for,
    region_reader,
    survey,
)
from oaknut.filesystem.exceptions import (
    GeometryError,
    VolumeNotFormattedError,
    VolumeRequiredError,
)

from .cli_paths import parse_compound_path
from .console import print_warning

# A partition selector is a lower-case filesystem key, optionally with a
# ``.N`` index, followed by a colon: ``afs:``, ``afs.1:``, ``acorn-dfs:``.
# Acorn in-partition paths start with ``$``, ``^`` or an upper-case
# directory letter, so they never match — keeping the two unambiguous.
_SELECTOR_RE = re.compile(r"^([a-z][a-z0-9-]*(?:\.\d+)?):(.*)$", re.DOTALL)


@dataclass(frozen=True)
class ResolvedMount:
    """A mounted partition and the path addressed within it.

    For a writable mount the underlying reader (a live, file-backed
    mapping) must stay open while the mount is used, so use this as a
    context manager — ``with resolve_mount(spec, writable=True) as rm:``
    — to release the mapping (and flush the OS write-back) on exit. A
    read-only mount holds a private copy, so closing is a harmless no-op.
    """

    mount: Mount
    path: str
    filesystem: str
    partition: str
    image: Path
    #: The geometry the partition was opened with, when known.
    geometry: Geometry | None = None
    #: The volume the path addressed explicitly (a DFS drive such as
    #: ``:2``), or ``None`` when it named none and the first was opened.
    volume: Volume | None = None
    #: The volumes this resolution covers: the one the path named, else
    #: each that is formatted — so a blank back side is left out. A
    #: whole-image command visits each in turn.
    covered_volumes: tuple[Volume, ...] = ()
    _reader: object = None

    @property
    def volumes(self) -> tuple[Volume, ...]:
        """The partition's independently addressable volumes, in order.

        Both sides of a double-sided DFS disc (designated ``:0`` and
        ``:2``); a single, undesignated volume for everything else.
        """
        if self.geometry is None:
            return (Volume("", 0),)
        return tuple(create_filesystem(self.filesystem).volumes(self.geometry))

    def path_on_same_volume(self, inner_path: str) -> str:
        """*inner_path* without any volume designation it starts with.

        For a second path that must lie on the volume this one addressed.
        Raises :class:`click.UsageError` when it designates another.
        """
        if self.geometry is None:
            return inner_path
        filesystem = create_filesystem(self.filesystem)
        surface, _, path = filesystem.split_volume(inner_path, self.geometry)
        opened = self.covered_volumes[0].surface
        if path != inner_path and surface != opened:
            raise click.UsageError(
                f"source and destination must be on the same {filesystem.volume_noun}: "
                f"the source is on "
                f"{filesystem.designation_for(opened, self.geometry)}, the destination on "
                f"{filesystem.designation_for(surface, self.geometry)}"
            )
        return path

    def close(self, *, save: bool = True) -> None:
        """Release the mount and its reader, saving a rewritten image.

        A mount that saves by rewriting its whole image (see
        :class:`~oaknut.filesystem.RewritesImage`) has its new image
        written over the file once everything is closed — unless *save*
        is false, as when the command failed part-way.
        """
        rewritten = None
        if save and self._reader is not None and isinstance(self.mount, RewritesImage):
            rewritten = self.mount.rewritten_image()
        # Order matters: the mount borrows a memoryview over the reader's
        # backing store, so it must release that borrow (close the mount)
        # before the reader closes the mmap — an mmap cannot close while a
        # view it exported is still alive.
        mount_close = getattr(self.mount, "close", None)
        if callable(mount_close):
            mount_close()
        if self._reader is not None:
            self._reader.close()
        if rewritten is not None:
            _replace_file(self.image, rewritten)

    def __enter__(self) -> "ResolvedMount":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close(save=exc_type is None)


def _replace_file(filepath: Path, data: bytes) -> None:
    """Write *data* over *filepath* atomically.

    The bytes go to a temporary file beside it, which then replaces the
    original in one step, so an interrupted write never leaves a
    truncated image.
    """
    temporary_filepath = filepath.with_name(f".{filepath.name}.tmp")
    try:
        temporary_filepath.write_bytes(data)
        os.replace(temporary_filepath, filepath)
    finally:
        temporary_filepath.unlink(missing_ok=True)


def _addressed_volume(filesystem, geometry, surface: int, designated_path: str, in_path: str):
    """The volume *designated_path* named, or ``None`` if it named none.

    ``split_volume`` peels a volume designation (a DFS drive) from the
    path; when it peeled one, the path changed and the volume opened on
    *surface* was addressed explicitly.
    """
    if in_path == designated_path or geometry is None:
        return None
    for volume in filesystem.volumes(geometry):
        if volume.surface == surface:
            return volume
    return None


def split_selector(inner_path: str) -> tuple[str | None, str]:
    """Split a leading ``partition:`` selector from an inner path."""
    match = _SELECTOR_RE.match(inner_path)
    if match is None:
        return None, inner_path
    return match.group(1), match.group(2)


def misplaced_selector(inner_path: str, selectors: list[str]) -> str | None:
    """The selector form *inner_path* was probably meant as, or ``None``.

    A partition selector ends with a colon (``afs:ELITE``). Written with a
    dot instead (``afs.ELITE``) it is a legal path whose first directory
    is named after the partition, so it silently lands in the default
    partition. When *inner_path* starts with one of the image's
    *selectors* followed by a dot (or is exactly one), return the inner
    path with the selector's colon restored. An image with a single
    partition has nothing to confuse, so it never matches.
    """
    if len(selectors) < 2:
        return None
    # Longest first, so "afs.1.X" matches the afs.1 selector, not afs.
    for selector in sorted(selectors, key=len, reverse=True):
        if inner_path == selector:
            return f"{selector}:"
        if inner_path.startswith(f"{selector}."):
            return f"{selector}:{inner_path[len(selector) + 1 :]}"
    return None


def _warn_if_misplaced_selector(inner_path: str, host: Identification) -> None:
    """Warn when *inner_path* looks like a selector written with a dot."""
    selectors = [host.partition.selector] + [
        c.partition.selector for c in host.contained if c.identified
    ]
    suggestion = misplaced_selector(inner_path, selectors)
    if suggestion is not None:
        print_warning(
            f"warning: {inner_path!r} is a path in the default partition that "
            f"starts with a directory named {suggestion.split(':')[0]!r}; "
            f"did you mean {suggestion!r}? A partition selector ends with a colon."
        )


def resolve_mount(
    compound_path: str,
    *,
    writable: bool = False,
    force_filesystem: str | None = None,
    force_geometry: str | None = None,
    force_option: str = "--filesystem",
    whole_image: bool = False,
) -> ResolvedMount:
    """Resolve *compound_path* to a mounted partition and in-partition path.

    Identifies the image by content and mounts the selected partition.
    *force_filesystem* / *force_geometry* override detection;
    *force_option* names the option that sets them, for the hint when
    nothing recognises the image. With
    *writable* the image is opened for writing and the mount's mutations
    reach the file; the returned :class:`ResolvedMount` then owns a live
    mapping and must be used as a context manager so it is released. A
    read-only mount holds a private copy, so the reader is closed at once.

    A path into an image of several formatted volumes (a double-sided DFS
    disc with files on both sides) must name one; otherwise
    :class:`~oaknut.filesystem.VolumeRequiredError` is raised rather than
    guessing the first. A *whole_image* caller, which goes on to visit
    every volume itself (see :attr:`ResolvedMount.volumes`), is given the
    first volume instead.
    """
    outer_filepath, inner_path = parse_compound_path(compound_path)
    selector, in_path = split_selector(inner_path)

    reader = reader_for(outer_filepath, writable=writable)
    try:
        if force_filesystem is not None:
            filesystem = create_filesystem(force_filesystem)
            proposed = filesystem.probe(reader)
            if not isinstance(proposed, Identification):
                proposed = None  # declined; forcing opens it anyway
            geometry = _geometry(
                filesystem, force_geometry, proposed.geometry if proposed else None
            )
            if geometry is None:
                geometry = _geometry_from_sidecar(outer_filepath, filesystem)
            if geometry is None:
                # Forcing means "open it as this even though detection
                # declined"; with no proposed, sidecar or explicit
                # geometry, fall back to the filesystem's default for the
                # extension (.ssd → 80T SS, .adl → ADFS-L, …) so an
                # unrecognised but well-shaped image still opens.
                geometry = filesystem.default_geometry(outer_filepath.suffix.lower())
            if geometry is None:
                raise click.ClickException(
                    f"cannot determine geometry for {force_filesystem} from "
                    f"{outer_filepath.name!r}; pass --geometry "
                    f"(run `disc describe-filesystem {force_filesystem}` for options)"
                )
            ambiguities = _ambiguities(force_geometry, proposed)
            designated_path = in_path
            surface, geometry, in_path = filesystem.split_volume(in_path, geometry, ambiguities)
            volume = _addressed_volume(filesystem, geometry, surface, designated_path, in_path)
            if writable:
                reader = _grown_to_geometry(reader, outer_filepath, geometry)
            region_view = reader
            mount = filesystem.open(reader, geometry, surface=surface)
            chosen_name = partition_name = force_filesystem
        else:
            candidates = _identify_or_explain(outer_filepath, force_option)
            host = candidates[0]
            chosen, region = _select(host, selector)
            if selector is None:
                _warn_if_misplaced_selector(in_path, host)
            filesystem = create_filesystem(chosen.filesystem)
            # A forced geometry describes the whole disc, so it is in the
            # host's terms, and a partition is found by way of it.
            host_geometry = _geometry(
                create_filesystem(host.filesystem), force_geometry, host.geometry
            )
            geometry = host_geometry if region is None else chosen.geometry
            if geometry is None and region is None:
                # The whole-image host's geometry — a hard disc records its
                # CHS only in the .dsc sidecar, not the content. (A reserved
                # partition reads geometry from its own on-disc structure.)
                geometry = _geometry_from_sidecar(outer_filepath, filesystem)
            # The filesystem peels any leading volume designation (a DFS
            # drive) from the path, choosing the surface and — when a
            # non-zero drive disambiguates a length collision — the geometry.
            # Precedence is explicit --geometry > drive-implied > proposed:
            # a forced geometry is pinned, so no ambiguities are offered.
            ambiguities = _ambiguities(force_geometry, chosen)
            designated_path = in_path
            surface, geometry, in_path = filesystem.split_volume(in_path, geometry, ambiguities)
            volume = _addressed_volume(filesystem, geometry, surface, designated_path, in_path)
            if region is None:
                if writable:
                    reader = _grown_to_geometry(reader, outer_filepath, geometry)
                region_view = reader
            else:
                # A reserved region is a logical-sector run of the host;
                # read it through the host geometry (a window on a linear
                # host, de-interleaved on a floppy).
                if force_geometry is not None:
                    _check_geometry_reaches(host_geometry, force_geometry, chosen, region)
                region_view = region_reader(
                    reader, host_geometry, region.start_sector, region.num_sectors
                )
            mount = filesystem.open(region_view, geometry, surface=surface)
            chosen_name = chosen.filesystem
            partition_name = chosen.partition.selector
        if volume is not None:
            covered = (volume,)
        elif geometry is not None:
            covered = tuple(formatted_volumes(filesystem, region_view, geometry))
            if len(covered) > 1 and not whole_image:
                _refuse_unnamed_volume(filesystem, covered, mount, outer_filepath, in_path)
        else:
            covered = (Volume("", 0),)
    except BaseException:
        reader.close()
        raise

    if not writable:
        # The mount holds a private copy; the mapping is no longer needed.
        reader.close()
        return ResolvedMount(
            mount,
            in_path,
            chosen_name,
            partition_name,
            outer_filepath,
            geometry=geometry,
            volume=volume,
            covered_volumes=covered,
        )
    # A writable mount maps the file live; keep the reader open until the
    # caller closes the ResolvedMount.
    return ResolvedMount(
        mount,
        in_path,
        chosen_name,
        partition_name,
        outer_filepath,
        geometry=geometry,
        volume=volume,
        covered_volumes=covered,
        _reader=reader,
    )


def formatted_volumes(filesystem, reader, geometry: Geometry) -> list[Volume]:
    """The volumes at *geometry* that carry a filesystem, in order.

    A double-sided image of a single-sided disc has a blank second side,
    which is skipped. The first volume is always counted: it is the one a
    bare path opens, and opening it reports its own problems.
    """
    found = []
    for index, volume in enumerate(filesystem.volumes(geometry)):
        if index > 0:
            try:
                probe = filesystem.open(reader, geometry, surface=volume.surface)
            except VolumeNotFormattedError:
                continue
            probe_close = getattr(probe, "close", None)
            if callable(probe_close):
                probe_close()
        found.append(volume)
    return found


def _refuse_unnamed_volume(filesystem, volumes, mount, outer_filepath: Path, in_path: str) -> None:
    """Refuse a path that names none of an image's several *volumes*.

    Raises :class:`~oaknut.filesystem.VolumeRequiredError`, offering both
    forms of address for each volume: the volume itself, and the path on
    it.
    """
    path = in_path or f"{mount.default_directory()}…"
    mount_close = getattr(mount, "close", None)
    if callable(mount_close):
        mount_close()
    outer = str(outer_filepath)
    noun = filesystem.volume_noun
    whole = " or ".join(f"{outer}:{filesystem.address(volume)}" for volume in volumes)
    within = " or ".join(f"{outer}:{filesystem.address(volume, path)}" for volume in volumes)
    raise VolumeRequiredError(
        f"{outer} has {len(volumes)} formatted {noun}s; name the {noun}: "
        f"{whole} for the {noun} itself, or {within} for a path on it"
    )


def partition_selectors(outer_filepath: Path, force_option: str = "--filesystem") -> list[str]:
    """Selectors of every identified partition in *outer_filepath*.

    The host partition first, then each identified contained partition
    (``adfs``, ``afs``, ``afs.1`` …) — the names a prefix would address.
    Raises if nothing recognises the image, hinting at *force_option*.
    """
    candidates = _identify_or_explain(outer_filepath, force_option)
    host = candidates[0]
    return [host.partition.selector] + [
        c.partition.selector for c in host.contained if c.identified
    ]


def _select(best: Identification, selector: str | None) -> tuple[Identification, Partition | None]:
    """Pick the addressed partition from the best candidate's tree.

    Returns ``(identification, region)`` where *region* is ``None`` for
    the whole-image (host) partition, or the reserved-region partition to
    window into. A ``None`` *selector* takes the host.
    """
    if selector is None or selector == best.partition.selector:
        return best, None
    for contained in best.contained:
        if contained.identified and contained.partition.selector == selector:
            return contained, contained.partition
    available = [best.partition.selector] + [
        c.partition.selector for c in best.contained if c.identified
    ]
    raise click.ClickException(f"no such partition {selector!r}; available: {', '.join(available)}")


def _geometry(filesystem, force_geometry: str | None, proposed: Geometry | None):
    """The geometry to open with: forced spec, else the proposed one."""
    if force_geometry is None:
        return proposed
    return filesystem.geometry_grammar().parse(force_geometry)


def _check_geometry_reaches(
    geometry: Geometry, force_geometry: str, chosen: Identification, region: Partition
) -> None:
    """Refuse a forced geometry of a disc that ends before *region* does."""
    if region.start_sector + region.num_sectors > geometry.num_sectors:
        raise GeometryError(
            f"geometry {force_geometry!r} is too small for this disc: "
            f"its {chosen.partition.selector} partition ends beyond it"
        )


def _ambiguities(force_geometry: str | None, identification) -> tuple[Geometry, ...]:
    """Geometry ambiguities to offer ``split_volume``, honouring precedence.

    A forced ``--geometry`` pins the layout, so none are offered and a
    drive token inconsistent with it errors. Otherwise the identification's
    own ambiguities are offered, so a non-zero drive may *imply* the
    double-sided reading of a length-ambiguous image.
    """
    if force_geometry is not None or identification is None:
        return ()
    return identification.ambiguities


def _geometry_from_sidecar(outer_filepath: Path, filesystem) -> Geometry | None:
    """The CHS geometry from an adjacent geometry sidecar, if present.

    Only for a *filesystem* that uses hard discs. A sidecar is found by
    name alone, so one beside anything else (``Games.dsc`` next to
    ``Games.zip``) describes some other file, and believing it would have
    a write grow this one to the size of that disc.

    A hard-disc image records its geometry only in a sidecar, so this is
    geometry *resolution* (a separate layer) — identification stays
    content-first. A BeebSCSI/Pi1MHz ``.cfg`` is preferred over a ``.dsc``,
    matching the firmware's own precedence: only the ``.cfg`` carries
    sectors-per-track, so a ``.dsc`` beside it would report the wrong SPT.
    A malformed or missing sidecar is ignored.
    """
    if WINCHESTER not in filesystem.geometry_grammar().kinds:
        return None
    cfg = outer_filepath.with_suffix(".cfg")
    if cfg.is_file():
        try:
            return geometry_from_cfg(cfg.read_text())
        except (GeometryError, OSError, UnicodeDecodeError):
            pass
    dsc = outer_filepath.with_suffix(".dsc")
    if dsc.is_file():
        try:
            return geometry_from_dsc(dsc.read_bytes())
        except (GeometryError, OSError):
            pass
    return None


def _grown_to_geometry(reader, outer_filepath: Path, geometry: Geometry | None):
    """A writable reader over the whole of *geometry*, growing a trimmed image.

    Many writers stop an image at the last file's last byte. Opened short,
    the filesystem pads it in memory, so a write would land in the pad and
    be lost. Writing therefore first grows the file with zeros to the full
    disc, and returns a reader mapping all of it; an image already that
    long (or longer) is returned as it is. Reading never comes here, so an
    image is not modified just by being read.
    """
    if geometry is None or reader.size >= geometry.image_size:
        return reader
    reader.close()
    with open(outer_filepath, "r+b") as image_file:
        image_file.truncate(geometry.image_size)
    return reader_for(outer_filepath, writable=True)


def _identify_or_explain(
    outer_filepath: Path, force_option: str = "--filesystem"
) -> list[Identification]:
    """The candidates for *outer_filepath*; raise, explaining why, if there are none."""
    result = survey(outer_filepath)
    if not result.candidates:
        raise click.ClickException(
            _unrecognised_message(outer_filepath.name, result.rejections, force_option)
        )
    return result.candidates


def _unrecognised_message(
    name: str, rejections: tuple[Rejection, ...], force_option: str = "--filesystem"
) -> str:
    """Say that nothing recognised *name*, and why each filesystem declined it."""
    if not rejections:
        return f"no installed filesystem recognises '{name}' (none are installed)"
    width = max(len(rejection.filesystem) for rejection in rejections) + 1
    reasons = "\n".join(
        f"  {rejection.filesystem + ':':<{width}} {rejection.reason or 'not recognised'}"
        for rejection in rejections
    )
    return (
        f"no installed filesystem recognises '{name}':\n{reasons}\n"
        f"Force one with {force_option} if you know what it is."
    )
