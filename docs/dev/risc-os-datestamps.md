# RISC OS / ADFS datestamps: what the value means

Status: settled. Records why oaknut reports ADFS (and PanOS DFS) datestamps
**at face value**, with no timezone or daylight-saving interpretation, and the
authoritative basis for that decision.

For the bit-level packing (the `&FFF` marker, the 12-bit filetype, the 40-bit
centisecond count split across load/exec) see the implementation in
`oaknut.file.datestamp` and `docs/dev/panos-dfs-timestamps.md` for the DFS
variant. This document is only about the **semantics** of the stored instant.

## The question

The field stores a 40-bit count of centiseconds since 1900-01-01 00:00:00, but
the disc records **no timezone**. So what does that instant represent — UTC, or
local wall-clock? And how should a tool display it?

## The authoritative answer

From discussion on Stardot (research by Sophira, and confirmed by Stuart Swales
— the author of the RISC OS filesystem code, which is as authoritative as it
gets):

- **RISC OS 3 and later** store file datestamps in **UTC**. The Filer displays
  them adjusted to the machine's currently-configured timezone **and DST**.
- The adjustment is **proleptic**, not historical: it applies the *current*
  offset to every file regardless of whether DST was actually in force on that
  file's date. So a file saved at 09:00 on 1 February, viewed in June, is shown
  by the Filer as 10:00 on 1 February — wrong by civil time, but a defensible
  choice in the absence of a historical timezone/DST database.
- **RISC OS 2 and earlier** did **not** correct the clock: they used the
  uncorrected system clock, which was **usually set to local time**. Files
  datestamped in the 1980s (Arthur / RISC OS 2 era) are therefore *very likely*
  local-time, not UTC.

So the meaning of the stored instant is **era- and configuration-dependent**,
and nothing on the disc records which convention was used. A 1986 file is most
likely local wall-clock; a modern one is UTC; oaknut cannot tell them apart.

## oaknut's decision: report at face value

oaknut decodes the stored centisecond count to a naive `datetime` and displays
it **verbatim** — no timezone conversion, no DST adjustment, no guess about
which era's convention produced it. Consequences:

- Output is **reproducible** and independent of the host machine's locale,
  timezone, or the season in which you happen to run it. Two people in
  different countries see the same value for the same file.
- It is the **faithful** value: for a local-time-era file it is the wall-clock
  that was really on the clock at save time; for a UTC-era file it is the UTC
  instant. We surface exactly what is on the disc and let the user interpret.
- A RISC OS Filer on a DST-active machine will read **up to an hour ahead** of
  oaknut (it is applying the proleptic local-time adjustment described above).
  This is expected, not a discrepancy in oaknut.

The same face-value policy applies to PanOS DFS timestamps
(`docs/dev/panos-dfs-timestamps.md`), which are additionally lossy and unmarked.

## Crossing into a fixed reference frame: naive is UTC

Reading and display never need a reference frame — and copying a datestamp
between Acorn filesystems does not either, because all of them (ADFS, AFS,
PanOS DFS) store **floating** wall-clock values with no fixed instant, so an
Acorn→Acorn copy is a pure passthrough.

A frame only has to be chosen when a datestamp crosses into a filesystem that
stores an **absolute** instant. The first such case is the **host filesystem**:
POSIX `mtime` is seconds since 1970 in **UTC**. So the question arises if/when
oaknut preserves datestamps as host modification times across the host
boundary, or vice versa — that is, on any of the four host-boundary commands
`disc get`, `disc put`, `disc export` and `disc import` (`get`/`put` are the
single-file forms of `export`/`import`, and cross exactly the same boundary).

**Decision — the default is: interpret a naive Acorn datestamp as UTC.** That
is, the stored wall-clock digits are taken to *be* UTC, with **no numeric
shift** — crossing the floating↔absolute boundary only attaches or strips a
`UTC` tzinfo; the displayed time never changes. This keeps the conversion
deterministic and independent of the host's locale, consistent with the
face-value policy above. A naive `12:05:10.57` becomes `12:05:10.57Z`, full
stop.

A future **`--assume-timezone`** option on the boundary commands would let a
user override this when they *know* a disc holds local time — for example a
RISC OS 2 / Arthur-era disc known to have been written in `Europe/London` —
shifting the value accordingly. Absent that flag, naive means UTC.

This is implemented by `oaknut.file.host_datestamp` / `set_host_datestamp`,
used by the host-boundary layer in `oaknut.filesystem.host` (and by AFS's own
`import_host_tree`). The capability did not need a `datestamp_reference`:
every Acorn filesystem is floating and the host is the only absolute frame,
so the one conversion lives at the host boundary. `--assume-timezone` remains
future work.

## Preservation across copies

Copies **preserve** datestamps by default, as RISC OS `*Copy` does, and restamp
only on request (`*Copy`'s `S` option; oaknut's `datestamp=` / `--datestamp`).
This holds for directories as for files:

- **Image to image** (`oaknut.filesystem.plan_copy`/`apply_copy`, behind
  `disc cp` and `disc gather`; AFS `merge()`): each object takes its source's
  datestamp, re-encoded in the destination's own form. An object with none to
  carry — a DFS file, an 8-bit ADFS directory — is datestamped as new.
- **Image to host** (`export_host_tree`/`export_host_file`, behind `disc export`
  and `disc get`): each host file and directory takes its source's datestamp as
  mtime; a directory's is set after its contents are written. Under the
  `addresses` lens a Filetyped mount's load/exec are addresses, so no date is
  read from them.
- **Host to image** (`import_host_tree`/`import_host_file`, behind `disc import`
  and `disc put`): a datestamp the metadata encodes wins — but not the zero date
  a `,xxx` filename suffix implies, which carries only a filetype. Otherwise the
  host mtime is taken where it costs nothing: always on AFS (its date sits
  beside the addresses), on RISC OS ADFS only for an object whose metadata gives
  no real load/exec addresses (the datestamp would displace them), and never on
  8-bit ADFS, whose load/exec hold addresses by default.

A new object made outright is datestamped with the time of its creation, as
RISC OS and the Level 3 File Server do. On RISC OS the stamp comes from
FileSwitch, not FileCore — FileCore stores whatever load/exec it is handed
(`MyOsFile` passes the caller's R2/R3 straight to `MakeDirEntry`):

- **Directories** — `OS_File 8` (and so `*CDir`) creates "as data stamped
  now": FileSwitch `s/OSFile`, `DeleteCreateFileOp`, loads `FileType_Data`
  into R2 and calls `SReadTime` (`s/FSCommon`), which builds the
  `&FFFtttdd` load and low-word exec from the real-time clock. `*Copy`
  creates destination directories the same way (`s/FSUtils`,
  `CopyDirectory`: "Create directories with type=Data … Stamped now").
- **Files created by opening** — `OSFind` create-for-update reaching FileCore
  stamps the new file Data + now (`ReadTimeDate`, FileCore `s/FileCore30`,
  called from `MyOpenFile` in `s/FileCore70`).

Sources: RISC OS Open's FileSwitch (`4bf6d5e`, 2025-12-12) and FileCore
(`47b5c8c`, 2026-01-07); the code is unchanged back to the 1996 RISC OS 3.60
import. The corpus agrees: all 75 directories on the Arthur and RISC OS 3.10
discs in `tests/data/images/adfs-riscos/` carry `&FFFFFDxx`. Note that RISC OS
*reports* a directory's type as `&1000` (`&2000` for an application); that is
derived, not the stored `&FFD`.

oaknut does the same for a directory (`mkdir`) on any filesystem
that dates directories, and for an ADFS file written with no load/exec addresses on
the RISC OS formats (`ADFSPath.write_bytes()` stamps Data `&FFD`, or a replaced
typed file's own type). `make_directory(datestamp=...)` and
`write_bytes(datestamp=...)` fix it for reproducible output. Copies and imports
pass addresses a source does not supply as unknown (`None`), so that new-file
stamp stands rather than being overwritten with zeros.

## When a load/exec pair *is* a datestamp

Separate from what the instant means is the prior question of whether the
load/exec pair should be read as a filetype + datestamp at all. The `&FFF`
marker (top twelve bits of the load address set) is necessary but **not
sufficient**: it overlaps genuine addresses. RISC OS FileSwitch treats a
pair as *not* datestamped when any of these hold (from the FileSwitch source,
quoted by Gerald Holdsworth on Stardot):

| load | exec | meaning |
|---|---|---|
| `&00000000` | `&FFFFFFFF` | command file |
| `&FFFFFFFF` | `&FFFFFFFF` | command file |
| `< &FFF00000` | any | load/exec address pair (no marker) |
| `nnnnnnnn` | `nnnnnnnn` (load == exec) | address pair (e.g. a BBC `&FFFF0900`) |

All four collapse to one condition: **datestamped iff the marker is set *and*
`load != exec`.** oaknut encodes exactly this in
`oaknut.file.datestamp.is_datestamped(load, exec)`, used by `decode_datestamp`
and by the ADFS/AFS filesystem mounts. Without the `load != exec` clause a
module load address such as `&FFFFFA00/&FFFFFA00` decodes to a spurious date
in the 1900–1901 window (the only range a 32-bit exec word reaches when the
load's low byte — the datestamp's top eight bits — is zero); genuine Acorn
dates cannot fall there, since the hardware postdates the 1980s.

oaknut deliberately does **not** adopt J.G.Harston's stricter, size-dependent
heuristics (rejecting `exec == &FFFFFFFF`, or `load == &FFFFxxxx` with `exec`
inside the loaded image, or `load` in `&FFFF3000..&FFFF7FFF`). They exceed what
FileSwitch does and can hide genuine early dates; the `--metadata-lens=addresses`
override already covers any residual coincidence.

Note this rule is the **display / interpretation** rule for a live filesystem.
The archival conventions (SparkFS extra fields, INF sidecars, RISC OS filename
suffixes) record a filetype from the bare marker even for a `load == exec`
pair — real archives (e.g. the SJ Research NetUtils Econet commands, all
`&FFFF0Exx/&FFFF0Exx`) depend on it for a faithful round-trip — so
`AcornMeta.is_filetype_stamped` stays the pure structural marker and the
`load != exec` rule lives in the datestamp/mount layer.

## Sources

- Stardot thread "oaknut-disc : DFS, ADFS and AFS0 (L3FS) tools", June 2026 —
  Sophira's research that RISC OS stores datestamps in UTC and the Filer
  applies the prevailing (proleptic) timezone + DST on display; and Stuart
  Swales's clarification that RISC OS 2 and earlier used the uncorrected,
  usually local-time, system clock.
- Same thread, July 2026 — Gerald Holdsworth quoting the RISC OS FileSwitch
  source for the "not date stamped" cases, and J.G.Harston's stricter
  heuristic, prompted by acheton1984's Disc Image Manager (DIM) report.
