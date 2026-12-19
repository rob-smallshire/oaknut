"""Click command-line interface for the unified disc tool.

Provides a single ``disc`` / ``oaknut-disc`` entry point for working
with Acorn DFS, ADFS, and AFS disc images. See ``docs/dev/cli-design.md``
for the design rationale.
"""

from __future__ import annotations

import functools
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import click
from asyoulikeit import ByAudience
from asyoulikeit.cli import (
    describe_formatter_command,
    describe_report_command,
    list_formatters_command,
    list_reports_command,
    report_output,
)
from exit_codes import ExitCode
from natsort import natsort_keygen, ns
from oaknut.cli import (
    SECTOR_SIZE,
    MetaFormatChoice,
    address_cell,
    bytes_cell,
    contributed_commands,
    datestamp_cell,
    filetype_cell,
    kv_table,
    size_cell,
    text_cell,
    use_plain_help,
)
from oaknut.file.exceptions import FSError
from oaknut.filesystem import Aspect

from . import __version__
from .cli_identify import (
    describe_filesystem_command,
    identify_command,
    list_filesystems_command,
)
from .cli_paths import parse_compound_path
from .mount import partition_selectors, resolve_mount, split_selector

# Natural, case-insensitive ordering for directory listings (``ls`` and
# ``tree``). Display only — it never reorders what a command writes, just
# how entries are shown, so a flat DFS catalogue's storage order does not
# leak into the human-facing listing.
_natural_name_key = natsort_keygen(alg=ns.IGNORECASE)

# ---------------------------------------------------------------------------
# Alias-aware Click group
# ---------------------------------------------------------------------------

_ALIASES: dict[str, str] = {}


class AliasGroup(click.Group):
    """Click group that supports star-prefixed Acorn aliases and applies
    the :func:`oaknut.exception.handled_errors` boundary around every
    subcommand.

    Wrapping at the group means every command is automatically wrapped
    once — there is no need for a per-command ``@handled_errors``
    decorator (the visning-style boilerplate). A group-level
    ``--debug`` flag opts into re-raising :class:`DataError` /
    :class:`ConfigurationError` after they have been printed, so a
    developer running ``disc --debug ...`` still sees the full Python
    traceback.
    """

    def _resolve_alias(self, cmd_name: str) -> str | None:
        """Look up an alias, case-insensitively."""
        canonical = _ALIASES.get(cmd_name)
        if canonical is not None:
            return canonical
        return _ALIASES.get(cmd_name.upper())

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        # Try exact match first.
        rv = click.Group.get_command(self, ctx, cmd_name)
        if rv is not None:
            return rv
        # Try alias lookup (case-insensitive).
        canonical = self._resolve_alias(cmd_name)
        if canonical is not None:
            return click.Group.get_command(self, ctx, canonical)
        return None

    def resolve_command(self, ctx: click.Context, args: list[str]):
        # Override to allow aliases to appear in help / error messages.
        cmd_name = args[0] if args else None
        if cmd_name:
            canonical = self._resolve_alias(cmd_name)
            if canonical is not None:
                args = [canonical] + args[1:]
        return super().resolve_command(ctx, args)

    def invoke(self, ctx: click.Context):
        from oaknut.exception import handled_errors

        from .console import print_error

        debug = bool(ctx.params.get("debug", False))
        with handled_errors(print_error, debug=debug):
            return super().invoke(ctx)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """List commands without aliases to keep --help clean."""
        commands = []
        for subcommand in self.list_commands(ctx):
            if subcommand.startswith("*"):
                continue
            cmd = self.commands.get(subcommand)
            if cmd is None:
                continue
            help_text = cmd.get_short_help_str(limit=formatter.width)
            commands.append((subcommand, help_text))

        if commands:
            with formatter.section("Commands"):
                formatter.write_dl(commands)


def _alias(acorn_name: str, unix_name: str) -> None:
    """Register an Acorn star-alias mapping."""
    _ALIASES[acorn_name] = unix_name


def _format_access(access) -> str:
    """Format a wire-form ``oaknut.file.Access`` for display.

    The mounts expose access canonically as a wire-form byte (each
    filesystem maps its own on-disc layout to it — AFS included, issue
    #12), so the CLI formats one representation through the wire renderer.
    """
    from oaknut.file import format_access_text

    return format_access_text(access)


# ---------------------------------------------------------------------------
# DFS format detection (extension + file size)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Click group
# ---------------------------------------------------------------------------


@click.group(cls=AliasGroup)
@click.version_option(version=__version__, prog_name="disc")
@click.option(
    "--debug",
    is_flag=True,
    default=False,
    help=(
        "Re-raise DataError / ConfigurationError after printing them, "
        "so the full Python traceback is visible. For development; "
        "users should leave this off."
    ),
)
def cli(debug: bool) -> None:
    """Work with Acorn DFS, ADFS, and AFS disc images."""
    # The flag is consumed by AliasGroup.invoke before the subcommand
    # runs; the callback body is intentionally empty.


# "format" is overloaded in this CLI — disc formats (ssd, dsd, adfs-hard, ...)
# are distinct from output formats (display, tsv, json) — so the formatter-
# introspection commands take unambiguous long names.
cli.add_command(list_formatters_command(), name="list-report-formats")
cli.add_command(describe_formatter_command(), name="describe-report-format")

# Companion pair: discover the reports each @report_output command produces.
cli.add_command(list_reports_command(), name="list-reports")
cli.add_command(describe_report_command(), name="describe-report")

# Content-based identification: `identify` answers "what is this image?",
# and the list/describe pair introspects the filesystems it can recognise.
cli.add_command(identify_command(), name="identify")
cli.add_command(list_filesystems_command(), name="list-filesystems")
cli.add_command(describe_filesystem_command(), name="describe-filesystem")


def _force_option_pair(func, *, prefix: str = "", image: str = "the image"):
    """Add a ``--{prefix}filesystem`` / ``--{prefix}geometry`` override pair.

    The options reach the command as ``{prefix}force_filesystem`` /
    ``{prefix}force_geometry`` keywords (with ``-`` in *prefix* as ``_``).
    """
    keyword = prefix.replace("-", "_")
    func = click.option(
        f"--{prefix}filesystem",
        f"{keyword}force_filesystem",
        default=None,
        metavar="NAME",
        help=(
            f"Open {image} as this filesystem instead of identifying it by "
            "content (e.g. acorn-dfs, adfs), for an image detection rejects. "
            "Writing to an image that is not really that filesystem can "
            "damage it. Run `disc list-filesystems` for the installed names."
        ),
    )(func)
    func = click.option(
        f"--{prefix}geometry",
        f"{keyword}force_geometry",
        default=None,
        metavar="SPEC",
        help=(
            f"Pin {image}'s physical geometry when forcing a filesystem on an "
            "extension that implies none (a preset like 80t-ds, or a "
            "parameterised form). Run `disc describe-filesystem NAME` for a "
            "filesystem's geometries."
        ),
    )(func)
    return func


def force_options(func):
    """Add the ``--filesystem`` / ``--geometry`` interpretation overrides.

    Content-based identification is the default, but a command may be
    handed an image that no installed filesystem recognises (a
    non-standard catalogue, a raw dump). These options bypass detection:
    ``--filesystem`` names the filesystem to open the image as, and
    ``--geometry`` pins the physical layout when the extension cannot
    imply one. Both feed :func:`resolve_mount`'s forcing path; a command
    receives them as ``force_filesystem`` / ``force_geometry`` keywords.
    """
    return _force_option_pair(func)


def source_dest_force_options(func):
    """Add ``--source-*`` and ``--dest-*`` overrides for a multi-image command.

    Each side of a copy is forced independently; the command receives
    ``source_force_filesystem`` / ``source_force_geometry`` and
    ``dest_force_filesystem`` / ``dest_force_geometry`` keywords.
    """
    func = _force_option_pair(func, prefix="source-", image="the source image(s)")
    return _force_option_pair(func, prefix="dest-", image="the destination image")


def _compare_force_options(func):
    """Add ``--left-*`` and ``--right-*`` overrides for ``disc compare``."""
    func = _force_option_pair(func, prefix="left-", image="LEFT")
    return _force_option_pair(func, prefix="right-", image="RIGHT")


#: How to read the 32-bit load/exec fields for display. On most Acorn
#: filesystems they can double as a RISC OS filetype and datestamp (the
#: ``&FFF`` marker in the top of the load address), but that marker overlaps
#: genuine addresses (the ``&FFFFxxxx`` host convention, the ``&FFFFFFFF``
#: sentinel), so the reading cannot be chosen per file from the bytes alone.
#: ``auto`` (the default) follows the filing system's own preference — DFS and
#: the 8-bit ADFS shapes present addresses, the Arthur/RISC OS ADFS shapes
#: present a filetype and datestamp — while ``addresses`` and ``type-date``
#: force one reading. It never changes the stored bytes: the inspection
#: commands use it for display, and ``get``/``export`` to decide whether
#: ``--meta-format filename-riscos`` writes a ``,xxx`` filetype suffix. The
#: ``OAKNUT_DISC_METADATA_LENS`` environment variable sets the default across
#: commands.
_METADATA_LENS_CHOICES = ("auto", "addresses", "type-date")

_metadata_lens_option = click.option(
    "--metadata-lens",
    type=click.Choice(_METADATA_LENS_CHOICES),
    default="auto",
    show_default=True,
    envvar="OAKNUT_DISC_METADATA_LENS",
    help=(
        "How to read the load/exec fields: 'addresses' shows the raw load and "
        "exec addresses; 'type-date' decodes a RISC OS filetype and datestamp "
        "from them; 'auto' follows the filing system's own preference. "
        "Settable via OAKNUT_DISC_METADATA_LENS."
    ),
)

#: Deprecated alias, retained so existing scripts and the
#: ``OAKNUT_DISC_RAW_ADDRESSES`` environment variable keep working. Superseded
#: by ``--metadata-lens=addresses``; hidden from help.
_raw_addresses_option = click.option(
    "--raw-addresses",
    is_flag=True,
    default=False,
    hidden=True,
    envvar="OAKNUT_DISC_RAW_ADDRESSES",
    help="Deprecated alias for --metadata-lens=addresses.",
)


def _address_digits(mount) -> dict:
    """The hex-digit widths for *mount*'s load/exec addresses, as ``address_cell`` kwargs.

    ``address_hex_digits`` is the minimum width (six on DFS, as MOS prints;
    eight on the 32-bit filing systems). ``address_max_hex_digits``, when a
    mount declares it, caps what humans see: DFS shows the low three bytes
    of an ``&FFFFxxxx`` I/O-processor address, as ``*INFO`` does.
    """
    return {
        "min_digits": getattr(mount, "address_hex_digits", 6),
        "max_digits": getattr(mount, "address_max_hex_digits", None),
    }


def _resolve_metadata_lens(metadata_lens: str, raw_addresses: bool, mount):
    """Resolve the effective display lens for a mount.

    ``auto`` defers to the mount's declared :class:`~oaknut.filesystem.Lens`,
    falling back to ``ADDRESSES`` when it declares none (or keeps its
    datestamp outside load/exec, as AFS does). The deprecated
    ``--raw-addresses`` maps to ``addresses`` and warns.
    """
    from oaknut.filesystem import Lens, MetadataLensed

    if raw_addresses:
        click.echo(
            "warning: --raw-addresses (and OAKNUT_DISC_RAW_ADDRESSES) is deprecated; "
            "use --metadata-lens=addresses.",
            err=True,
        )
        if metadata_lens == "type-date":
            raise click.UsageError("--raw-addresses conflicts with --metadata-lens=type-date.")
        return Lens.ADDRESSES
    explicit = {"addresses": Lens.ADDRESSES, "type-date": Lens.TYPE_DATE}.get(metadata_lens)
    if explicit is not None:
        return explicit
    # "auto": defer to the filing system, falling back to addresses when it
    # declares no lens (or keeps its datestamp outside load/exec, as AFS does).
    return mount.metadata_lens if isinstance(mount, MetadataLensed) else Lens.ADDRESSES


# ---------------------------------------------------------------------------
# Inspection commands
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.option(
    "-H",
    "--access-byte",
    "show_access_byte",
    is_flag=True,
    help="Show the raw access byte as two hex digits alongside the symbolic form.",
)
@_metadata_lens_option
@_raw_addresses_option
@force_options
@report_output(reports={"entries": "Directory entries with load/exec/length/attributes."})
def ls(
    compound_path: str,
    show_access_byte: bool,
    metadata_lens: str,
    raw_addresses: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
):
    """List directory contents (Acorn alias: *CAT).

    Accepts a ``COMPOUND_PATH`` (the in-image ``INNER_PATH`` is optional and defaults to the root).
    """
    from asyoulikeit import Audience, Overflow
    from asyoulikeit.tabular_data import Importance, Report, Reports, TableContent
    from oaknut.file import Access
    from oaknut.filesystem import (
        AcornMetadata,
        Datestamped,
        Filetyped,
        FreeSpace,
        Lens,
        Titled,
    )

    resolved = resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    mount = resolved.mount
    lens = _resolve_metadata_lens(metadata_lens, raw_addresses, mount)
    target = resolved.path or mount.path_root()

    if not mount.exists(target):
        raise click.ClickException(f"path not found: {target}")

    entry = mount.stat(target)
    if not entry.is_dir:
        # Single file — echo the bare name, pipe-friendly (no header).
        click.echo(entry.name)
        return None

    title_str = mount.title if isinstance(mount, Titled) else ""
    table_title = resolved.image.name
    if title_str:
        table_title += f" — {title_str}"
    # Parentheses, not brackets: the report title is rendered through
    # Rich, which would silently consume ``[name]`` as console markup.
    table_title += f" ({resolved.filesystem})"
    # The disc title may carry control characters; render them as control
    # pictures for humans while machine formatters keep the raw heading
    # (asyoulikeit collapses a ByAudience title per audience).
    table_title = text_cell(table_title)

    description = f"Free: {mount.free_bytes():,} bytes" if isinstance(mount, FreeSpace) else None

    table = TableContent(title=table_title, description=description)
    # A filename is atomic: wrapping one costs a whole extra row and, on a
    # DFS disc whose names may contain spaces, splits it where no split
    # belongs. Neighbouring Acorn names differ in their tails as often as
    # their heads, so elide from the middle and keep both ends.
    table.add_column("name", "Name", header=True, overflow=Overflow.ELIDE_MIDDLE)
    # ``type`` discriminates rows so the length column can carry bytes for
    # files and an entry count for directories unambiguously.
    table.add_column("type", "Type")
    # Load/exec are display-focused; drop them from TSV by default so the
    # piped view stays concise. --detailed restores them. The metadata
    # columns vanish from the human view when empty across the whole
    # listing (a DFS disc has no filetype/datestamp; an all-typed ADFS
    # listing has no real load/exec) so a dead column never costs width;
    # machine formatters keep them for a stable schema.
    _OMIT = {Audience.HUMAN}
    table.add_column("load", "Load", importance=Importance.DETAIL, omit_if_empty_for=_OMIT)
    table.add_column("exec", "Exec", importance=Importance.DETAIL, omit_if_empty_for=_OMIT)
    # A filetype-stamped file shows its type and datestamp here instead of
    # the load/exec they encode; other filesystems leave these blank.
    table.add_column("filetype", "Filetype", importance=Importance.DETAIL, omit_if_empty_for=_OMIT)
    table.add_column(
        "datestamp", "Datestamp", importance=Importance.DETAIL, omit_if_empty_for=_OMIT
    )
    table.add_column("length", "Length")
    table.add_column("attr", "Attr")
    if show_access_byte:
        table.add_column("hex", "Hex")

    # The type-date reading decodes a filetype/datestamp from load/exec and
    # conceals the raw pair; the addresses reading shows the pair verbatim.
    typed_view = lens is Lens.TYPE_DATE
    has_acorn = isinstance(mount, AcornMetadata)
    # A filetype is only ever an encoding *in* the load/exec pair, so being
    # Filetyped is exactly what makes those addresses concealable and marks a
    # datestamp as load/exec-derived (and thus lens-governed). A mount whose
    # datestamp lives outside load/exec (AFS's native date) is not Filetyped,
    # so its addresses stay real and its date shows under either lens.
    encodes_in_load_exec = isinstance(mount, Filetyped)
    has_datestamp = isinstance(mount, Datestamped)
    # Load/exec field width: DFS shows six hex digits (MOS), ADFS/AFS/ZIP
    # eight (the full 32-bit field, as RISC OS *Info does).
    addr_digits = _address_digits(mount)
    for child in sorted(mount.iter_entries(target), key=lambda e: _natural_name_key(e.name)):
        if child.is_dir:
            # A directory's datestamp follows the same lens as a file's: RISC
            # OS stamps directories too, and AFS dates them natively.
            dir_datestamp_str = ""
            if has_datestamp and (typed_view or not encodes_in_load_exec):
                when = mount.datestamp(child.path)
                if when is not None:
                    dir_datestamp_str = datestamp_cell(when, mount.datestamp_resolution)
            row = {
                "name": text_cell(child.name),
                "type": "dir",
                "load": "",
                "exec": "",
                "filetype": "",
                "datestamp": dir_datestamp_str,
                "length": sum(1 for _ in mount.iter_entries(child.path)),
                "attr": "",
            }
            if show_access_byte:
                row["hex"] = ""
            table.add_row(**row)
            continue
        load_cell = exec_cell = attr_str = hex_cell = ""
        filetype_str: object = ""
        datestamp_str = ""
        meta = mount.acorn_meta(child.path) if has_acorn else None
        # Decode filetype/datestamp first, so the load/exec concealment can
        # key off whether we actually decoded one to show in their place.
        # Filetype is only ever load/exec-derived, so it belongs to the
        # type-date reading.
        filetype = mount.filetype(child.path) if encodes_in_load_exec and typed_view else None
        if filetype is not None:
            filetype_str = filetype_cell(filetype)
        # A load/exec-derived datestamp follows the lens; a native one (AFS)
        # is shown under either reading, and never conceals the real address.
        derived_when = None
        if has_datestamp and (typed_view or not encodes_in_load_exec):
            when = mount.datestamp(child.path)
            if when is not None:
                datestamp_str = datestamp_cell(when, mount.datestamp_resolution)
                if encodes_in_load_exec:
                    derived_when = when
        if meta is not None:
            # Conceal the pair only when a filetype or a load/exec-derived
            # datestamp was decoded to replace it. A coincidental marker on a
            # plain address (a load == exec module address, which RISC OS
            # FileSwitch reads as an address) decodes to neither, so its real
            # load/exec stay visible rather than blanking the row.
            conceal = (
                typed_view
                and encodes_in_load_exec
                and (filetype is not None or derived_when is not None)
            )
            load_cell = address_cell(meta.load_address, conceal=conceal, **addr_digits)
            exec_cell = address_cell(meta.exec_address, conceal=conceal, **addr_digits)
            if meta.access is not None:
                attr_str = _format_access(Access(meta.access))
                hex_cell = f"0x{int(meta.access):02X}"
        row = {
            "name": text_cell(child.name),
            "type": "file",
            "load": load_cell,
            "exec": exec_cell,
            "filetype": filetype_str,
            "datestamp": datestamp_str,
            "length": child.length,
            "attr": attr_str,
        }
        if show_access_byte:
            row["hex"] = hex_cell
        table.add_row(**row)

    return Reports(entries=Report(data=table))


_alias("*CAT", "ls")


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.option(
    "--depth",
    type=click.IntRange(1),
    default=None,
    help="Limit the tree to DEPTH levels below the root; a directory whose "
    "contents fall beyond the limit is shown with an ellipsis.",
)
@force_options
@report_output(reports={"tree": "Hierarchical directory listing."})
def tree(
    compound_path: str,
    depth: int | None,
    force_filesystem: str | None,
    force_geometry: str | None,
):
    """Display recursive directory tree.

    Accepts a ``COMPOUND_PATH`` (the in-image ``INNER_PATH`` is optional and defaults to the root).
    With no ``INNER_PATH``, both sides of a double-sided DFS disc are
    shown, each under the drive that addresses it (``:0``, ``:2``).
    """
    from asyoulikeit.tabular_data import Report, Reports
    from asyoulikeit.tree_data import TreeContent

    _outer_filepath, path = parse_compound_path(compound_path)

    # The root node carries the image name visibly now that asyoulikeit
    # 0.5.1 drops the Rich-table chrome around single-column trees —
    # setting a TreeContent title would duplicate it.
    tc = TreeContent()
    # No overflow policy: a single-column tree renders as bare art, which
    # asyoulikeit emits without consulting the terminal width at all, so
    # declaring one here would say more than it delivers.
    tc.add_column("name", "Name", header=True)

    if path:
        # Explicit path (possibly with a partition prefix) — that subtree only.
        resolved = resolve_mount(
            compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
        )
        mount = resolved.mount
        target = resolved.path or mount.path_root()
        if not mount.exists(target):
            raise click.ClickException(f"path not found: {target or '$'}")
        entry = mount.stat(target)
        root = tc.add_root(name=text_cell(entry.name or resolved.image.name))
        if entry.is_dir:
            _attach_children_mount(mount, target, root, remaining=depth)
    else:
        _build_tree_whole_image(compound_path, tc, force_filesystem, force_geometry, depth=depth)

    return Reports(tree=Report(data=tc))


def _build_tree_whole_image(
    compound_path: str,
    tc,
    force_filesystem: str | None,
    force_geometry: str | None,
    *,
    depth: int | None = None,
) -> None:
    """Populate *tc* with one root per image, labelled partitions beneath.

    Each identified partition is mounted through the coordinator and its
    root contents attached; the partition label is its selector (``adfs``,
    ``afs``, …). A single-partition image folds its contents straight
    under the image root with no partition label. A forced filesystem
    bypasses partition discovery — the whole image is the one mount.
    """
    outer_filepath, _ = parse_compound_path(compound_path)
    image_root = tc.add_root(name=outer_filepath.name)
    if force_filesystem is not None:
        force = {"force_filesystem": force_filesystem, "force_geometry": force_geometry}
        _attach_volumes(compound_path, force, image_root, depth)
        return
    selectors = partition_selectors(outer_filepath)
    multi = len(selectors) > 1
    for selector in selectors:
        parent = image_root.add_child(name=selector) if multi else image_root
        _attach_volumes(f"{outer_filepath}:{selector}:", {}, parent, depth)


def _attach_volumes(compound_path: str, force: dict, parent, depth: int | None) -> None:
    """Attach each volume *compound_path* covers beneath *parent*.

    A partition of several formatted volumes (both sides of a DFS disc)
    gets a node per volume, named by the designation that addresses it;
    a sole volume's contents attach straight to *parent*.
    """
    for volume, resolved, label in _volume_mounts(compound_path, force):
        node = parent.add_child(name=volume.designation) if label else parent
        mount = resolved.mount
        _attach_children_mount(mount, mount.path_root(), node, remaining=depth)


def _attach_children_mount(
    mount, path: str, parent_tree_node, *, remaining: int | None = None
) -> None:
    """Attach every entry under *path* in *mount*, recursing into directories.

    Siblings are shown in natural, case-insensitive order, matching ``ls``.
    *remaining* caps how many more levels are expanded (``None`` is
    unlimited); a directory whose contents fall beyond the limit gets a
    single ``…`` child so the truncation is visible.
    """
    for child in sorted(mount.iter_entries(path), key=lambda e: _natural_name_key(e.name)):
        node = parent_tree_node.add_child(name=text_cell(child.name))
        if not child.is_dir:
            continue
        if remaining is None:
            _attach_children_mount(mount, child.path, node, remaining=None)
        elif remaining > 1:
            _attach_children_mount(mount, child.path, node, remaining=remaining - 1)
        elif any(True for _ in mount.iter_entries(child.path)):
            node.add_child(name=text_cell("…"))


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@report_output(
    reports={
        "disc": (
            "Physical envelope (geometry + total size). Emitted only on a "
            "multi-partition disc (ADFS + AFS), where it carries information "
            "distinct from each partition. Single-partition images fold "
            "this content into ``partition_1``."
        ),
        "partition_1": (
            "First partition's summary. Stands alone (carrying the disc "
            "geometry) on a single-partition image; on a partitioned disc "
            "it is the host slice and ``disc`` carries the geometry."
        ),
        "partition_2": (
            "Second partition (AFS on a partitioned disc; also the report "
            "name when an ``afs:`` prefix scopes the view to that half)."
        ),
        "volume_1": (
            "First volume of a multi-volume single partition — side ``:0`` "
            "of a double-sided DFS disc."
        ),
        "volume_2": "Second volume — side ``:2`` of a double-sided DFS disc.",
        "file": "Per-file metadata when the path denotes a file.",
    }
)
@_metadata_lens_option
@_raw_addresses_option
@force_options
def stat(
    compound_path: str,
    metadata_lens: str,
    raw_addresses: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
):
    """Disc summary (no path) or file metadata (with path). Alias: *INFO.

    With no in-partition path, summarises the disc by walking its
    partition structure: a ``disc`` envelope plus one block per
    partition on a partitioned disc, or a single block otherwise. With a
    path, reports that file's metadata.

    Accepts a ``COMPOUND_PATH`` (the in-image ``INNER_PATH`` is optional and defaults to the root).
    """
    from asyoulikeit import Audience
    from asyoulikeit.tabular_data import Report, Reports, TableContent
    from oaknut.file import Access
    from oaknut.filesystem import AcornMetadata, Datestamped, Filetyped, Lens

    from .mount import split_selector

    outer_filepath, inner_path = parse_compound_path(compound_path)
    _selector, bare = split_selector(inner_path)

    if not bare:
        return _stat_disc(compound_path, outer_filepath, force_filesystem, force_geometry)

    resolved = resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    mount = resolved.mount
    if not resolved.path and resolved.volume is not None:
        # Only a volume was addressed (``image::2``): summarise that side.
        return _stat_volume(resolved)
    bare = resolved.path
    if not mount.exists(bare):
        raise click.ClickException(f"path not found: {bare}")
    entry = mount.stat(bare)

    tc = TableContent(title=text_cell(entry.name), present_transposed=True)
    tc.add_column("name", "Name", header=True)
    row: dict = {"name": text_cell(entry.name)}
    if isinstance(mount, AcornMetadata) and not entry.is_dir:
        lens = _resolve_metadata_lens(metadata_lens, raw_addresses, mount)
        typed_view = lens is Lens.TYPE_DATE
        # Only a Filetyped mount's load/exec are ever an encoding to conceal;
        # its datestamp is load/exec-derived and lens-governed. A native
        # datestamp (AFS) belongs to a non-Filetyped mount and always shows,
        # alongside the real addresses. Mirrors the ls listing.
        encodes_in_load_exec = isinstance(mount, Filetyped)
        meta = mount.acorn_meta(bare)
        # Decode filetype/datestamp first, so concealment can key off whether
        # one was decoded to replace the addresses (mirrors the ls listing).
        filetype = mount.filetype(bare) if encodes_in_load_exec and typed_view else None
        when = (
            mount.datestamp(bare)
            if isinstance(mount, Datestamped) and (typed_view or not encodes_in_load_exec)
            else None
        )
        derived_when = when if (when is not None and encodes_in_load_exec) else None
        # Conceal the pair only when we have a filetype or load/exec-derived
        # datestamp to show instead — a coincidental marker on a plain address
        # (load == exec) decodes to neither and keeps its addresses visible.
        stamped = (
            typed_view
            and encodes_in_load_exec
            and (filetype is not None or derived_when is not None)
        )
        # Declare every metadata field for a stable machine schema; the
        # human view drops whichever are empty for this file (a stamped
        # file's load/exec, or filetype/datestamp on a filesystem that has
        # none), mirroring the ls listing.
        _omit = {Audience.HUMAN}
        addr_digits = _address_digits(mount)
        tc.add_column("load", "Load", omit_if_empty_for=_omit)
        row["load"] = address_cell(meta.load_address, conceal=stamped, **addr_digits)
        tc.add_column("exec", "Exec", omit_if_empty_for=_omit)
        row["exec"] = address_cell(meta.exec_address, conceal=stamped, **addr_digits)
        tc.add_column("filetype", "Filetype", omit_if_empty_for=_omit)
        row["filetype"] = filetype_cell(filetype) if filetype is not None else ""
        tc.add_column("datestamp", "Datestamp", omit_if_empty_for=_omit)
        row["datestamp"] = (
            datestamp_cell(when, mount.datestamp_resolution) if when is not None else ""
        )
        tc.add_column("length", "Length")
        row["length"] = entry.length
        tc.add_column("attr", "Attr")
        row["attr"] = _format_access(Access(meta.access)) if meta.access is not None else ""
    else:
        if entry.is_dir and isinstance(mount, Datestamped):
            # A directory carries no filetype or addresses to show, but it
            # does carry a datestamp: RISC OS stamps directories, and AFS
            # dates them natively. Same lens rule as a file's datestamp.
            lens = _resolve_metadata_lens(metadata_lens, raw_addresses, mount)
            when = (
                mount.datestamp(bare)
                if lens is Lens.TYPE_DATE or not isinstance(mount, Filetyped)
                else None
            )
            tc.add_column("datestamp", "Datestamp", omit_if_empty_for={Audience.HUMAN})
            row["datestamp"] = (
                datestamp_cell(when, mount.datestamp_resolution) if when is not None else ""
            )
        tc.add_column("length", "Length")
        row["length"] = entry.length
    tc.add_column("dir", "Dir")
    row["dir"] = "yes" if entry.is_dir else "no"
    tc.add_row(**row)
    return Reports(file=Report(data=tc))


_alias("*INFO", "stat")


def _stat_volume(resolved):
    """Summarise the one volume *resolved* addressed, as ``_stat_disc`` would."""
    from asyoulikeit.tabular_data import Report, Reports

    position = resolved.volumes.index(resolved.volume) + 1
    block = _partition_block(resolved.mount, f"Drive {resolved.volume.designation}", geometry=True)
    return Reports({f"volume_{position}": Report(data=block)})


def _stat_disc(
    compound_path: str,
    outer_filepath: Path,
    force_filesystem: str | None = None,
    force_geometry: str | None = None,
):
    """Summarise a disc by navigating its partition structure.

    A single-partition image yields one ``partition_1`` block carrying
    everything (title, geometry where the filesystem has it, size, free,
    boot). A partitioned disc (ADFS + AFS) yields a ``disc`` envelope
    (the host's physical geometry + total size) plus one block per
    partition; the partition sizes sum to the disc (issue #7). An
    explicit partition prefix scopes the view to that one partition,
    keyed by its position (``afs:`` → ``partition_2``). A forced
    filesystem bypasses partition discovery — the whole image is a
    single ``partition_1``.
    """
    from asyoulikeit.tabular_data import Report, Reports
    from oaknut.filesystem import PhysicalGeometry

    from .mount import split_selector

    if force_filesystem is not None:
        force = {"force_filesystem": force_filesystem, "force_geometry": force_geometry}
        sections = {}
        for position, (volume, resolved, label) in enumerate(
            _volume_mounts(compound_path, force), start=1
        ):
            if not label:
                block = _partition_block(resolved.mount, force_filesystem.upper(), geometry=True)
                return Reports(partition_1=Report(data=block))
            block = _partition_block(resolved.mount, f"Drive {volume.designation}", geometry=True)
            sections[f"volume_{position}"] = Report(data=block)
        return Reports(sections)

    selector, _ = split_selector(parse_compound_path(compound_path)[1])
    selectors = partition_selectors(outer_filepath)

    if selector is not None:
        # Scoped to one partition — a single block keyed by its position.
        index = selectors.index(selector) if selector in selectors else 0
        resolved = resolve_mount(compound_path)
        block = _partition_block(resolved.mount, selector.upper(), geometry=True)
        return Reports({f"partition_{index + 1}": Report(data=block)})

    if len(selectors) == 1:
        # A single partition may still expose several volumes — a
        # double-sided DFS disc is two independent sides. List one block
        # per volume, titled by the designation that addresses it (``:0`` /
        # ``:2``); a sole undesignated volume keeps the flat summary.
        # A blank back side is not a volume, so it is left out.
        sections = {}
        for position, (volume, resolved, label) in enumerate(
            _volume_mounts(f"{outer_filepath}:{selectors[0]}:", {}), start=1
        ):
            if not label:
                block = _partition_block(resolved.mount, selectors[0].upper(), geometry=True)
                return Reports(partition_1=Report(data=block))
            block = _partition_block(resolved.mount, f"Drive {volume.designation}", geometry=True)
            sections[f"volume_{position}"] = Report(data=block)
        return Reports(sections)

    # Multi-partition: a disc envelope (host geometry) then one block per
    # partition, with cylinder ranges accumulated from each slice's size.
    sections: dict = {}
    host = resolve_mount(f"{outer_filepath}:{selectors[0]}:").mount
    disc_geometry = host.disc_geometry() if isinstance(host, PhysicalGeometry) else None
    if disc_geometry is not None:
        sections["disc"] = Report(data=_disc_envelope(disc_geometry))
    spc = disc_geometry.sectors_per_cylinder if disc_geometry else None

    running_cylinder = 0
    for position, selector_name in enumerate(selectors, start=1):
        mount = (
            host
            if selector_name == selectors[0]
            else resolve_mount(f"{outer_filepath}:{selector_name}:").mount
        )
        range_text = None
        if spc:
            cylinders = (mount.size_bytes() // SECTOR_SIZE) // spc
            range_text = f"cylinders {running_cylinder}-{running_cylinder + cylinders - 1}"
            running_cylinder += cylinders
        block = _partition_block(
            mount, f"Partition {position}: {selector_name.upper()}", range_text=range_text
        )
        sections[f"partition_{position}"] = Report(data=block)
    return Reports(sections)


def _disc_envelope(geometry):
    """The ``disc`` envelope block: physical geometry and total size."""
    return kv_table(
        "Disc",
        [
            ("geometry", "Geometry", geometry.label),
            ("size", "Size", size_cell(geometry.total_sectors)),
        ],
    )


def _partition_block(mount, title: str, *, geometry: bool = False, range_text: str | None = None):
    """A per-partition summary block assembled from the mount's capabilities.

    *geometry* folds the disc geometry into a single-partition block;
    *range_text* gives the cylinder range on a partitioned disc.
    """
    from oaknut.filesystem import (
        Bootable,
        FreeSpace,
        HierarchicalDirectories,
        PhysicalGeometry,
        Sized,
        StatusReporting,
        Titled,
    )

    pairs: list[tuple[str, str, object]] = []
    if isinstance(mount, Titled) and mount.title:
        pairs.append(("title", "Title", text_cell(mount.title)))
    if isinstance(mount, StatusReporting):
        notes = mount.status_notes()
        if notes:
            pairs.append(("notes", "Notes", "; ".join(notes)))
    if geometry and isinstance(mount, PhysicalGeometry):
        pairs.append(("geometry", "Geometry", mount.disc_geometry().label))
    if range_text is not None:
        pairs.append(("range", "Range", range_text))
    if isinstance(mount, Sized):
        pairs.append(("size", "Size", size_cell(mount.size_bytes() // SECTOR_SIZE)))
    if isinstance(mount, FreeSpace):
        pairs.append(("free", "Free", size_cell(mount.free_bytes() // SECTOR_SIZE)))
    if isinstance(mount, Bootable):
        boot = mount.boot_option
        pairs.append(("boot_option", "Boot option", f"{boot.name} ({boot.value})"))
    if not isinstance(mount, HierarchicalDirectories):
        # A flat catalogue. DFS nests files one level under directory letters
        # ($, A, …); ROMFS lists files directly at the root. Count generically:
        # a root file counts as one, a root directory counts its children.
        files = 0
        for entry in mount.iter_entries(mount.path_root()):
            if entry.is_dir:
                files += sum(1 for _ in mount.iter_entries(entry.path))
            else:
                files += 1
        pairs.append(("files", "Files", files))
    return kv_table(title, pairs)


# size_cell / address_cell / kv_table now live in oaknut.cli (imported at
# the top), so both the generic commands here and the filesystem-contributed
# ones render output through them without a dependency cycle.


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@force_options
def cat(compound_path: str, force_filesystem: str | None, force_geometry: str | None) -> None:
    """Dump file contents to stdout as raw bytes.

    Accepts a ``COMPOUND_PATH``.

    Use :command:`disc type` for Acorn text files — this command
    writes bytes verbatim, so files using Acorn ``\\r`` line endings
    will render unreadably on a Unix terminal.
    """
    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    resolved = resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    mount = resolved.mount
    target = resolved.path or mount.path_root()
    if not mount.exists(target):
        raise FSError(f"path not found: {target}", exit_code=ExitCode.OS_FILE)
    if mount.stat(target).is_dir:
        raise FSError(f"'{target}' is a directory", exit_code=ExitCode.OS_FILE)
    sys.stdout.buffer.write(mount.read_bytes(target))


# ---------------------------------------------------------------------------
# type — display a text file with line-ending translation
# ---------------------------------------------------------------------------

_LINE_ENDING_PATTERN = re.compile(rb"\r\n|\r|\n")
_LINE_ENDING_TARGETS: dict[str, bytes] = {
    "lf": b"\n",
    "crlf": b"\r\n",
    "cr": b"\r",
}


def _translate_line_endings(data: bytes, mode: str) -> bytes:
    """Rewrite any of ``\\r\\n``, ``\\r``, ``\\n`` in *data* to the *mode* target.

    ``mode`` is ``"host"``, ``"lf"``, ``"crlf"``, ``"cr"``, or
    ``"keep"``.  ``"host"`` resolves to ``\\r\\n`` on Windows and
    ``\\n`` elsewhere.  ``"keep"`` returns the data unchanged.
    """
    if mode == "keep":
        return data
    if mode == "host":
        target = b"\r\n" if os.name == "nt" else b"\n"
    else:
        target = _LINE_ENDING_TARGETS[mode]
    return _LINE_ENDING_PATTERN.sub(target, data)


@cli.command(name="type")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.option(
    "--line-endings",
    "-l",
    type=click.Choice(["host", "lf", "crlf", "cr", "keep"], case_sensitive=False),
    default="host",
    show_default=True,
    help=(
        "Translate line endings to: host = LF on macOS/Linux, CRLF on Windows; "
        "lf/crlf/cr = force a specific style; keep = no translation."
    ),
)
@force_options
def type_(
    compound_path: str,
    line_endings: str,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Display a text file with line endings translated for the host.

    Accepts a ``COMPOUND_PATH``.

    Acorn text files terminate lines with ``\\r`` (carriage return).
    Dumped raw to a Unix terminal each line overwrites the previous,
    so the file appears blank.  This command translates ``\\r``,
    ``\\n`` and ``\\r\\n`` to the host's native line ending by
    default; override with ``--line-endings``.

    Acorn alias: *TYPE.
    """
    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    resolved = resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    mount = resolved.mount
    target = resolved.path or mount.path_root()
    if not mount.exists(target):
        raise FSError(f"path not found: {target}", exit_code=ExitCode.OS_FILE)
    if mount.stat(target).is_dir:
        raise FSError(f"'{target}' is a directory", exit_code=ExitCode.OS_FILE)
    data = _translate_line_endings(mount.read_bytes(target), line_endings.lower())
    sys.stdout.buffer.write(data)


_alias("*TYPE", "type")


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@report_output(reports={"matches": "Paths matching the wildcard pattern."})
@force_options
def find(compound_path: str, force_filesystem: str | None, force_geometry: str | None):
    """Find files matching a wildcard pattern.

    Accepts an ``OUTER_PATH`` (lists every file) or a ``COMPOUND_PATH``
    whose ``INNER_PATH`` is the wildcard pattern, in the filesystem's own
    wildcard syntax (see ``disc describe-filesystem``).

    Accepts the same ``adfs:`` / ``afs:`` / ``dfs:`` prefixes as
    every other command to scope the search to a single partition.
    Without a prefix, partitioned hard-disc images (ADFS + AFS) are
    searched in their entirety and each result is emitted with the
    partition prefix that would feed back into a follow-up command
    unchanged.  Single-partition images emit bare paths, unchanged
    from earlier behaviour.

    Both sides of a double-sided DFS disc are searched, and each result
    carries the drive that reaches it (``:2.$.ELITE``); a pattern naming
    a side (``image::2.*``) searches that side alone.
    """
    from asyoulikeit import Overflow
    from asyoulikeit.tabular_data import Report, Reports, TableContent

    from .mount import split_selector

    outer_filepath, pattern = parse_compound_path(compound_path)
    if not pattern:
        raise click.UsageError("PATTERN is required")
    selector, bare_pattern = split_selector(pattern)

    if selector is not None:
        # An explicit prefix scopes the search to that one partition; the
        # mount resolution validates it ("no such partition" otherwise).
        selectors = [selector]
        emit_prefix = True
    elif force_filesystem is not None:
        # Forcing opens the image as one filesystem, without identifying
        # its partitions; search that one mount.
        selectors = [""]
        emit_prefix = False
    else:
        # No prefix: search every identified partition. A multi-partition
        # image labels each hit with its selector so a result feeds back
        # into a follow-up command unchanged; a single-partition image
        # keeps bare paths.
        selectors = partition_selectors(outer_filepath)
        emit_prefix = len(selectors) > 1

    force = {"force_filesystem": force_filesystem, "force_geometry": force_geometry}
    rows: list[dict] = []
    for sel in selectors:
        # Each formatted side of a double-sided disc is searched in turn,
        # unless the pattern names one; its results carry the designation.
        scope = f"{outer_filepath}:{sel}:{bare_pattern}" if sel else compound_path
        for volume, resolved, _label in _volume_mounts(scope, force):
            mount = resolved.mount
            prefix = f"{sel}:" if emit_prefix else ""

            def address(path, resolved=resolved, volume=volume, prefix=prefix):
                return prefix + volume_address(resolved, volume, path)

            _find_recursive(mount, mount.path_root(), resolved.path, address, rows)

    table = TableContent(title="matches")
    # A matched path is atomic and often long; elide it rather than wrap.
    table.add_column("path", "Path", header=True, overflow=Overflow.ELIDE_MIDDLE)
    for row in rows:
        table.add_row(**row)
    return Reports(matches=Report(data=table))


def _find_recursive(mount, path: str, pattern: str, address, rows: list[dict]) -> None:
    """Walk *mount* from *path*, collecting entries matching *pattern*.

    *address* turns a path on *mount* into the path emitted — bare on a
    single-partition, single-volume image, otherwise prefixed with the
    ``adfs:`` / ``afs:`` selector or ``:2`` drive that reaches it — so
    every row is directly consumable by a follow-up command.
    """
    matcher = _matcher(mount)
    for child in mount.iter_entries(path):
        if matcher.matches(pattern, child.name) or matcher.matches(pattern, child.path):
            rows.append({"path": address(child.path)})
        if child.is_dir:
            _find_recursive(mount, child.path, pattern, address, rows)


_FOR_EACH_MODES = ("content", "inner-path", "compound-path", "materialise")


@cli.command(name="for-each")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("command_argv", nargs=-1, required=True, metavar="-- COMMAND...")
@click.option(
    "--mode",
    type=click.Choice(_FOR_EACH_MODES),
    default="content",
    show_default=True,
    help=(
        "How each file is presented to the command. See the command "
        "description above for what each choice does."
    ),
)
@report_output(
    reports={"results": "Per-file capture: path and the command's stdout, one row per match."}
)
@force_options
def for_each(
    compound_path: str,
    command_argv: tuple[str, ...],
    mode: str,
    force_filesystem: str | None,
    force_geometry: str | None,
):
    """Run a command for each file matching an inner-path pattern.

    Use ``--`` to separate ``disc``'s options from the command's, so
    flags meant for the command are not interpreted by ``for-each``:

    \b
        disc for-each 'img:*' -- md5sum

    The ``--mode`` option picks one of four ways to present each file
    to the command:

    - ``--mode content`` (the default) pipes the file's bytes to the
      command's standard input. The shape for ``md5sum``,
      ``sha256sum``, ``xxd`` and other tools that read stdin.

    - ``--mode inner-path`` passes the file's in-image path as a string
      — ``$.HELLO`` on DFS, ``$.Docs.Readme`` on a ZIP, whatever the
      filesystem's syntax. For tools that want a path for logging,
      templating, or filtering by name.

    - ``--mode compound-path`` passes the full ``OUTER_PATH:INNER_PATH``, so the
      rest of the ``disc`` CLI itself can act per file — ``disc cat``,
      ``disc lock``, ``disc set-load`` and so on.

    - ``--mode materialise`` writes the file's bytes to a host temp
      file and passes that host path. For tools that only take real
      files (``file(1)``, image viewers, emulators).

    For every mode except ``content``, a per-file value has to reach
    the command somewhere. By default it is appended as the last
    argument (the same rule ``find -exec`` uses). Include the literal
    ``{}`` token in the command's args to put the value somewhere else
    — every ``{}`` is replaced per file by the value ``--mode``
    selected.

    The search recurses into subdirectories by default and skips
    directories (they have no content to operate on). The ``adfs:`` /
    ``afs:`` / ``acorn-dfs:`` partition selector scopes the search;
    without one, every identified partition is searched and each result
    is emitted with the selector that addresses it. Both sides of a
    double-sided DFS disc are searched in the same way, each result
    carrying its drive (``:2.$.ELITE``), unless the pattern names a side.
    """
    from asyoulikeit.tabular_data import Report, Reports, TableContent

    from .mount import split_selector

    outer_filepath, pattern = parse_compound_path(compound_path)
    if not pattern:
        raise click.UsageError("PATTERN is required")
    selector, bare_pattern = split_selector(pattern)

    if selector is not None:
        selectors = [selector]
        emit_prefix = True
    elif force_filesystem is not None:
        # Forcing opens the image as one filesystem; search that one mount.
        selectors = [""]
        emit_prefix = False
    else:
        selectors = partition_selectors(outer_filepath)
        emit_prefix = len(selectors) > 1

    force = {"force_filesystem": force_filesystem, "force_geometry": force_geometry}
    rows: list[dict] = []
    for sel in selectors:
        # Each formatted side of a double-sided disc is visited in turn,
        # unless the pattern names one. The command runs while that side's
        # mount is open, since it reads the matched files.
        scope = f"{outer_filepath}:{sel}:{bare_pattern}" if sel else compound_path
        for volume, resolved, _label in _volume_mounts(scope, force):
            mount = resolved.mount
            prefix = f"{sel}:" if emit_prefix else ""

            def address(path, resolved=resolved, volume=volume, prefix=prefix):
                return prefix + volume_address(resolved, volume, path)

            matches: list[tuple[str, object, str]] = []
            _collect_matches(mount, mount.path_root(), resolved.path, address, matches)
            rows.extend(_for_each_run(outer_filepath, matches, list(command_argv), mode))

    from asyoulikeit import Audience, Overflow

    table = TableContent(title="results")
    table.add_column("path", "Path", header=True, overflow=Overflow.ELIDE_MIDDLE)
    # When no matched command produced any stdout the column is empty for
    # the whole run; drop it from the human view, keep it for machines.
    table.add_column("output", "Output", omit_if_empty_for={Audience.HUMAN})
    for row in rows:
        table.add_row(**row)
    return Reports(results=Report(data=table))


def _collect_matches(mount, path: str, pattern: str, address, out: list) -> None:
    """Walk *mount* from *path*, appending (display_path, mount, real_path) for file matches.

    Files only — directories have no content to operate on; descend into
    them but never act on them.
    """
    matcher = _matcher(mount)
    for child in mount.iter_entries(path):
        if not child.is_dir and (
            matcher.matches(pattern, child.name) or matcher.matches(pattern, child.path)
        ):
            out.append((address(child.path), mount, child.path))
        if child.is_dir:
            _collect_matches(mount, child.path, pattern, address, out)


def _for_each_run(outer_filepath, matches: list, command_argv: list[str], mode: str) -> list[dict]:
    """Run the per-file command for each match in the chosen *mode*.

    Returns a list of result rows (each ``{"path": ..., "output": ...}``).
    For ``temp-file`` mode the materialised files live in a single
    ``TemporaryDirectory`` whose cleanup covers normal *and* exceptional
    exits.
    """
    import subprocess
    import tempfile

    rows: list[dict] = []
    if mode == "materialise":
        with tempfile.TemporaryDirectory(prefix="oaknut-for-each-") as tmp:
            tmp_dir = Path(tmp)
            for idx, (display_path, mount, real_path) in enumerate(matches):
                host_path = _materialise(mount.read_bytes(real_path), tmp_dir, real_path, idx)
                argv = _substitute(command_argv, str(host_path))
                result = subprocess.run(argv, capture_output=True)
                rows.append({"path": display_path, "output": _trim(result.stdout)})
        return rows

    for display_path, mount, real_path in matches:
        if mode == "content":
            argv = command_argv
            stdin = mount.read_bytes(real_path)
        elif mode == "inner-path":
            argv = _substitute(command_argv, display_path)
            stdin = None
        elif mode == "compound-path":
            argv = _substitute(command_argv, f"{outer_filepath}:{display_path}")
            stdin = None
        else:  # pragma: no cover — the Choice option blocks anything else
            raise click.ClickException(f"unknown for-each mode: {mode!r}")
        result = subprocess.run(argv, input=stdin, capture_output=True)
        rows.append({"path": display_path, "output": _trim(result.stdout)})
    return rows


def _substitute(argv: list[str], value: str) -> list[str]:
    """Replace every ``{}`` in *argv* with *value*; append it if there is none."""
    if any("{}" in arg for arg in argv):
        return [arg.replace("{}", value) for arg in argv]
    return [*argv, value]


def _trim(stdout: bytes) -> str:
    """Decode a captured stdout and strip a single trailing newline."""
    return stdout.decode("utf-8", errors="replace").rstrip("\n")


def _materialise(content: bytes, tmp_dir: Path, source_path: str, ordinal: int) -> Path:
    """Write *content* to a sanitised file under *tmp_dir*, return its path.

    The basename keeps a recognisable trace of *source_path* (the leaf
    name with everything but ``[A-Za-z0-9._-]`` replaced by ``_``) so
    output from commands that echo their argument is readable, and
    prefixes it with an ordinal so two matches sharing a leaf name in
    different parents do not collide.
    """
    import re

    leaf = source_path.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
    safe_leaf = re.sub(r"[^A-Za-z0-9._-]", "_", leaf) or "file"
    target = tmp_dir / f"{ordinal:04d}-{safe_leaf}"
    target.write_bytes(content)
    return target


@cli.command(name="materialise")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("command_argv", nargs=-1, required=True, metavar="-- COMMAND...")
@force_options
def materialise(
    compound_path: str,
    command_argv: tuple[str, ...],
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Materialise one file to a host temp file, run a command on it, clean up.

    The single-file primitive behind ``for-each --mode materialise``:
    read the in-image file's bytes, write them to a host temp file,
    substitute ``{}`` in the command's args with that path (or append
    the path if no ``{}`` is present), run the command, then remove the
    temp file — even if the command fails.

    Use it to point a host-native tool at an in-image file without
    extracting it manually:

    \b
        disc materialise 'img:$.IMG' -- xdg-open {}
        disc materialise 'img:$.PROG' -- ./run-emulator {}
        disc materialise 'img:$.HELLO' -- file {}

    The command's stdout, stderr and exit code pass through unchanged.
    """
    import subprocess
    import sys
    import tempfile

    outer_filepath, inner_path = parse_compound_path(compound_path)
    if not inner_path:
        raise click.UsageError("INNER_PATH is required (e.g. img:$.HELLO)")

    with resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    ) as resolved:
        mount = resolved.mount
        if not mount.exists(resolved.path):
            raise FSError(f"path not found: {resolved.path}", exit_code=ExitCode.OS_FILE)
        if mount.stat(resolved.path).is_dir:
            raise FSError(
                f"cannot materialise a directory: {resolved.path}",
                exit_code=ExitCode.OS_FILE,
            )
        content = mount.read_bytes(resolved.path)

    with tempfile.TemporaryDirectory(prefix="oaknut-materialise-") as tmp:
        host_path = _materialise(content, Path(tmp), resolved.path, 0)
        argv = _substitute(list(command_argv), str(host_path))
        result = subprocess.run(argv)
        if result.returncode != 0:
            sys.exit(result.returncode)


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@report_output(
    reports={
        "map": (
            "The sector matrix: one cell per sector, . free and █ used. "
            "Cosmetic, so produced only for the display format."
        ),
        "summary": "Total and free sector counts, the number of free regions and the largest.",
        "regions": "One row per free region: its start sector and length in sectors.",
    }
)
@force_options
def freemap(compound_path: str, force_filesystem: str | None, force_geometry: str | None):
    """Show the free-space map as a sector matrix.

    Accepts a ``COMPOUND_PATH``; a partition prefix scopes the map to that
    partition. Each cell is one sector — ``.`` free, ``█`` used — laid
    out in rows sized to the terminal. A summary and the list of free
    regions follow; with ``--as tsv`` or ``--as json`` only those two are
    produced, as the matrix carries nothing the regions don't.

    Sectors are counted in the partition's own sector size.
    """
    import shutil

    from asyoulikeit.scalar_data import ScalarContent
    from asyoulikeit.tabular_data import Report, Reports, TableContent
    from oaknut.filesystem import FreeMap

    with resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    ) as resolved:
        mount = resolved.mount
        if not isinstance(mount, FreeMap):
            raise click.ClickException(f"{resolved.filesystem} provides no free-space map")
        data = mount.free_map()

    lengths = [length for _, length in data.free_regions]
    summary = kv_table(
        "Free space",
        [
            ("total_sectors", "Sectors", data.total_sectors),
            ("free_sectors", "Free", sum(lengths)),
            ("regions", "Regions", len(lengths)),
            ("largest_region", "Largest", max(lengths, default=0)),
        ],
    )

    regions = TableContent(title="Free regions")
    regions.add_column("start_sector", "Start", header=True)
    regions.add_column("length_sectors", "Length")
    for start, length in data.free_regions:
        regions.add_row(start_sector=start, length_sectors=length)

    sections = {}
    if click.get_current_context().params.get("as_format") == "display":
        width = shutil.get_terminal_size((80, 24)).columns
        matrix = "\n".join(["Legend: █ = used, . = free", "", *_render_free_map_lines(data, width)])
        sections["map"] = Report(data=ScalarContent(matrix))
    sections["summary"] = Report(data=summary)
    sections["regions"] = Report(data=regions)
    return Reports(sections)


@cli.command(name="storage-order")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@report_output(reports={"paths": "File paths in physical (storage) order."})
@force_options
def storage_order(compound_path: str, force_filesystem: str | None, force_geometry: str | None):
    """List a partition's files in physical storage order.

    Files come out in the order their data lies on the medium — the
    sequence a sequential read encounters them, which on a seeking drive
    is also the fast-load order. This is the order ``cp`` reproduces and
    ``compact --order`` rearranges, so it is the way to confirm either.

    A partition prefix (``adfs:`` / ``afs:`` / ``dfs:``) or a drive/side
    scopes the listing, like every other command. Errors on a filesystem
    with no defined storage order — its files have none, or are
    fragmented (AFS).
    """
    from asyoulikeit import Overflow
    from asyoulikeit.tabular_data import Report, Reports, TableContent
    from oaknut.filesystem import StorageOrdered

    with resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    ) as resolved:
        mount = resolved.mount
        if not isinstance(mount, StorageOrdered):
            raise click.ClickException(f"{resolved.filesystem} has no defined storage order")
        files = _all_files(mount)
        files.sort(key=lambda entry: mount.storage_key(entry.path))

    table = TableContent(title="storage order")
    table.add_column("path", "Path", header=True, overflow=Overflow.ELIDE_MIDDLE)
    table.add_column("size", "Size")
    for entry in files:
        table.add_row(path=entry.path, size=bytes_cell(entry.length))
    return Reports(paths=Report(data=table))


def _all_files(mount) -> list:
    """Every file entry in *mount*, walked recursively (directories excluded)."""
    files = []

    def walk(path: str) -> None:
        for child in mount.iter_entries(path):
            if child.is_dir:
                walk(child.path)
            else:
                files.append(child)

    walk(mount.path_root())
    return files


def _render_free_map_lines(data, width: int) -> list[str]:
    """Render the sector matrix: one glyph per sector, rows filling *width*.

    Each row is prefixed with the sector offset at its start; ``.`` marks
    a free sector, ``█`` a used one. The layout follows the terminal
    width and carries no disc geometry.
    """
    free = bytearray(data.total_sectors)
    for start, length in data.free_regions:
        for sector in range(start, min(start + length, data.total_sectors)):
            free[sector] = 1

    label_width = max(len(str(max(data.total_sectors - 1, 0))), 4)
    cells_per_row = max(1, width - label_width - 1)
    lines: list[str] = []
    for row_start in range(0, data.total_sectors, cells_per_row):
        row_end = min(row_start + cells_per_row, data.total_sectors)
        glyphs = "".join("." if free[s] else "█" for s in range(row_start, row_end))
        lines.append(f"{row_start:>{label_width}} {glyphs}")
    return lines


def _volume_mounts(compound_path: str, force: dict, *, writable: bool = False):
    """Each volume *compound_path* covers, with its open mount.

    A path that names one volume (``image::2``) covers that volume alone.
    Otherwise it covers every formatted volume — both sides of a
    double-sided disc, but not a blank back side, common on a
    double-sided image of a single-sided disc. Yields ``(volume, resolved,
    label)``, each *resolved* carrying the rest of the path on its own
    volume. *label* names the drive when more than one volume is covered,
    for prefixing messages and splitting output by volume; it is empty
    when there is just one. Each mount is closed (and, when *writable*,
    saved) once the caller moves on.
    """
    from oaknut.filesystem import create_filesystem

    first = resolve_mount(compound_path, writable=writable, whole_image=True, **force)
    covered = first.covered_volumes

    def label(volume) -> str:
        return f"drive {volume.designation}: " if len(covered) > 1 else ""

    with first:
        yield covered[0], first, label(covered[0])
    if len(covered) < 2:
        return
    filesystem = create_filesystem(first.filesystem)
    for volume in covered[1:]:
        address = filesystem.address(volume, first.path)
        with resolve_mount(
            f"{first.image}:{first.partition}:{address}", writable=writable, **force
        ) as side:
            yield volume, side, label(volume)


def _existing_images(ctx, param, values: tuple[str, ...]) -> tuple[str, ...]:
    """Check each compound path in *values* names an image file that exists.

    A source may name one side of a double-sided disc (``game.dsd::2``),
    so it is checked by its outer image path, not as a whole.
    """
    for value in values:
        outer_filepath, _inner_path = parse_compound_path(value)
        if not outer_filepath.is_file():
            raise click.BadParameter(f"image {str(outer_filepath)!r} does not exist")
    return values


def _volume_dirname(volume) -> str:
    """The directory name for *volume* when output is split by volume.

    The designation without its punctuation: drive ``:2`` becomes ``2``,
    a name any host or Acorn filing system can hold.
    """
    return volume.designation.lstrip(":") or volume.designation


def volume_address(resolved, volume, path: str) -> str:
    """The in-image path reaching *path* on *volume*, as a result to show.

    Designated only when the image needs it — when a side was named, or
    more than one is formatted — so a single-sided disc keeps bare paths.
    """
    from oaknut.filesystem import create_filesystem

    if resolved.volume is None and len(resolved.covered_volumes) < 2:
        return path
    return create_filesystem(resolved.filesystem).address(volume, path)


def _print_findings(findings: list[tuple[str, object]]) -> None:
    """Print each ``(label, finding)`` as an ``Error:`` line, label first."""
    from oaknut.exception import render_error

    from .console import print_error

    for label, finding in findings:
        for line, is_continuation in render_error(finding):
            print_error(line if is_continuation else label + line, is_continuation)


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@force_options
def validate(compound_path: str, force_filesystem: str | None, force_geometry: str | None) -> None:
    """Check disc image structure for inconsistencies.

    On a clean image, prints nothing and exits 0 — the silence-is-golden
    convention, so the command is composable with ``&&`` in shell
    pipelines and CI scripts. On a damaged image, prints one
    ``Error: <description>`` line on stderr per defect detected,
    followed by an ``N error(s) found`` summary line, and exits with
    code 65 (``EX_DATAERR``).

    DFS, ADFS floppies, and ADFS hard discs are supported. Defects
    surfaced include catalogue overflow, files extending past the end
    of the disc, two files claiming the same sector, duplicate
    filenames and a malformed sector count (DFS), and free-space-map
    checksum or structure problems (ADFS). Each side of a double-sided
    disc is checked, and its errors are labelled with its drive; a side
    that was never formatted is skipped; ``image::2`` checks that side
    alone. ``disc repair`` fixes the defects it can.
    """
    from oaknut.filesystem import Validatable

    force = {"force_filesystem": force_filesystem, "force_geometry": force_geometry}
    findings: list[tuple[str, object]] = []
    for _volume, resolved, label in _volume_mounts(compound_path, force):
        if isinstance(resolved.mount, Validatable):
            # A filesystem with no structural checks (AFS) has nothing to find.
            findings += [(label, finding) for finding in resolved.mount.validate()]

    if not findings:
        return
    _print_findings(findings)
    plural = "" if len(findings) == 1 else "s"
    click.echo(f"{len(findings)} error{plural} found", err=True)
    raise SystemExit(int(ExitCode.DATA_ERR))


#: ``disc compare``'s exit code for images that differ, as for ``cmp`` and
#: ``diff``. Every failure exits with something else.
_DIFFERENT = 1


@dataclass(frozen=True)
class _ComparedVolume:
    """One volume of an image being compared, read and closed."""

    selector: str
    snapshot: object
    #: Turns a path on the volume into one reaching it from the image.
    address: Callable[[str], str]
    noun: str


def _snapshot_image(compound_path: str, force: dict) -> dict[tuple[str, int], _ComparedVolume]:
    """A snapshot of each volume *compound_path* covers.

    Every partition and side, unless the path names one. They are keyed
    by partition (empty for the image's own) and surface, to be matched
    with those of another image.
    """
    from oaknut.filesystem import create_filesystem, take_snapshot

    outer_filepath, inner_path = parse_compound_path(compound_path)
    if not outer_filepath.is_file():
        raise click.BadParameter(f"image {str(outer_filepath)!r} does not exist")
    selector, _path = split_selector(inner_path)
    if selector is None and not inner_path and force["force_filesystem"] is None:
        selectors = partition_selectors(outer_filepath, force["force_option"])
    else:
        selectors = [selector or ""]

    volumes = {}
    for index, each in enumerate(selectors):
        scope = f"{outer_filepath}:{each}:" if len(selectors) > 1 else compound_path
        for volume, resolved, _label in _volume_mounts(scope, force):
            if resolved.path and not resolved.mount.exists(resolved.path):
                raise FSError(f"path not found: {resolved.path}", exit_code=ExitCode.OS_FILE)
            volumes["" if index == 0 else each, volume.surface] = _ComparedVolume(
                selector=each or resolved.partition,
                snapshot=take_snapshot(
                    resolved.mount, resolved.path, filesystem=resolved.filesystem
                ),
                address=functools.partial(volume_address, resolved, volume),
                noun=create_filesystem(resolved.filesystem).volume_noun,
            )
    return volumes


def _compare_images(left: dict, right: dict, ignore) -> list:
    """The differences between two images' volumes, with whole-image paths."""
    from oaknut.filesystem import Difference, compare_snapshots

    if len(left) == len(right) == 1:
        # One volume each, so they are compared whichever they are.
        right = dict(zip(left, right.values()))
    partitions = [{partition for partition, _surface in image} for image in (left, right)]
    has_partitions = len(partitions[0] | partitions[1]) > 1
    differences = []
    for key in sorted({*left, *right}):
        ours, theirs = left.get(key), right.get(key)
        present = ours or theirs
        prefix = f"{present.selector}:" if has_partitions else ""
        if ours is None or theirs is None:
            # A partition both images have is only missing a side of it.
            is_shared = key[0] in partitions[0] & partitions[1]
            differences.append(
                Difference(
                    prefix + present.address(""),
                    present.noun if is_shared else "partition",
                    "present" if ours else "",
                    "present" if theirs else "",
                )
            )
            continue
        differences += [
            replace(found, path=prefix + ours.address(found.path))
            for found in compare_snapshots(ours.snapshot, theirs.snapshot, ignore=ignore)
        ]
    return differences


def _exit_as_flagged(func):
    """Exit with the code a command left in ``ctx.meta``, once its report is out."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        func(*args, **kwargs)
        code = click.get_current_context().meta.get(_EXIT_CODE_KEY)
        if code is not None:
            raise SystemExit(code)

    return wrapper


_EXIT_CODE_KEY = "oaknut.disc.exit_code"


@cli.command()
@click.argument("left", metavar="LEFT")
@click.argument("right", metavar="RIGHT")
@click.option(
    "--ignore",
    "ignored",
    multiple=True,
    type=click.Choice([aspect.value for aspect in Aspect]),
    help="Leave this out of the comparison. Repeat for several.",
)
@_exit_as_flagged
@report_output(reports={"differences": "Each difference, with the value on either side."})
@_compare_force_options
def compare(
    left: str,
    right: str,
    ignored: tuple[str, ...],
    left_force_filesystem: str | None,
    left_force_geometry: str | None,
    right_force_filesystem: str | None,
    right_force_geometry: str | None,
):
    """Say whether two disc images are equivalent.

    Images are equivalent when nobody using them could tell them apart,
    even if their bytes differ. Files and directories are compared by
    name, contents, load and execution address (or filetype), access and
    date; the disc by its title and boot option; and an AFS partition by
    its creation date and user accounts as well. Directory sequence
    numbers, free space, the size of the disc, where files lie on it and
    the order they were written in are never compared.

    Prints nothing and exits 0 when the images are equivalent. Otherwise
    lists the differences, one to a row, and exits 1. Any other exit code
    means that the comparison could not be made.

    ``LEFT`` and ``RIGHT`` may each be a whole image, which covers every
    side and partition; one side (``game.dsd::2``); one partition
    (``server.dat:afs:``); or a file or directory. Two directories are
    compared by what is in them.

    ``--ignore`` leaves something out, and can be repeated: ``--ignore
    dates --ignore access``. Two different filesystems are themselves a
    difference; with ``--ignore filesystem`` the attributes that both
    record are compared.

    A path is the one on ``LEFT``, or on ``RIGHT`` for something that only
    ``RIGHT`` has. A user's password is compared but never shown.
    """
    from asyoulikeit import Overflow
    from asyoulikeit.tabular_data import Report, Reports, TableContent

    try:
        snapshots = [
            _snapshot_image(
                path,
                {
                    "force_filesystem": filesystem,
                    "force_geometry": geometry,
                    "force_option": f"--{side}-filesystem",
                },
            )
            for side, path, filesystem, geometry in (
                ("left", left, left_force_filesystem, left_force_geometry),
                ("right", right, right_force_filesystem, right_force_geometry),
            )
        ]
    except click.ClickException as exc:
        if exc.exit_code == _DIFFERENT:
            exc.exit_code = int(ExitCode.DATA_ERR)
        raise
    differences = _compare_images(*snapshots, {Aspect(value) for value in ignored})
    if not differences:
        return None

    table = TableContent(title="differences")
    table.add_column("path", "Path", header=True, overflow=Overflow.ELIDE_MIDDLE)
    table.add_column("attribute", "Attribute")
    table.add_column("left", "Left")
    table.add_column("right", "Right")
    for found in differences:
        table.add_row(
            path=ByAudience(machine=found.path, human=found.path or "(disc)"),
            attribute=found.attribute,
            left=found.left,
            right=found.right,
        )
    click.get_current_context().meta[_EXIT_CODE_KEY] = _DIFFERENT
    return Reports(differences=Report(data=table))


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.option(
    "--dry-run",
    "-n",
    is_flag=True,
    help="Report the repairs that would be made, without writing the image.",
)
@force_options
def repair(
    compound_path: str, dry_run: bool, force_filesystem: str | None, force_geometry: str | None
) -> None:
    """Fix the defects ``disc validate`` finds, where a fix is known.

    Runs the same checks as ``disc validate`` on each side of the image
    and applies the fix each defect carries, printing one line per repair
    on stdout. What each filesystem can repair is listed by ``disc
    describe-filesystem``; ``image::2`` repairs that side alone. On a
    clean image, prints nothing and exits 0.
    Defects with no fix are printed as ``Error:`` lines and left as they
    are, and the command exits with code 65 (``EX_DATAERR``).

    With ``--dry-run``, the repairs are reported but nothing is written.
    """
    from oaknut.filesystem import Validatable, fix_of

    force = {"force_filesystem": force_filesystem, "force_geometry": force_geometry}
    remaining: list[tuple[str, object]] = []
    for _volume, resolved, label in _volume_mounts(compound_path, force, writable=not dry_run):
        if not isinstance(resolved.mount, Validatable):
            continue
        # The same findings validate reports: repair has no analysis of its own.
        findings = resolved.mount.validate()
        fixes = [fix for fix in map(fix_of, findings) if fix is not None]
        for fix in fixes:
            if dry_run:
                click.echo(f"{label}would {fix.description}")
            else:
                fix.apply()
                click.echo(f"{label}{fix.description}")
        # What is left once the fixes are made — re-checked, not assumed.
        still = findings if dry_run or not fixes else resolved.mount.validate()
        remaining += [(label, finding) for finding in still if fix_of(finding) is None]

    if not remaining:
        return
    _print_findings(remaining)
    plural = "" if len(remaining) == 1 else "s"
    click.echo(f"{len(remaining)} error{plural} with no repair", err=True)
    raise SystemExit(int(ExitCode.DATA_ERR))


# ---------------------------------------------------------------------------
# File I/O commands
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("host_path", required=False, default=None)
@click.option(
    "--meta-format",
    type=MetaFormatChoice(),
    default="inf-trad",
    help="Metadata sidecar format.",
)
@click.option("--owner", type=int, default=0, help="Econet owner ID for PiEB formats.")
@_metadata_lens_option
@force_options
def get(
    compound_path: str,
    host_path: str | None,
    meta_format: str,
    owner: int,
    metadata_lens: str,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Export a file from the image to the host filesystem.

    Accepts a ``COMPOUND_PATH`` and an optional ``HOST_PATH``.

    When ``HOST_PATH`` is omitted, the file is written to the current
    working directory under its on-disc Acorn name. When
    ``HOST_PATH`` is ``-``, the raw bytes go to stdout with no
    metadata sidecar — equivalent to :command:`disc cat`. Otherwise
    ``HOST_PATH`` is the destination path on the host.

    Acorn metadata (load address, exec address, access bits) is
    preserved alongside the data file according to ``--meta-format``.
    The default ``inf-trad`` writes a traditional ``HOST_PATH.inf``
    sidecar; ``xattr-acorn`` stashes the metadata in host extended
    attributes; ``filename-riscos``/``filename-loadexec`` encode it into
    the host filename; ``none`` drops it entirely. See
    :doc:`/cli/conventions/metadata` for the full mapping and
    trade-offs. The host file's modification time is set from the file's
    datestamp, read as UTC.

    Under ``filename-riscos``, ``--metadata-lens`` decides whether a
    load address carrying the RISC OS filetype marker is written as a
    ``,xxx`` filetype (the ``type-date`` reading) or as ``,load-exec``.
    """
    from oaknut.file import MetaFormat, acorn_to_host_filename
    from oaknut.filesystem import Lens, export_host_file

    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    host_path = Path(host_path) if host_path is not None else None
    resolved = resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    mount = resolved.mount
    target = resolved.path or mount.path_root()
    if not mount.exists(target):
        raise FSError(f"path not found: {target}", exit_code=ExitCode.OS_FILE)
    entry = mount.stat(target)
    if entry.is_dir:
        raise FSError(f"'{target}' is a directory", exit_code=ExitCode.OS_FILE)

    # Stdout mode.
    if host_path is not None and str(host_path) == "-":
        sys.stdout.buffer.write(mount.read_bytes(target))
        return

    if host_path is None:
        # A ``/`` in the Acorn leaf becomes ``.``, as RISC OS writes it.
        host_path = Path(acorn_to_host_filename(entry.name))

    resolved_meta_format: MetaFormat | None
    if meta_format == "none":
        resolved_meta_format = None
    else:
        resolved_meta_format = MetaFormat(meta_format)

    export_host_file(
        mount,
        target,
        host_path,
        meta_format=resolved_meta_format,
        owner=owner,
        typed_metadata=_resolve_metadata_lens(metadata_lens, False, mount) is Lens.TYPE_DATE,
    )


def _stdin_is_interactive() -> bool:
    """Whether stdin is attached to a terminal rather than a pipe.

    Factored out as a seam: under the Click test runner stdin is never a
    TTY, so tests patch this to exercise the interactive branch of ``put``.
    """
    return sys.stdin.isatty()


def _typestamp_options(func):
    """Add ``--filetype`` / ``--datestamp`` to a write command.

    These set a RISC OS filetype and/or datestamp on the written
    file(s). On ADFS both live in the load/exec fields, so they are
    mutually exclusive with ``--load`` / ``--exec``; AFS keeps its date
    apart from them, so takes a datestamp with either. A filesystem that
    cannot hold one rejects the option cleanly.
    """
    func = click.option(
        "--datestamp",
        default=None,
        help="Datestamp the written file(s): 'now' or an ISO 8601 local time.",
    )(func)
    func = click.option(
        "--filetype",
        default=None,
        help="Set the RISC OS filetype: a name (Text) or number (&fff, 0xfff).",
    )(func)
    return func


def _parse_typestamp_options(filetype: str | None, datestamp: str | None):
    """Validate ``--filetype`` / ``--datestamp`` up front, before any writes.

    Returns ``(filetype_number, when)`` with either element ``None`` when
    its option was not supplied.
    """
    from oaknut.file.filetypes import parse_filetype

    filetype_number = parse_filetype(filetype) if filetype is not None else None
    when = _parse_datestamp(datestamp) if datestamp is not None else None
    return filetype_number, when


def _put_target(
    mount,
    inner_path: str,
    *,
    name_option: str | None,
    sidecar_name: str | None,
    host_leaf: str | None,
) -> str:
    """Resolve the in-image path ``put`` writes to.

    A destination that names a *directory* (empty, the root, the directory
    a root-level name lands in — ``$`` on DFS and ADFS — or an existing
    directory) derives the leaf from ``--name`` → the sidecar's
    Acorn name → the host filename. A destination that names a *file* uses
    that name, unless ``--name`` overrides it. The Acorn path separator is
    ``.``; a sidecar name is reduced to its leaf so a stored ``$.NAME``
    still lands as ``NAME`` in the chosen directory.
    """
    root = mount.path_root()
    root_dest = inner_path in ("", root, mount.default_directory())
    existing_dir = (
        bool(inner_path)
        and not root_dest
        and (mount.exists(inner_path) and mount.stat(inner_path).is_dir)
    )

    if root_dest or existing_dir:
        directory = root if root_dest else inner_path
        sidecar_leaf = sidecar_name.rsplit(".", 1)[-1] if sidecar_name else None
        leaf = name_option or sidecar_leaf or host_leaf
        if not leaf:
            raise click.UsageError(
                "a directory destination needs a name — pass --name, or import "
                "from a host file whose name (or INF sidecar) supplies one"
            )
        return mount.join(directory, leaf)

    # The destination names a file. Its leaf is the name, unless --name wins.
    if name_option:
        parent = inner_path.rpartition(".")[0]
        parent = root if parent in ("", "$") else parent
        return mount.join(parent, name_option)
    if "." not in inner_path:
        # A bare name is a file at the top of the disc. Qualify it: on DFS a
        # lone letter would otherwise read as a directory, not as $.Z.
        return mount.join(root, inner_path)
    return inner_path


def _check_typestamp(mount, filesystem_name: str, filetype, when) -> None:
    """Refuse a filetype or datestamp override the filesystem cannot hold.

    Checked before anything is written, so an override on (say) DFS fails
    informatively and leaves the image untouched.
    """
    from oaknut.filesystem import Datestamped, Filetyped

    if filetype is not None and not isinstance(mount, Filetyped):
        raise FSError(
            f"{filesystem_name} files carry no filetype",
            exit_code=ExitCode.OS_FILE,
        )
    if when is not None and not isinstance(mount, Datestamped):
        raise FSError(
            f"{filesystem_name} files carry no datestamp",
            exit_code=ExitCode.OS_FILE,
        )


def _is_locked(mount, path: str) -> bool:
    """Whether *path* on *mount* carries the locked bit."""
    from oaknut.file import Access
    from oaknut.filesystem import AcornMetadata

    if not isinstance(mount, AcornMetadata):
        return False
    access = mount.acorn_meta(path).access
    return access is not None and bool(Access(access) & Access.L)


def _access_option(func):
    """The ``--access`` option shared by the commands that write files."""
    return click.option(
        "--access",
        "access_spec",
        default=None,
        metavar="ACCESS",
        help=(
            "Set the access of each file written, in chmod's syntax: an "
            "absolute value (R/R, 0x19) replaces the access the file would "
            "otherwise get, an incremental one (+/R, -W) edits it."
        ),
    )(func)


def _access_override(access_spec: str | None):
    """Compile an ``--access`` value, validating it before anything is written."""
    if access_spec is None:
        return None
    from oaknut.file import parse_access_spec

    return parse_access_spec(access_spec)


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("host_path", required=False, default=None)
@click.option(
    "--load",
    "load_address",
    type=str,
    default=None,
    help="Load address; base from prefix (0x hex e.g. 0x1900, else decimal).",
)
@click.option(
    "--exec",
    "exec_address",
    type=str,
    default=None,
    help="Exec address; base from prefix (0x hex e.g. 0x8023, else decimal).",
)
@click.option(
    "--meta-format",
    type=MetaFormatChoice(),
    default=None,
    help="Metadata format to read from host file.",
)
@click.option(
    "--name",
    "name_option",
    default=None,
    help=(
        "In-image leaf name to use, overriding the destination leaf, the "
        "sidecar's Acorn name and the host filename. Needed for names the "
        "path syntax cannot express (a leaf containing '.', a leading space)."
    ),
)
@_typestamp_options
@_access_option
@click.option("-f", "--force", is_flag=True, help="Replace the destination even if it is locked.")
@force_options
def put(
    compound_path: str,
    host_path: str | None,
    load_address: str | None,
    exec_address: str | None,
    meta_format: str | None,
    name_option: str | None,
    filetype: str | None,
    datestamp: str | None,
    access_spec: str | None,
    force: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Import a host file into the image.

    Accepts a ``COMPOUND_PATH`` (the in-image destination) and a
    ``HOST_PATH``.

    The in-image leaf name is chosen, highest priority first, from:
    ``--name``; the destination leaf when it names a file; the Acorn name
    the metadata source carries (a traditional INF's filename field, or a
    filename-encoded name — which recovers a name the host filename had to
    transliterate, such as a ``/`` stored as ``_``); then the host
    filename. A destination that names a *directory* (the root ``$``, or an
    existing directory) puts the file *into* it under the derived leaf;
    ``put img:$ file`` and ``put img:$.LIB file`` are directory
    destinations, ``put img:$.NAME file`` names the file ``NAME``. Use
    ``--name`` for a leaf the path syntax cannot express (one containing
    ``.``, a leading space, or under a non-``$`` root).

    When ``HOST_PATH`` is ``-``, or is omitted while stdin is piped,
    the raw bytes are read from stdin with no metadata-sidecar lookup;
    supply ``--load`` / ``--exec`` to set the addresses. Otherwise the
    file gets what the filesystem gives a new file — a Data (&FFD) type
    dated now on a RISC OS ADFS disc, zero addresses elsewhere. This lets
    ``... | disc put img:$.F`` work without a trailing ``-``; omitting
    ``HOST_PATH`` at an interactive terminal,
    with nothing to read, is an error. Otherwise ``HOST_PATH`` names
    the host file to import.

    When reading from a host file, Acorn metadata (load address,
    exec address, access bits) is sourced from the surroundings of
    the data file according to ``--meta-format``. With ``--meta-format``
    omitted, the default cascade tries — in order — a traditional
    ``HOST_PATH.inf`` sidecar, then host extended attributes, then a
    RISC-OS filename suffix, stopping at the first hit. ``--load``
    and ``--exec`` always win over what the cascade finds; their
    number base comes from the value's prefix (``0x`` for hex —
    e.g. ``0x1900`` — otherwise decimal), so a bare ``1900`` is
    decimal, not hex. See :doc:`/cli/conventions/metadata` for the
    full mapping and trade-offs.

    ``--datestamp`` can accompany ``--load`` and ``--exec`` on AFS, which
    keeps its date apart from them. ADFS and ZIP keep it in those
    addresses, so there it cannot.
    """
    from oaknut.file import AcornMeta, host_to_acorn_filename, parse_address
    from oaknut.filesystem import Filetyped, import_host_file

    access_override = _access_override(access_spec)
    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    # A filetype occupies the load/exec fields, so an explicit address and
    # a filetype would fight over them. So does a datestamp, except on a
    # filesystem that keeps its date elsewhere: see below.
    has_address = load_address is not None or exec_address is not None
    if filetype is not None and has_address:
        raise click.UsageError("--filetype cannot be combined with --load/--exec")
    filetype_number, when = _parse_typestamp_options(filetype, datestamp)
    host_path = Path(host_path) if host_path is not None else None
    explicit_load = parse_address(load_address) if load_address else None
    explicit_exec = parse_address(exec_address) if exec_address else None

    # Read data. An explicit "-" always means stdin; omitting HOST_PATH
    # reads stdin too when it is piped, so `... | disc put img:$.F` works
    # without a trailing "-". A bare invocation at a terminal has nothing
    # to read, so it errors rather than blocking on stdin.
    read_stdin = (host_path is not None and str(host_path) == "-") or (
        host_path is None and not _stdin_is_interactive()
    )
    # Candidate leaf names for a directory destination, lowest priority last:
    # the sidecar's Acorn name (a host filename may have transliterated it),
    # then the host filename (with any filename-encoded suffix stripped).
    # With no metadata source and no --load/--exec, addresses default to 0,
    # the same whether the data comes from stdin or a bare host file.
    meta = AcornMeta()
    host_leaf: str | None = None
    if read_stdin:
        data = sys.stdin.buffer.read()
    elif host_path is None:
        raise click.ClickException("HOST_PATH is required (or use - for stdin)")

    with resolve_mount(
        compound_path,
        writable=True,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        if not read_stdin:
            # Try to import with metadata, decoding a sidecar's name with
            # the destination's name codec.
            from oaknut.file import DEFAULT_IMPORT_META_FORMATS, MetaFormat, import_with_metadata

            if meta_format is not None and meta_format != "none":
                meta_formats = (MetaFormat(meta_format),)
            else:
                meta_formats = DEFAULT_IMPORT_META_FORMATS

            _clean_path, _label, meta = import_with_metadata(
                host_path,
                meta_formats=meta_formats,
                name_encoding=_name_encoding(mount),
            )
            data = host_path.read_bytes()
            host_leaf = host_to_acorn_filename(host_path.name.split(",", 1)[0])
        target = _put_target(
            mount,
            resolved.path,
            name_option=name_option,
            sidecar_name=meta.name,
            host_leaf=host_leaf,
        )
        _check_typestamp(mount, resolved.filesystem, filetype_number, when)
        if when is not None and has_address and isinstance(mount, Filetyped):
            raise click.UsageError(
                f"--datestamp cannot be combined with --load/--exec on {resolved.filesystem}, "
                f"which keeps the datestamp in those addresses"
            )
        # A locked destination is replaced only when forced, as with cp -f.
        if mount.exists(target):
            if force:
                mount.remove(target, force=True)
            elif _is_locked(mount, target):
                raise FSError(
                    f"'{target}' is locked; use -f to replace it",
                    exit_code=ExitCode.NO_PERM,
                )
        import_host_file(
            mount,
            target,
            data,
            meta,
            host_filepath=None if read_stdin else host_path,
            load_address=explicit_load,
            exec_address=explicit_exec,
            access_override=access_override,
            filetype=filetype_number,
            datestamp=when,
            warn=_print_access_warning,
        )


# ---------------------------------------------------------------------------
# Modification commands
# ---------------------------------------------------------------------------


# Shared by every command that expands a user pattern against existing
# entries. The default interprets the filesystem's wildcards; --no-wildcards
# matches the pattern literally, the only way to address a file whose name
# itself contains a metacharacter (a DFS GUARD#1 next to a GUARD41).
_wildcards_option = click.option(
    "--wildcards/--no-wildcards",
    default=True,
    help="Interpret wildcards in PATH (default); --no-wildcards matches literally.",
)


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("paths", nargs=-1)
@click.option("-f", "--force", is_flag=True, help="Ignore missing, override locks.")
@click.option("-r", "--recursive", is_flag=True, help="Remove directories recursively.")
@click.option("--dry-run", is_flag=True, help="Print what would be removed.")
@_wildcards_option
@force_options
def rm(
    compound_path: str,
    paths: tuple[str, ...],
    force: bool,
    recursive: bool,
    dry_run: bool,
    wildcards: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Delete file(s) from the image (Acorn alias: *DELETE).

    Accepts a ``COMPOUND_PATH`` followed by zero or more bare ``INNER_PATH``
    arguments — the first entry to delete travels in the ``COMPOUND_PATH``,
    additional in-image paths follow. Each path may contain the
    filesystem's wildcards (see ``disc describe-filesystem``) unless
    ``--no-wildcards`` is given; ``-r`` descends into directory matches
    and removes children before the directory itself.
    """
    from .mount import split_selector

    outer_filepath, first_path = parse_compound_path(compound_path)
    all_paths: tuple[str, ...] = (first_path, *paths) if first_path else paths
    if not all_paths:
        raise click.UsageError("at least one PATH is required")

    # Every path addresses the same image; the first path's selector
    # picks the partition, and the rest must agree (mv/rm are single
    # partition). Strip selectors to bare in-partition patterns.
    selector, _ = split_selector(all_paths[0])
    bare_patterns = [split_selector(p)[1] for p in all_paths]
    prefix = f"{selector}:" if selector else ""

    for bare_pattern in bare_patterns:
        # Each path is resolved on its own, so a path may name a side of a
        # double-sided disc (:2.$.X), and paths may name different sides.
        with resolve_mount(
            f"{outer_filepath}:{prefix}{bare_pattern}",
            writable=not dry_run,
            force_filesystem=force_filesystem,
            force_geometry=force_geometry,
        ) as resolved:
            mount = resolved.mount
            pattern = resolved.path
            # --force downgrades "no matches" to a no-op.
            try:
                targets = list(
                    _iter_target_paths(mount, pattern, recursive=recursive, wildcards=wildcards)
                )
            except click.ClickException:
                if force:
                    continue
                raise

            for target in targets:
                if mount.stat(target).is_dir and not recursive:
                    raise click.ClickException(
                        f"'{target}' is a directory (use -r to remove recursively)"
                    )
                if dry_run:
                    click.echo(f"would remove: {target}")
                    continue
                mount.remove(target, force=force)


_alias("*DELETE", "rm")


@cli.command()
@click.argument("src")
@click.argument("dst")
@click.option("-f", "--force", is_flag=True, help="Overwrite existing destination.")
@force_options
def mv(
    src: str, dst: str, force: bool, force_filesystem: str | None, force_geometry: str | None
) -> None:
    """Rename or move a file within the image (Acorn alias: *RENAME).

    Takes a source ``COMPOUND_PATH`` and a destination. mv is
    single-image, so the destination's image is redundant: give either a
    full ``IMAGE:INNER`` destination naming the same image, or — like
    rm's trailing paths — a bare in-image path that inherits the source's
    image and partition. A partition selector on the destination is
    accepted only when it matches the source's, and likewise a side of a
    double-sided DFS disc; mv never moves across partitions or sides.

    A destination naming only the default directory (``$``) or the side
    moves the file there under its own name.

    Renaming onto an existing destination fails unless ``-f``/``--force``
    is given, which removes the destination first and overwrites it.
    """
    from .cli_paths import resolve_destination_path
    from .mount import split_selector

    src_outer_filepath, src_inner_path = parse_compound_path(src)
    dst_outer_filepath, dst_inner_path = resolve_destination_path(dst, src_outer_filepath)
    if src_outer_filepath.resolve() != dst_outer_filepath.resolve():
        raise click.UsageError(
            f"mv source and destination must name the same image; "
            f"got {src_outer_filepath} and {dst_outer_filepath}"
        )

    src_selector, _ = split_selector(src_inner_path)
    dst_selector, bare_dst = split_selector(dst_inner_path)
    if dst_selector is not None and dst_selector != src_selector:
        source_partition = f"{src_selector!r}" if src_selector else "the default partition"
        raise click.UsageError(
            f"mv does not move across partitions: destination partition "
            f"{dst_selector!r} does not match {source_partition}"
        )

    with resolve_mount(
        src, writable=True, force_filesystem=force_filesystem, force_geometry=force_geometry
    ) as resolved:
        mount = resolved.mount
        bare_src = resolved.path
        bare_dst = resolved.path_on_same_volume(bare_dst)
        # Pre-check existence so the "path not found" diagnostic carries
        # the user's original input rather than a library-internal leaf.
        if not mount.exists(bare_src):
            raise FSError(f"path not found: {bare_src}", exit_code=ExitCode.OS_FILE)
        if bare_dst in ("", mount.default_directory()):
            bare_dst = mount.join(mount.default_directory(), mount.stat(bare_src).name)
        # --force overwrites an existing destination: remove it first
        # (freeing its storage) so the rename has a clear target. Skip
        # when the destination *is* the source — there is nothing to
        # overwrite and removing it would delete the file being renamed.
        if (
            force
            and mount.exists(bare_dst)
            and mount.stat(bare_dst).path != mount.stat(bare_src).path
        ):
            mount.remove(bare_dst, force=True)
        mount.rename(bare_src, bare_dst)


_alias("*RENAME", "mv")


@cli.command()
@click.argument("src")
@click.argument("dst")
@click.option("-f", "--force", is_flag=True, help="Overwrite existing destination.")
@click.option(
    "-r",
    "--recursive",
    is_flag=True,
    help="Copy directories recursively.",
)
@_wildcards_option
@_access_option
@click.option(
    "--datestamp",
    default=None,
    help="Restamp everything copied: 'now' or an ISO 8601 local time "
    "(by default each copy keeps its source's datestamp).",
)
@source_dest_force_options
def cp(
    src: str,
    dst: str,
    force: bool,
    recursive: bool,
    wildcards: bool,
    access_spec: str | None,
    datestamp: str | None,
    source_force_filesystem: str | None,
    source_force_geometry: str | None,
    dest_force_filesystem: str | None,
    dest_force_geometry: str | None,
) -> None:
    """Copy file(s) or a tree within or between disc images.

    Acorn alias: *COPY.

    Accepts two ``COMPOUND_PATH`` arguments — source and destination.
    Cross-image copies are the normal case; for an in-image copy,
    name the same image on both sides
    (``disc cp image.adl:$.Original image.adl:$.Copy``).

    Source paths may contain the filesystem's wildcards (see ``disc
    describe-filesystem``) unless ``--no-wildcards`` is given; when a
    wildcard expands to multiple matches the destination must denote a
    directory — a trailing ``/``, an existing directory, or ``$``.
    ``-r``/``--recursive`` copies a directory and everything under it,
    creating intermediate destination directories as needed.  Copies
    across DFS, ADFS, and AFS in any combination; load/exec addresses
    are preserved and access is translated to what the destination can
    store (DFS keeps only the lock bit, and a locked DFS file is
    read-only). A filetype or datestamp is translated through
    each filesystem's own representation — ADFS encodes both in load/exec,
    AFS keeps a native date and no filetype — so a date survives an
    ADFS↔AFS copy. Where ADFS must choose (it cannot hold both a real
    address and a datestamp in the one field), the datestamp wins.

    Every file and directory keeps the datestamp of the object it was
    copied from, as RISC OS ``*Copy`` does; one with no datestamp to carry
    is datestamped as new. ``--datestamp`` restamps everything copied
    instead — ``now`` or an ISO 8601 time — like ``*Copy``'s ``S`` option.

    ``--access`` sets the access of every file copied, in ``disc chmod``'s
    syntax: an absolute value replaces the access the copy would give,
    an incremental one edits it (``--access +/R`` grants public read).
    Directories that ``cp`` creates keep their default access.
    """
    access_override = _access_override(access_spec)
    _cp_dispatch(
        src,
        dst,
        force=force,
        recursive=recursive,
        wildcards=wildcards,
        access_override=access_override,
        datestamp=_parse_datestamp(datestamp) if datestamp is not None else None,
        source_force_filesystem=source_force_filesystem,
        source_force_geometry=source_force_geometry,
        dest_force_filesystem=dest_force_filesystem,
        dest_force_geometry=dest_force_geometry,
    )


# ---------------------------------------------------------------------------
# cp orchestration
# ---------------------------------------------------------------------------


def _matcher(mount):
    """The mount's own wildcard matcher, or the Unix default (``*`` / ``?``).

    The CLI knows no wildcard rules itself — it asks the filesystem, so an
    Acorn name globs with ``*`` and ``#`` (``?`` an ordinary character)
    while a DOS one would use ``*`` and ``?``. A mount that declares no
    syntax falls back to Unix wildcards.
    """
    from oaknut.filesystem import wildcard_matcher

    return wildcard_matcher(mount)


def _split_parent_leaf(bare: str) -> tuple[str, str]:
    """Split a path at its last ``.`` into ``(parent, leaf)``."""
    if "." in bare:
        return bare.rsplit(".", 1)
    return "", bare


def _dst_ends_slash(bare: str) -> tuple[str, bool]:
    """Strip a trailing directory marker from ``bare``; report if one was present.

    The marker is the Unix ``/`` or — so a destination reads as a native
    Acorn path — the Acorn path separator ``.`` (e.g. ``$.`` for the root
    directory). Either marks the destination as a directory to copy into,
    which matters when the target directory does not yet exist (an empty
    DFS side has no ``$`` entry until a file lands in it).
    """
    if bare.endswith("/") and bare != "/":
        return bare[:-1], True
    if bare.endswith(".") and bare != ".":
        return bare[:-1], True
    return bare, False


def _expand_target_paths(mount, pattern: str, *, wildcards: bool = True) -> list[str]:
    """Resolve *pattern* to a list of existing in-partition path strings.

    A literal path resolves to a one-element list; an Acorn wildcard on
    the *leaf* component expands against the parent directory's entries
    (wildcards in directory components are unsupported). No match is an
    error. The mount-based counterpart of :func:`_expand_path_spec`.

    With *wildcards* false the pattern is taken literally even when it
    contains metacharacters — the only way to address a file whose name
    itself contains a ``*`` or ``#``.
    """
    matcher = _matcher(mount)
    if wildcards and matcher.is_pattern(pattern):
        parent, leaf_pattern = _split_parent_leaf(pattern)
        if matcher.is_pattern(parent):
            raise click.ClickException(
                f"wildcards in directory components are not supported: {pattern!r}"
            )
        parent = parent or mount.path_root()
        if not mount.exists(parent) or not mount.stat(parent).is_dir:
            raise click.ClickException(
                f"parent directory of glob does not exist: {parent or '$'!r}"
            )
        matches = [
            e.path for e in mount.iter_entries(parent) if matcher.matches(leaf_pattern, e.name)
        ]
        if not matches:
            raise click.ClickException(
                f"no matches for {pattern!r} (wildcards: {matcher.wildcard_syntax.summary()})"
            )
        return matches
    if not mount.exists(pattern):
        raise click.ClickException(f"path not found: {pattern}")
    return [pattern]


def _walk_post_order_mount(mount, path: str):
    """Yield every descendant path of *path*, children before parents."""
    if not mount.stat(path).is_dir:
        yield path
        return
    for child in mount.iter_entries(path):
        yield from _walk_post_order_mount(mount, child.path)
    yield path


def _iter_target_paths(mount, pattern: str, *, recursive: bool, wildcards: bool = True):
    """Enumerate in-partition paths for a bulk-mutating command on *mount*.

    Expands wildcards on *pattern* and, when *recursive*, walks each
    directory match post-order (children before the directory). The
    mount-based counterpart of :func:`_iter_targets`. With *wildcards*
    false the pattern is matched literally.
    """
    for seed in _expand_target_paths(mount, pattern, wildcards=wildcards):
        if recursive and mount.stat(seed).is_dir:
            yield from _walk_post_order_mount(mount, seed)
        else:
            yield seed


def _iter_entry_paths(mount, pattern: str, *, recursive: bool, wildcards: bool = True):
    """:func:`_iter_target_paths`, for a command that changes directory entries.

    A root has no entry of its own, so recursion starting there covers only
    what is below it. Named without *recursive* the root is still yielded,
    for the mount to refuse.
    """
    for target in _iter_target_paths(mount, pattern, recursive=recursive, wildcards=wildcards):
        if recursive and target == mount.path_root():
            continue
        yield target


def _name_encoding(mount) -> str:
    """The codec *mount* stores names in, for INF name fields.

    A filesystem without one gets the INF default, Latin-1.
    """
    from oaknut.file.inf import INF_ENCODING

    return getattr(mount, "name_encoding", None) or INF_ENCODING


def _destination_access(mount, access, *, is_directory: bool = False, override=None) -> int:
    """The access byte *mount* will hold for an object given canonical *access*.

    Routes every write of access — copies, imports and ``chmod`` — through
    :func:`~oaknut.file.translate_access` and the mount's own access
    convention, so each command applies the same rules. *override* is an
    access-spec transform (see :func:`~oaknut.file.parse_access_spec`). A
    mount without an access convention takes the value as given.
    """
    from oaknut.filesystem import destination_access

    return destination_access(
        mount, access, is_directory=is_directory, override=override, warn=_print_access_warning
    )


def _print_access_warning(message: str) -> None:
    """Report a lossy access translation on stderr."""
    from .console import print_warning

    print_warning(f"warning: {message}")


def _mutate_access(
    compound_path: str,
    *,
    recursive: bool,
    dry_run: bool,
    verb,
    transform,
    wildcards: bool = True,
    force_filesystem: str | None = None,
    force_geometry: str | None = None,
) -> None:
    """Apply an access-byte *transform* to every target of *compound_path*.

    *transform* maps the current :class:`~oaknut.file.Access` to the new
    one. Access is wire-canonical at the mount boundary — each filesystem
    maps it to its own on-disc layout (DFS keeps only the lock bit), so
    the CLI works in one representation. *verb* builds the --dry-run line.
    A flat catalogue's notional directories carry no access and are
    skipped.
    """
    from oaknut.file import Access, AcornMeta
    from oaknut.filesystem import AcornMetadata, HierarchicalDirectories

    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    with resolve_mount(
        compound_path,
        writable=not dry_run,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        if not isinstance(mount, AcornMetadata):
            raise FSError(
                f"{resolved.filesystem} files carry no access bits",
                exit_code=ExitCode.OS_FILE,
            )
        flat = not isinstance(mount, HierarchicalDirectories)
        pattern = resolved.path or mount.path_root()
        for target in _iter_entry_paths(mount, pattern, recursive=recursive, wildcards=wildcards):
            if flat and mount.stat(target).is_dir:
                continue  # a flat catalogue's directories are notional
            if dry_run:
                click.echo(verb(target))
                continue
            meta = mount.acorn_meta(target)
            current = Access(meta.access) if meta.access is not None else Access(0)
            mount.set_acorn_meta(
                target,
                AcornMeta(
                    load_address=meta.load_address,
                    exec_address=meta.exec_address,
                    access=_destination_access(
                        mount,
                        current,
                        is_directory=mount.stat(target).is_dir,
                        override=transform,
                    ),
                ),
            )


def _cp_dispatch(
    src_spec: str,
    dst_spec: str,
    *,
    force: bool,
    recursive: bool,
    wildcards: bool = True,
    access_override=None,
    datestamp=None,
    source_force_filesystem: str | None = None,
    source_force_geometry: str | None = None,
    dest_force_filesystem: str | None = None,
    dest_force_geometry: str | None = None,
) -> None:
    """Orchestrate a cp invocation.

    Handles single-file copy, wildcard expansion on the source,
    recursive directory copy, and their combinations, across any pair of
    filesystems. The source is opened read-only and the destination
    writable; source data is buffered into the copy plan during the read
    pass, so an in-image copy (same file both sides) reads the original
    bytes before any write.
    """
    with (
        resolve_mount(
            src_spec,
            force_filesystem=source_force_filesystem,
            force_geometry=source_force_geometry,
            force_option="--source-filesystem",
        ) as src_resolved,
        resolve_mount(
            dst_spec,
            writable=True,
            force_filesystem=dest_force_filesystem,
            force_geometry=dest_force_geometry,
            force_option="--dest-filesystem",
        ) as dst_resolved,
    ):
        src_mount = src_resolved.mount
        from oaknut.filesystem import apply_copy, plan_copy

        dst_mount = dst_resolved.mount
        dst_bare, dst_slash = _dst_ends_slash(dst_resolved.path)

        plan = plan_copy(
            src_mount,
            src_resolved.path,
            dst_mount,
            dst_bare,
            into_directory=dst_slash,
            recursive=recursive,
            wildcards=wildcards,
        )
        for skipped in plan.skipped:
            click.echo(f"skipping directory {skipped} (use -r to copy recursively)", err=True)
        apply_copy(
            plan,
            dst_mount,
            overwrite=force,
            access_override=access_override,
            datestamp=datestamp,
            warn=_print_access_warning,
        )


def _join(parent: str, leaf: str) -> str:
    if not parent or parent == "$":
        return f"$.{leaf}" if parent == "$" else leaf
    return f"{parent}.{leaf}"


_alias("*COPY", "cp")


# ---------------------------------------------------------------------------
# gather — collate many disc images into one, a directory per source
# ---------------------------------------------------------------------------


def _name_key(grammar, name: str) -> str:
    """The grammar's equivalence key for *name* (case-fold fallback)."""
    return grammar.name_key(name) if grammar is not None else name.casefold()


def _sanitise_dir_name(raw: str, grammar) -> str:
    """Reduce *raw* to a directory name the destination grammar can store.

    Keeps alphanumerics plus ``-``/``_`` (a safe subset across DFS, ADFS
    and AFS), drops everything else, then truncates to the grammar's
    length limit. An empty result falls back to ``DISC``.
    """
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in "-_") or "DISC"
    if grammar is not None:
        cleaned = cleaned[: grammar.max_length]
    return cleaned


def _dedupe_dir_name(name: str, grammar, used: set[str]) -> str:
    """Return *name*, or a suffixed variant, not already in *used*.

    Collisions get ``_1``, ``_2`` … with the base truncated so the whole
    name still fits the grammar's length limit. Registers the result.
    """
    if _name_key(grammar, name) not in used:
        used.add(_name_key(grammar, name))
        return name
    limit = grammar.max_length if grammar is not None else None
    counter = 1
    while True:
        suffix = f"_{counter}"
        base = name if limit is None else name[: max(1, limit - len(suffix))]
        candidate = f"{base}{suffix}"
        if _name_key(grammar, candidate) not in used:
            used.add(_name_key(grammar, candidate))
            return candidate
        counter += 1


def _gather_dir_name(image: Path, title: str, name_from: str, grammar, used: set[str]) -> str:
    """Choose the destination directory name for one source.

    ``name_from="title"`` uses the source's on-disc title, falling back to
    the host filename stem when the title is blank; ``"stem"`` always uses
    the stem. The chosen name is sanitised and de-duplicated.
    """
    raw = title if (name_from == "title" and title.strip()) else image.stem
    return _dedupe_dir_name(_sanitise_dir_name(raw, grammar), grammar, used)


def gather(
    destination: str,
    sources,
    *,
    into: str | None = None,
    name_from: str = "stem",
    force: bool = False,
    datestamp=None,
    source_force_filesystem: str | None = None,
    source_force_geometry: str | None = None,
    dest_force_filesystem: str | None = None,
    dest_force_geometry: str | None = None,
) -> list[tuple[str, str]]:
    """Copy each source disc image's tree into its own directory in *destination*.

    *destination* is a compound path to a writable image whose filesystem
    holds directories (ADFS or AFS — not flat DFS). Each entry in
    *sources* is a path to a disc image whose whole tree is copied into a
    directory of *destination*, named from the source (see *name_from*)
    and placed under *into* (default: the destination root). The
    destination is opened once for the whole run.

    Every copied object keeps its source's datestamp; a *datestamp*
    (a naive :class:`~datetime.datetime`) restamps everything written
    instead, the per-source directories included.

    *source_force_filesystem* / *source_force_geometry* open every source
    as a given filesystem, and *dest_force_filesystem* /
    *dest_force_geometry* the destination, instead of identifying them by
    content (see ``--filesystem`` on ``disc``'s commands).

    Returns a list of ``(source, directory)`` pairs recording where each
    source landed. Raises :class:`click.ClickException` if the destination
    is flat.
    """
    from oaknut.filesystem import (
        HierarchicalDirectories,
        Titled,
        apply_copy,
        create_filesystem,
        plan_copy,
    )

    results: list[tuple[str, str]] = []
    with resolve_mount(
        str(destination),
        writable=True,
        force_filesystem=dest_force_filesystem,
        force_geometry=dest_force_geometry,
        force_option="--dest-filesystem",
    ) as dst_resolved:
        dst_mount = dst_resolved.mount
        if not isinstance(dst_mount, HierarchicalDirectories):
            raise click.ClickException(
                f"{dst_resolved.filesystem} images are flat and cannot hold a "
                "directory per source; gather needs a hierarchical destination "
                "(e.g. an ADFS or AFS image)"
            )
        grammar = create_filesystem(dst_resolved.filesystem).name_grammar
        base = into or dst_resolved.path or dst_mount.path_root()
        if base != dst_mount.path_root() and not dst_mount.exists(base):
            dst_mount.make_directory(base, parents=True, exist_ok=True, datestamp=datestamp)
        used: set[str] = set()
        source_force = {
            "force_filesystem": source_force_filesystem,
            "force_geometry": source_force_geometry,
            "force_option": "--source-filesystem",
        }
        for source in sources:
            # Each formatted side of a double-sided source lands in its own
            # subdirectory, named by its drive ($.Game.0, $.Game.2), unless
            # the source names one side.
            dst_dir = None
            for volume, src_resolved, label in _volume_mounts(str(source), source_force):
                src_mount = src_resolved.mount
                if dst_dir is None:
                    title = src_mount.title if isinstance(src_mount, Titled) else ""
                    name = _gather_dir_name(src_resolved.image, title, name_from, grammar, used)
                    dst_dir = _join(base, name)
                volume_dir = _join(dst_dir, _volume_dirname(volume)) if label else dst_dir
                src_root = src_resolved.path or src_mount.path_root()
                plan = plan_copy(
                    src_mount, src_root, dst_mount, volume_dir, recursive=True, wildcards=False
                )
                apply_copy(
                    plan,
                    dst_mount,
                    overwrite=force,
                    datestamp=datestamp,
                    warn=_print_access_warning,
                )
            results.append((str(source), dst_dir))
    return results


@cli.command(name="gather")
@click.argument("destination")
@click.argument("sources", nargs=-1, required=True, callback=_existing_images)
@click.option(
    "--into",
    metavar="DIR",
    default=None,
    help="Destination directory to gather into (default: the image root).",
)
@click.option(
    "--name-from",
    "name_from",
    type=click.Choice(["stem", "title"]),
    default="stem",
    show_default=True,
    help="Where each source's directory name comes from: its host filename "
    "(stem) or its on-disc title (falling back to the filename when blank).",
)
@click.option(
    "-f",
    "--force",
    is_flag=True,
    help="Overwrite files that already exist in the destination.",
)
@click.option(
    "--datestamp",
    default=None,
    help="Restamp everything gathered: 'now' or an ISO 8601 local time "
    "(by default each copy keeps its source's datestamp).",
)
@report_output(reports={"gathered": "Each source and the directory it was copied into."})
@source_dest_force_options
def gather_cmd(
    destination,
    sources,
    into,
    name_from,
    force,
    datestamp,
    source_force_filesystem,
    source_force_geometry,
    dest_force_filesystem,
    dest_force_geometry,
):
    """Gather many disc images into one, each under its own directory.

    Copies every SOURCE image's files into its own directory of
    DESTINATION — an existing image whose filesystem holds directories
    (ADFS or AFS; a flat DFS destination is refused). Directory names come
    from each source's host filename by default, or its on-disc title with
    ``--name-from title``; either way names are sanitised to the
    destination filesystem's rules and de-duplicated.

    Create the destination first with ``disc create`` (which also writes
    the ``.dsc``/``.cfg`` sidecars a BeebSCSI/Pi1MHz hard disc wants), then
    gather a shelf of floppies onto it in one command::

        disc create archive.dat --geometry capacity=50MB --sidecar cfg
        disc gather archive.dat discs/*.ssd

    Sources may mix DFS and ADFS images; metadata is mapped across formats
    exactly as ``disc cp`` does, datestamps included. Each side of a
    double-sided DFS disc goes to its own subdirectory, named by its drive
    (``$.Game.0``, ``$.Game.2``); a source naming a side
    (``game.dsd::2``) contributes that side alone. ``--datestamp``
    restamps everything gathered instead.
    """
    from asyoulikeit.tabular_data import Report, Reports, TableContent

    mapping = gather(
        destination,
        list(sources),
        into=into,
        name_from=name_from,
        force=force,
        datestamp=_parse_datestamp(datestamp) if datestamp is not None else None,
        source_force_filesystem=source_force_filesystem,
        source_force_geometry=source_force_geometry,
        dest_force_filesystem=dest_force_filesystem,
        dest_force_geometry=dest_force_geometry,
    )

    table = TableContent(title="gathered")
    table.add_column("source", "Source", header=True)
    table.add_column("directory", "Directory")
    for source, directory in mapping:
        table.add_row(source=Path(source).name, directory=directory)
    return Reports(gathered=Report(data=table))


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.option(
    "-p",
    is_flag=True,
    help="Create missing parents and do not error if the directory already exists.",
)
@click.option(
    "--title",
    "dir_title",
    default=None,
    help="Set the new directory's title (ADFS only; DFS/AFS directories have none).",
)
@click.option(
    "--datestamp",
    default=None,
    help="Datestamp the new directory: 'now' (the default) or an ISO 8601 local time.",
)
@force_options
def mkdir(
    compound_path: str,
    p: bool,
    dir_title: str | None,
    datestamp: str | None,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Create a directory (ADFS/AFS only). Alias: *CDIR.

    Accepts a ``COMPOUND_PATH``. ``--title`` additionally sets the new
    directory's title, which only ADFS supports — passing it for an
    AFS directory is an error (DFS has no directories at all).

    The new directory — and any parents ``-p`` creates — is datestamped
    with the time of its creation, as RISC OS and the Level 3 File
    Server do; on the 8-bit ADFS formats it is left unstamped.
    ``--datestamp`` supplies the datestamp instead, for reproducible
    images.
    """
    from oaknut.filesystem import HierarchicalDirectories

    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    when = _parse_datestamp(datestamp) if datestamp is not None else None
    with resolve_mount(
        compound_path,
        writable=True,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        # mkdir is available when the filesystem nests directories; a flat
        # catalogue (DFS) does not advertise the capability.
        if not isinstance(mount, HierarchicalDirectories):
            raise click.ClickException(f"mkdir is not supported for {resolved.filesystem} images")
        target = resolved.path or mount.path_root()
        mount.make_directory(target, parents=p, exist_ok=p, title=dir_title, datestamp=when)


_alias("*CDIR", "mkdir")


# ignore_unknown_options lets an incremental ACCESS that starts with '-'
# (e.g. "-W" to remove owner write) reach the argument instead of being
# parsed as an option; the command's real options (-r, --dry-run, wildcards)
# still parse normally.
@cli.command(context_settings={"ignore_unknown_options": True})
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("access")
@click.option("-r", "--recursive", is_flag=True, help="Recurse into directory matches.")
@click.option(
    "--dry-run", is_flag=True, help="Print what would change without modifying the image."
)
@_wildcards_option
@force_options
def chmod(
    compound_path: str,
    access: str,
    recursive: bool,
    dry_run: bool,
    wildcards: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Set file access permissions (Acorn alias: *ACCESS).

    Accepts a ``COMPOUND_PATH`` and an ``ACCESS``.

    ACCESS is either absolute or incremental. An absolute value —
    symbolic (LWR/R, WR/WR) or hex (0x0B, 33) — replaces the access
    wholesale. An incremental value begins with ``+`` or ``-`` and edits
    the current access: ``+L`` locks, ``-W`` removes owner write, ``+R/R``
    adds owner and public read, and clauses combine (``+L-W``). Owner
    letters are P, L, W, R and E; public letters W, R and E. DFS only
    supports the L (locked) bit; other flags are ignored.

    PATH may contain the filesystem's wildcards (see ``disc
    describe-filesystem``) to apply the same access to every matching
    file, unless ``--no-wildcards`` is given.  ``-r`` recurses into any
    directory match.
    """
    from oaknut.file import parse_access_spec

    # An absolute spec replaces the access wholesale; a ``+``/``-`` spec edits
    # each file's current access. The mount maps the result to its own layout
    # (DFS keeps only the lock bit, ADFS/AFS the full set). Parsing here
    # validates the spec before any file is touched.
    transform = parse_access_spec(access)
    _mutate_access(
        compound_path,
        recursive=recursive,
        dry_run=dry_run,
        verb=lambda target: f"would chmod {target} {access}",
        transform=transform,
        wildcards=wildcards,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    )


_alias("*ACCESS", "chmod")


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.option("-r", "--recursive", is_flag=True, help="Recurse into directory matches.")
@click.option(
    "--dry-run", is_flag=True, help="Print what would change without modifying the image."
)
@_wildcards_option
@force_options
def lock(
    compound_path: str,
    recursive: bool,
    dry_run: bool,
    wildcards: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Lock a file.

    Accepts a ``COMPOUND_PATH``.
    PATH may be a wildcard (unless ``--no-wildcards``); ``-r`` recurses.
    """
    from oaknut.file import Access

    _mutate_access(
        compound_path,
        recursive=recursive,
        dry_run=dry_run,
        verb=lambda target: f"would lock {target}",
        transform=lambda current: current | Access.L,
        wildcards=wildcards,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    )


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.option("-r", "--recursive", is_flag=True, help="Recurse into directory matches.")
@click.option(
    "--dry-run", is_flag=True, help="Print what would change without modifying the image."
)
@_wildcards_option
@force_options
def unlock(
    compound_path: str,
    recursive: bool,
    dry_run: bool,
    wildcards: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Unlock a file.

    Accepts a ``COMPOUND_PATH``.
    PATH may be a wildcard (unless ``--no-wildcards``); ``-r`` recurses.
    """
    from oaknut.file import Access

    _mutate_access(
        compound_path,
        recursive=recursive,
        dry_run=dry_run,
        verb=lambda target: f"would unlock {target}",
        transform=lambda current: current & ~Access.L,
        wildcards=wildcards,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    )


@cli.command(name="set-load")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("addr")
@click.option("-r", "--recursive", is_flag=True, help="Recurse into directory matches.")
@click.option(
    "--dry-run", is_flag=True, help="Print what would change without modifying the image."
)
@_wildcards_option
@force_options
def set_load(
    compound_path: str,
    addr: str,
    recursive: bool,
    dry_run: bool,
    wildcards: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Set a file's load address.

    Accepts a ``COMPOUND_PATH`` and an ``ADDR``.

    ``ADDR``'s number base comes from its prefix: ``0x`` for hex
    (the usual form for Acorn addresses — e.g. ``0x1900``), ``0o``
    for octal, ``0b`` for binary, or no prefix for decimal. A bare
    ``1900`` is therefore decimal, *not* hex; write ``0x1900`` for
    the hex value. The Acorn ``&1900`` notation is not accepted.

    PATH may contain the filesystem's wildcards (see ``disc
    describe-filesystem``); ``-r`` recurses into directory matches
    (directories themselves are skipped — they have no load address
    field).
    """
    from oaknut.file import AcornMeta, parse_address
    from oaknut.filesystem import AcornMetadata

    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    address = parse_address(addr)
    with resolve_mount(
        compound_path,
        writable=not dry_run,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        if not isinstance(mount, AcornMetadata):
            raise FSError(
                f"{resolved.filesystem} files carry no load address",
                exit_code=ExitCode.OS_FILE,
            )
        target_pattern = resolved.path or mount.path_root()
        for target in _iter_target_paths(
            mount, target_pattern, recursive=recursive, wildcards=wildcards
        ):
            if mount.stat(target).is_dir:
                continue  # load address is meaningless for a directory
            if dry_run:
                click.echo(f"would set-load {target} {address:#010x}")
                continue
            meta = mount.acorn_meta(target)
            mount.set_acorn_meta(
                target,
                AcornMeta(
                    load_address=address,
                    exec_address=meta.exec_address,
                    access=meta.access,
                ),
            )


@cli.command(name="set-exec")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("addr")
@click.option("-r", "--recursive", is_flag=True, help="Recurse into directory matches.")
@click.option(
    "--dry-run", is_flag=True, help="Print what would change without modifying the image."
)
@_wildcards_option
@force_options
def set_exec(
    compound_path: str,
    addr: str,
    recursive: bool,
    dry_run: bool,
    wildcards: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Set a file's exec address.

    Accepts a ``COMPOUND_PATH`` and an ``ADDR``.

    ``ADDR``'s number base comes from its prefix: ``0x`` for hex
    (the usual form for Acorn addresses — e.g. ``0x8023``), ``0o``
    for octal, ``0b`` for binary, or no prefix for decimal. A bare
    ``8023`` is therefore decimal, *not* hex; write ``0x8023`` for
    the hex value. The Acorn ``&8023`` notation is not accepted.

    PATH may contain the filesystem's wildcards (see ``disc
    describe-filesystem``); ``-r`` recurses into directory matches
    (directories themselves are skipped — they have no exec address
    field).
    """
    from oaknut.file import AcornMeta, parse_address
    from oaknut.filesystem import AcornMetadata

    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    address = parse_address(addr)
    with resolve_mount(
        compound_path,
        writable=not dry_run,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        if not isinstance(mount, AcornMetadata):
            raise FSError(
                f"{resolved.filesystem} files carry no exec address",
                exit_code=ExitCode.OS_FILE,
            )
        target_pattern = resolved.path or mount.path_root()
        for target in _iter_target_paths(
            mount, target_pattern, recursive=recursive, wildcards=wildcards
        ):
            if mount.stat(target).is_dir:
                continue
            if dry_run:
                click.echo(f"would set-exec {target} {address:#010x}")
                continue
            meta = mount.acorn_meta(target)
            mount.set_acorn_meta(
                target,
                AcornMeta(
                    load_address=meta.load_address,
                    exec_address=address,
                    access=meta.access,
                ),
            )


def _require_acorn_meta(
    compound_path: str, *, force_filesystem: str | None = None, force_geometry: str | None = None
):
    """Resolve *compound_path* to an existing file, returning ``(meta, digits)``.

    *digits* is the mount's load/exec display width (six for DFS, eight
    for the 32-bit filing systems). Raises if the path is missing, is a
    directory, or the filesystem does not carry Acorn metadata (the
    capability the get-load/get-exec commands gate on).
    """
    from oaknut.filesystem import AcornMetadata

    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    resolved = resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    mount = resolved.mount
    target = resolved.path or mount.path_root()
    if not mount.exists(target):
        raise FSError(f"path not found: {target}", exit_code=ExitCode.OS_FILE)
    if not isinstance(mount, AcornMetadata):
        raise FSError(
            f"{resolved.filesystem} files carry no load/exec address",
            exit_code=ExitCode.OS_FILE,
        )
    return mount.acorn_meta(target), _address_digits(mount)


@cli.command(name="get-load")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@report_output(
    reports={
        "load": (
            "File load address: a ``0x``-prefixed hex string for humans (six "
            "digits on DFS, eight on the 32-bit filing systems), a raw integer "
            "for machine formatters."
        )
    }
)
@force_options
def get_load(compound_path: str, force_filesystem: str | None, force_geometry: str | None):
    """Print a file's load address.

    Accepts a ``COMPOUND_PATH``.
    """
    from asyoulikeit.scalar_data import ScalarContent
    from asyoulikeit.tabular_data import Report, Reports

    meta, addr_digits = _require_acorn_meta(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    return Reports(
        load=Report(
            data=ScalarContent(value=address_cell(meta.load_address, **addr_digits), title="Load"),
        ),
    )


@cli.command(name="get-exec")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@report_output(
    reports={
        "exec": (
            "File exec address: a ``0x``-prefixed hex string for humans (six "
            "digits on DFS, eight on the 32-bit filing systems), a raw integer "
            "for machine formatters."
        )
    }
)
@force_options
def get_exec(compound_path: str, force_filesystem: str | None, force_geometry: str | None):
    """Print a file's exec address.

    Accepts a ``COMPOUND_PATH``.
    """
    from asyoulikeit.scalar_data import ScalarContent
    from asyoulikeit.tabular_data import Report, Reports

    meta, addr_digits = _require_acorn_meta(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    return Reports(
        exec=Report(
            data=ScalarContent(value=address_cell(meta.exec_address, **addr_digits), title="Exec"),
        ),
    )


def _require_read_target(
    compound_path: str,
    capability,
    noun: str,
    *,
    force_filesystem: str | None = None,
    force_geometry: str | None = None,
):
    """Resolve *compound_path* to an existing file, gated on *capability*.

    Returns ``(mount, target)``. Raises a clean :class:`FSError` if the
    path is missing or the filesystem does not provide the capability.
    """
    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    resolved = resolve_mount(
        compound_path, force_filesystem=force_filesystem, force_geometry=force_geometry
    )
    mount = resolved.mount
    target = resolved.path or mount.path_root()
    if not mount.exists(target):
        raise FSError(f"path not found: {target}", exit_code=ExitCode.OS_FILE)
    if not isinstance(mount, capability):
        raise FSError(
            f"{resolved.filesystem} files carry no {noun}",
            exit_code=ExitCode.OS_FILE,
        )
    return mount, target


def _parse_datestamp(text: str):
    """Parse a ``set-datestamp`` argument: ``now`` or an ISO 8601 local time."""
    from datetime import datetime

    if text.strip().lower() == "now":
        return datetime.now()
    try:
        return datetime.fromisoformat(text)
    except ValueError as error:
        raise click.BadParameter(f"{text!r} is not an ISO 8601 date-time (or 'now')") from error


@cli.command(name="get-filetype")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@report_output(
    reports={
        "filetype": (
            "File RISC OS filetype: a name (or ``&XXX``) for humans, the "
            "raw 12-bit number for machine formatters; empty when untyped."
        )
    }
)
@force_options
def get_filetype(compound_path: str, force_filesystem: str | None, force_geometry: str | None):
    """Print a file's RISC OS filetype.

    Accepts a ``COMPOUND_PATH``.
    """
    from asyoulikeit import ByAudience
    from asyoulikeit.scalar_data import ScalarContent
    from asyoulikeit.tabular_data import Report, Reports
    from oaknut.filesystem import Filetyped

    mount, target = _require_read_target(
        compound_path,
        Filetyped,
        "filetype",
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    )
    filetype = mount.filetype(target)
    value = (
        filetype_cell(filetype)
        if filetype is not None
        else ByAudience(machine=None, human="untyped")
    )
    return Reports(
        filetype=Report(data=ScalarContent(value=value, title="Filetype")),
    )


@cli.command(name="set-filetype")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("filetype", metavar="FILETYPE")
@click.option("-r", "--recursive", is_flag=True, help="Recurse into directory matches.")
@click.option(
    "--dry-run", is_flag=True, help="Print what would change without modifying the image."
)
@_wildcards_option
@force_options
def set_filetype(
    compound_path: str,
    filetype: str,
    recursive: bool,
    dry_run: bool,
    wildcards: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Set a file's RISC OS filetype.

    Accepts a ``COMPOUND_PATH`` and a ``FILETYPE`` — a registered name
    (``Text``, ``Obey``) or a number (``&fff``, ``0xfff``, or decimal).
    On ADFS this stamps the load/exec fields; a file that was not
    already typed is dated to the epoch (1900-01-01).
    """
    from oaknut.file.filetypes import filetype_name, parse_filetype
    from oaknut.filesystem import Filetyped

    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    filetype_number = parse_filetype(filetype)
    with resolve_mount(
        compound_path,
        writable=not dry_run,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        if not isinstance(mount, Filetyped):
            raise FSError(
                f"{resolved.filesystem} files carry no filetype",
                exit_code=ExitCode.OS_FILE,
            )
        target_pattern = resolved.path or mount.path_root()
        for target in _iter_target_paths(
            mount, target_pattern, recursive=recursive, wildcards=wildcards
        ):
            if mount.stat(target).is_dir:
                continue  # a directory carries no filetype
            if dry_run:
                click.echo(f"would set-filetype {target} {filetype_name(filetype_number)}")
                continue
            mount.set_filetype(target, filetype_number)


@cli.command(name="get-datestamp")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@report_output(
    reports={
        "datestamp": (
            "File datestamp as a naive ISO 8601 string at the filesystem's "
            "resolution; empty when unstamped."
        )
    }
)
@force_options
def get_datestamp(compound_path: str, force_filesystem: str | None, force_geometry: str | None):
    """Print a file's or directory's datestamp.

    Accepts a ``COMPOUND_PATH``.

    The datestamp is reported **at face value** — exactly as stored, with
    no timezone or daylight-saving conversion (the field records none).
    Note that a RISC OS Filer adjusts datestamps to the prevailing local
    time when displaying them, so on a DST-active machine it may read up
    to an hour ahead of this value. See
    :doc:`/cli/conventions/metadata`.
    """
    from asyoulikeit.scalar_data import ScalarContent
    from asyoulikeit.tabular_data import Report, Reports
    from oaknut.filesystem import Datestamped

    mount, target = _require_read_target(
        compound_path,
        Datestamped,
        "datestamp",
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    )
    when = mount.datestamp(target)
    value = datestamp_cell(when, mount.datestamp_resolution) if when is not None else ""
    return Reports(
        datestamp=Report(data=ScalarContent(value=value, title="Datestamp")),
    )


@cli.command(name="set-datestamp")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("datetime_text", metavar="DATETIME")
@click.option("-r", "--recursive", is_flag=True, help="Recurse into directory matches.")
@click.option(
    "--dry-run", is_flag=True, help="Print what would change without modifying the image."
)
@_wildcards_option
@force_options
def set_datestamp(
    compound_path: str,
    datetime_text: str,
    recursive: bool,
    dry_run: bool,
    wildcards: bool,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Set a file's or directory's datestamp.

    Accepts a ``COMPOUND_PATH`` and a ``DATETIME`` — ``now`` or an ISO
    8601 local date-time (e.g. ``2024-03-01T14:22:08``). On ADFS this
    stamps the load/exec fields; an object that was not already typed is
    given the Data (&FFD) type, as RISC OS gives its directories. AFS
    records only the calendar day.

    ``-r`` dates the directories it descends into as well as the files.
    A root directory has nowhere to keep a date, so ``-r`` from the root
    dates everything below it.
    """
    from oaknut.filesystem import Datestamped

    _outer_filepath, path = parse_compound_path(compound_path)
    if not path:
        raise click.UsageError("PATH is required")
    when = _parse_datestamp(datetime_text)
    with resolve_mount(
        compound_path,
        writable=not dry_run,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        if not isinstance(mount, Datestamped):
            raise FSError(
                f"{resolved.filesystem} files carry no datestamp",
                exit_code=ExitCode.OS_FILE,
            )
        target_pattern = resolved.path or mount.path_root()
        for target in _iter_entry_paths(
            mount, target_pattern, recursive=recursive, wildcards=wildcards
        ):
            if dry_run:
                click.echo(f"would set-datestamp {target} {when.isoformat()}")
                continue
            mount.set_datestamp(target, when)


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("new_title", required=False, default=None)
@report_output(reports={"title": "Current title (when no new title is supplied)."})
@force_options
def title(
    compound_path: str,
    new_title: str | None,
    force_filesystem: str | None,
    force_geometry: str | None,
):
    """Read or set a disc or directory title (Acorn alias: *TITLE).

    Accepts a ``COMPOUND_PATH``. With no in-image path it reads or sets
    the disc-level title (the DFS disc title, the ADFS root title, or
    the AFS partition's disc name). With a directory path it reads or
    sets that directory's title — an ADFS-only capability, since DFS
    and AFS directories have no title field. Targeting a DFS or AFS
    directory fails with a "no title" error.

    A title the filing system cannot store — too long, a character
    outside its character set, or (on ADFS) a CR or NUL, which end the
    field — is refused, leaving the disc unchanged; it is never
    truncated.
    """
    from asyoulikeit.scalar_data import ScalarContent
    from asyoulikeit.tabular_data import Report, Reports
    from oaknut.file import TitleNotSupportedError
    from oaknut.filesystem import DirectoryTitled, Titled

    _outer_filepath, _path = parse_compound_path(compound_path)
    with resolve_mount(
        compound_path,
        writable=new_title is not None,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        bare = resolved.path
        # No in-image path → the disc/partition title (every filesystem
        # is Titled). A path → that directory's title, which only an
        # ADFS-style DirectoryTitled filesystem carries.
        if bare:
            if not isinstance(mount, DirectoryTitled):
                raise TitleNotSupportedError(
                    f"'{bare}' cannot have a title: only ADFS directories carry one"
                )
            if new_title is None:
                current = mount.directory_title(bare)
            else:
                mount.set_directory_title(bare, new_title)
                current = None
        else:
            if not isinstance(mount, Titled):
                raise click.ClickException(f"{resolved.filesystem} images carry no disc title")
            if new_title is None:
                current = mount.title
            else:
                mount.set_title(new_title)
                current = None

    if current is None:
        return None
    return Reports(title=Report(data=ScalarContent(value=current, title="Title")))


_alias("*TITLE", "title")


class BootOptionParam(click.ParamType):
    """Click parameter type that accepts boot option as int (0-3) or name."""

    name = "option"

    def convert(self, value, param, ctx):
        from oaknut.file import BootOption

        if isinstance(value, int):
            if value not in range(4):
                self.fail(f"{value} is not a valid boot option (0-3)", param, ctx)
            return value

        # Try as integer string first
        try:
            iv = int(value)
            if iv not in range(4):
                self.fail(f"{iv} is not a valid boot option (0-3)", param, ctx)
            return iv
        except ValueError:
            pass

        # Try as name (case-insensitive)
        upper = value.upper()
        try:
            return BootOption[upper].value
        except KeyError:
            names = ", ".join(bo.name for bo in BootOption)
            self.fail(
                f"{value!r} is not a valid boot option (0-3 or {names})",
                param,
                ctx,
            )


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("boot_option", required=False, default=None, type=BootOptionParam())
@report_output(
    reports={
        "boot_option": (
            "Current boot option (0/OFF, 1/LOAD, 2/RUN, 3/EXEC) when no value is supplied."
        )
    }
)
@force_options
def opt(
    compound_path: str,
    boot_option: int | None,
    force_filesystem: str | None,
    force_geometry: str | None,
):
    """Read or set boot option (Acorn alias: *OPT4).

    Omit BOOT_OPTION to report the current setting. Each side of a
    double-sided DFS disc has its own; ``image::2`` addresses the second.

    \b
    Values:
      0 / OFF   No action
      1 / LOAD  *LOAD $.!BOOT
      2 / RUN   *RUN $.!BOOT
      3 / EXEC  *EXEC $.!BOOT
    """
    from asyoulikeit.scalar_data import ScalarContent
    from asyoulikeit.tabular_data import Report, Reports
    from oaknut.filesystem import Bootable

    with resolve_mount(
        compound_path,
        writable=boot_option is not None,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        if not isinstance(mount, Bootable):
            raise click.ClickException(f"{resolved.filesystem} images carry no boot option")
        if boot_option is None:
            bo = mount.boot_option
            return Reports(
                boot_option=Report(
                    data=ScalarContent(
                        value=f"{bo.value} ({bo.name})",
                        title="Boot option",
                    ),
                ),
            )
        mount.set_boot_option(boot_option)
    return None


_alias("*OPT4", "opt")


# ---------------------------------------------------------------------------
# Whole-image operations
# ---------------------------------------------------------------------------


# Sentinel for "an ADFS hard disc", whose size comes from --capacity
# rather than a fixed-geometry format constant.
@cli.command()
@click.argument("host_path", type=click.Path(path_type=Path))
@click.option(
    "--filesystem",
    "filesystem_name",
    default=None,
    help=(
        "Filesystem to create. Inferred from the filename extension when "
        "omitted (.ssd/.dsd → acorn-dfs; .ads/.adm/.adl/.adf/.dat → adfs). "
        "Name a filesystem to override (e.g. watford-dfs); run "
        "`disc list-filesystems` to see them all."
    ),
)
@click.option(
    "--geometry",
    "geometry_spec",
    default=None,
    help=(
        "Physical geometry. Inferred from the extension when omitted; an "
        "ambiguous (.adf) or open-ended (.dat hard disc) extension needs "
        "it. A preset (e.g. l, 80t-ds) or parameterised form "
        "(capacity=10MB, cylinders=296,heads=4,spt=33). Run "
        "`disc describe-filesystem NAME` to list a filesystem's geometries."
    ),
)
@click.option("--title", "disc_title", default="", help="Disc title.")
@click.option(
    "--sidecar",
    "sidecars",
    type=click.Choice(["dsc", "cfg"]),
    multiple=True,
    metavar="KIND",
    help="Geometry sidecar to write beside a hard-disc .dat, repeatable: "
    "dsc (the 22-byte binary descriptor) and/or cfg (the BeebSCSI/Pi1MHz "
    ".cfg), e.g. --sidecar dsc --sidecar cfg. Defaults to dsc. Ignored for "
    "floppies.",
)
def create(
    host_path: Path,
    filesystem_name: str | None,
    geometry_spec: str | None,
    disc_title: str,
    sidecars: tuple[str, ...],
) -> None:
    """Create a new empty disc image.

    The filesystem and geometry are inferred from HOST_PATH's extension —
    ``.ssd`` → Acorn DFS 80T single-sided, ``.adl`` → ADFS-L, and so on —
    with ``--filesystem`` and ``--geometry`` to override. An ambiguous
    extension (``.adf``: ADFS-S or -M?) or an open-ended one (``.dat``: a
    hard disc) has no default geometry and requires ``--geometry``.

    Run ``disc list-filesystems`` to see the filesystems available, and
    ``disc describe-filesystem NAME`` for the geometries each accepts (its
    presets and parameterised forms).
    """
    from oaknut.filesystem import create_filesystem, creating_filesystem, filesystem_names

    suffix = host_path.suffix.lower()
    name = filesystem_name or creating_filesystem(suffix)
    if name is None:
        installed = ", ".join(sorted(filesystem_names())) or "(none)"
        raise click.ClickException(
            f"cannot infer a filesystem to create from extension {suffix!r}; "
            f"pass --filesystem (installed: {installed})"
        )

    filesystem = create_filesystem(name)
    grammar = filesystem.geometry_grammar()
    if geometry_spec is not None:
        geometry = grammar.parse(geometry_spec)
    else:
        geometry = filesystem.default_geometry(suffix)
    # A filesystem with no geometry grammar at all (an archive) has no
    # geometry to ask for.
    has_geometry = bool(grammar.presets or grammar.kinds)
    if geometry is None and has_geometry:
        presets = ", ".join(grammar.preset_names())
        hint = f"presets: {presets}; " if presets else ""
        raise click.ClickException(
            f"{name} has no default geometry for {suffix!r}; pass --geometry "
            f"({hint}run `disc describe-filesystem {name}` for all options)"
        )

    # Repeatable --sidecar; de-duplicate, defaulting to just the .dsc.
    sidecars = tuple(dict.fromkeys(sidecars)) or ("dsc",)
    filesystem.create(host_path, geometry, title=disc_title, sidecars=sidecars)


@cli.command()
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.option(
    "--order",
    "order",
    multiple=True,
    metavar="PATH,...",
    help="Comma-separated paths to lay down first, in the lowest sectors "
    "(repeatable). Remaining files follow in their current order — so "
    "--order $.!BOOT,$.LOADER puts the boot files where they load fastest.",
)
@force_options
def compact(
    compound_path: str,
    order: tuple[str, ...],
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Defragment a disc image, consolidating free space.

    Each side of a double-sided DFS disc is compacted on its own;
    ``image::2`` compacts the second alone.

    With ``--order``, the named files are placed first (in the lowest
    sectors), which only filesystems with a defined on-disc order accept.
    """
    from oaknut.filesystem import Compactable, StorageOrdered

    order_paths = tuple(spec for chunk in order for spec in chunk.split(",") if spec)

    # Each formatted side of a double-sided disc is compacted on its own,
    # unless the path names one.
    force = {"force_filesystem": force_filesystem, "force_geometry": force_geometry}
    for _volume, resolved, _label in _volume_mounts(compound_path, force, writable=True):
        mount = resolved.mount
        if not isinstance(mount, Compactable):
            raise click.ClickException(f"{resolved.filesystem} images cannot be compacted")
        if order_paths and not isinstance(mount, StorageOrdered):
            raise click.ClickException(
                f"{resolved.filesystem} images do not support --order "
                "(no defined on-disc file order)"
            )
        mount.compact(order=order_paths)


# ---------------------------------------------------------------------------
# Bulk export / import
# ---------------------------------------------------------------------------


@cli.command(name="export")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("host_dir", type=click.Path(path_type=Path))
@click.option(
    "--meta-format",
    type=MetaFormatChoice(),
    default="inf-trad",
    help="Metadata sidecar format.",
)
@click.option("--owner", type=int, default=0, help="Econet owner ID for PiEB formats.")
@click.option("-v", "--verbose", is_flag=True, help="Show extraction progress.")
@_metadata_lens_option
@force_options
def export_cmd(
    compound_path: str,
    host_dir: Path,
    meta_format: str,
    owner: int,
    verbose: bool,
    metadata_lens: str,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Bulk-export an image, or the part a path addresses, to a host directory.

    With no in-image path the whole image is exported: a double-sided
    DFS disc writes each side to its own directory, named by its drive
    (``out/0``, ``out/2``). ``image::2`` exports the second side alone,
    and a directory path exports that directory's contents. A ``/`` in an Acorn name,
    which a host name cannot hold, becomes ``.`` as RISC OS's DOSFS
    writes it; the ``.inf`` sidecar keeps the true name.

    Every readable file is exported. A directory or file the image cannot
    supply (a corrupt directory, or one lying past the end of a truncated
    image) is skipped with a warning naming it, and the command then exits
    with a data error.

    Under ``filename-riscos``, ``--metadata-lens`` decides whether load
    addresses carrying the RISC OS filetype marker are written as
    ``,xxx`` filetypes (the ``type-date`` reading) or as ``,load-exec``.

    Each host file and directory takes the datestamp of the object it was
    exported from as its modification time, the datestamp read as UTC.

    With ``inf-trad`` sidecars, each directory also gets an ``.inf``
    attribute file beside it, carrying its Acorn name, access and (on
    ADFS) ``DIRTITLE``; ``!BOOT``'s sidecar carries the boot option as
    ``OPT4``; and exporting a whole disc writes a drive attribute file
    beside ``HOST_DIR`` (``out.inf`` for ``out``) with the disc's
    ``TITLE`` and ``OPT``, as Disc Image Manager does.
    """
    from oaknut.file import MetaFormat
    from oaknut.filesystem import Lens, export_host_tree

    from .console import print_warning

    resolved_meta_format: MetaFormat | None
    if meta_format == "none":
        resolved_meta_format = None
    else:
        resolved_meta_format = MetaFormat(meta_format)

    host_dir.mkdir(parents=True, exist_ok=True)

    # Each formatted side of a double-sided disc goes to its own directory,
    # named by its drive (out/0, out/2), unless the path names one side.
    force = {"force_filesystem": force_filesystem, "force_geometry": force_geometry}
    unexported = 0
    for volume, resolved, label in _volume_mounts(compound_path, force):
        mount = resolved.mount
        target_dirpath = host_dir / _volume_dirname(volume) if label else host_dir
        target_dirpath.mkdir(exist_ok=True)
        typed_metadata = _resolve_metadata_lens(metadata_lens, False, mount) is Lens.TYPE_DATE
        unexported += export_host_tree(
            mount,
            resolved.path or mount.path_root(),
            target_dirpath,
            meta_format=resolved_meta_format,
            owner=owner,
            typed_metadata=typed_metadata,
            warn=lambda message, label=label: print_warning(f"warning: {label}{message}"),
            on_exported=(lambda name: click.echo(name, err=True)) if verbose else None,
        )
    if unexported:
        plural = "" if unexported == 1 else "s"
        click.echo(f"{unexported} object{plural} could not be exported", err=True)
        raise SystemExit(int(ExitCode.DATA_ERR))


@cli.command(name="import")
@click.argument("compound_path", metavar="OUTER_PATH:INNER_PATH")
@click.argument("host_dir", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--meta-format",
    type=MetaFormatChoice(),
    default=None,
    help="Metadata format to read from host files.",
)
@click.option("-v", "--verbose", is_flag=True, help="Show import progress.")
@_typestamp_options
@force_options
def import_cmd(
    compound_path: str,
    host_dir: Path,
    meta_format: str | None,
    verbose: bool,
    filetype: str | None,
    datestamp: str | None,
    force_filesystem: str | None,
    force_geometry: str | None,
) -> None:
    """Bulk-import a host directory into an image, or the directory a path addresses.

    With no in-image path the files land in the root; ``image::2``
    imports onto the second side of a double-sided DFS disc. A ``.`` in a
    host name with no sidecar name to recover becomes ``/``, as RISC OS's
    DOSFS reads it (``README.TXT`` arrives as ``README/TXT``).

    Each file and directory keeps its datestamp: one its metadata encodes,
    else its host modification time (read as UTC) where the image can hold
    it without losing anything — not on 8-bit ADFS, and on ADFS not for a
    file whose metadata gives real load/exec addresses.

    ``--filetype`` / ``--datestamp`` apply the same type or date to every
    imported file, overriding what a sidecar or filename suffix would set;
    ``--datestamp`` restamps every imported directory too.

    The INF extra info fields ``export`` writes are read back: a
    directory's attribute file gives its name, access and title, ``OPT4``
    on ``!BOOT`` sets the boot option, and a drive attribute file beside
    ``HOST_DIR`` sets the disc title and boot option (``TITLE``, ``OPT``)
    when importing into the root. A file whose sidecar ``CRC`` or
    ``CRC32`` does not match its data is imported with a warning, as is a
    title or boot option the image cannot take.
    """
    from oaknut.file import DEFAULT_IMPORT_META_FORMATS, MetaFormat
    from oaknut.filesystem import Datestamped, Filetyped, import_host_tree

    if meta_format is not None and meta_format != "none":
        meta_formats = (MetaFormat(meta_format),)
    else:
        meta_formats = DEFAULT_IMPORT_META_FORMATS

    filetype_number, when = _parse_typestamp_options(filetype, datestamp)
    with resolve_mount(
        compound_path,
        writable=True,
        force_filesystem=force_filesystem,
        force_geometry=force_geometry,
    ) as resolved:
        mount = resolved.mount
        # Fail before importing anything if the overrides cannot apply.
        if filetype_number is not None and not isinstance(mount, Filetyped):
            raise FSError(
                f"{resolved.filesystem} files carry no filetype",
                exit_code=ExitCode.OS_FILE,
            )
        if when is not None and not isinstance(mount, Datestamped):
            raise FSError(
                f"{resolved.filesystem} files carry no datestamp",
                exit_code=ExitCode.OS_FILE,
            )
        import_host_tree(
            mount,
            resolved.path or mount.path_root(),
            host_dir,
            meta_formats=meta_formats,
            filetype=filetype_number,
            datestamp=when,
            warn=_print_access_warning,
            on_imported=(lambda name: click.echo(name, err=True)) if verbose else None,
        )


# ---------------------------------------------------------------------------
# Filesystem-contributed commands
# ---------------------------------------------------------------------------
# Each installed filesystem package may contribute admin subcommands — e.g.
# `disc afs init`, `disc adfs generate-dsc`, `disc dfs expand` — on the
# `oaknut.command` axis. Attach them to the root group; they inherit the
# handled_errors boundary, `--debug`, and exit codes because AliasGroup.invoke
# wraps the whole dispatch (including nested groups).
for _contributed_command in contributed_commands():
    cli.add_command(_contributed_command)

# With the whole tree assembled, render every command's help with RST
# inline markup stripped — the docstrings keep their markup for the Sphinx
# command reference, but a terminal sees plain text, not stray backticks.
use_plain_help(cli)
