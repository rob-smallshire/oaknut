Metadata across the host boundary
=================================

Acorn files carry side-channel metadata that does not exist on a
modern host filesystem:

- a 32-bit **load address** (where the file goes in memory),
- a 32-bit **exec address** (where execution starts after load),
- an **access byte** (owner and public read, write, execute and lock), and
- on RISC OS files, a 12-bit **filetype** encoded inside the load
  address.

A plain ``cp image.ssd:$.HELLO hello`` would lose every byte of
this — host filesystems do not have a column for "Acorn exec
address". The four commands that cross the host boundary —
``disc get``, ``disc put``, ``disc export``, ``disc import`` —
therefore accept a ``--meta-format`` option that names how
metadata is carried over the boundary. The choice has trade-offs,
and the wrong choice silently loses information. This page describes
what each format does in ``disc`` and when each is the right pick;
:doc:`/host-metadata` describes the conventions themselves and where
they come from.


The four commands that cross the host boundary
----------------------------------------------

.. list-table::
   :header-rows: 1
   :widths: 22 25 53

   * - Command
     - Direction
     - Default ``--meta-format``
   * - ``disc get COMPOUND_PATH [HOST_PATH]``
     - image → host (one file)
     - ``inf-trad``
   * - ``disc put COMPOUND_PATH [HOST_PATH]``
     - host → image (one file)
     - import cascade (see :ref:`metadata-import-cascade`)
   * - ``disc export COMPOUND_PATH HOST_DIR``
     - image → host (whole tree)
     - ``inf-trad``
   * - ``disc import COMPOUND_PATH HOST_DIR``
     - host → image (whole tree)
     - import cascade

``disc cp`` between two image specs does **not** appear here — it
copies inside oaknut's own representation, so metadata travels
fully without needing a host side-channel. ``disc cat`` and
``disc type`` print only the file's bytes and never touch
metadata.


The ``--meta-format`` choices
-----------------------------

Every host-boundary command accepts the same seven values:

.. list-table::
   :header-rows: 1
   :widths: 20 25 55

   * - Value
     - What it carries
     - On-disk shape
   * - ``inf-trad``
     - filename, load, exec, length, attr
     - ``foo.bin`` plus ``foo.bin.inf`` containing
       ``$.FOO FFFF1900 FFFF8023 00000040 13`` (see `Traditional .inf
       files`_ below)
   * - ``inf-pieb``
     - owner, load, exec, perm
     - ``foo.bin`` plus ``foo.bin.inf`` in the PiEconetBridge form
       ``owner load exec perm [homeof]``: no filename field, and
       PiEB's own ``perm`` layout (below)
   * - ``xattr-acorn``
     - load, exec, attr
     - ``foo.bin`` plus extended attributes
       ``user.acorn.load``, ``user.acorn.exec``,
       ``user.acorn.attr`` (uppercase hex)
   * - ``xattr-pieb``
     - load, exec, attr, owner
     - ``foo.bin`` plus extended attributes
       ``user.econet_load``, ``user.econet_exec``,
       ``user.econet_perm`` (PiEB layout), ``user.econet_owner``
   * - ``filename-riscos``
     - load, exec or filetype
     - Filename rewritten: ``foo,xxx`` for a filetype-stamped
       file under the type-date lens, ``foo,load-exec``
       (variable-width lowercase hex) otherwise
   * - ``filename-loadexec``
     - load, exec
     - Filename rewritten: ``foo,load-exec`` for every file,
       filetype-stamped or not
   * - ``none``
     - nothing
     - Just the bytes. Metadata is lost.

Pick based on what you want next:

**You want a single, widely-understood, archival-safe sidecar.**
Use ``inf-trad`` (the default). The ``.inf`` companion file is a
short text line every Acorn-era utility recognises, and it travels
through ZIP, tar, rsync, dropbox, USB sticks, and email
attachments unchanged.

**You are talking to a PiEconetBridge file server.**
Use ``inf-pieb`` (when staging files on disc) or ``xattr-pieb``
(when storing on a Linux filesystem PiEconetBridge will serve
from). These omit the Acorn filename field but include the Econet
owner ID — pass ``--owner N`` to set it. PiEconetBridge stores
permissions in its own ``perm`` byte, which swaps the lock (``&04``)
and execute-only (``&08``) bits relative to the Acorn access byte and
uses ``&80`` for hidden, which ``disc`` holds as the hidden attribute;
``disc`` translates it in both directions, so access always reads and
prints the Acorn way.

**You want zero sidecar clutter and zero filename changes.**
Use ``xattr-acorn``. The metadata lives in extended attributes
attached directly to the file on disc. Caveat: xattrs survive
local copies on Linux/macOS but do not cross tar, ZIP, FAT,
SMB/CIFS shares, or most network protocols.

**You want metadata to survive any host conversion.**
Use ``filename-riscos`` or ``filename-loadexec``. The metadata is in
the filename, so anything that preserves the filename preserves
the metadata. Both write the forms RISC OS LanManFS and the RPCEmu
and Arculator ``HostFS`` modules read. ``filename-riscos`` writes
``,xxx`` for a filetyped file and ``,load-exec`` for one with load
and exec addresses, deciding which by the filing system's
:ref:`metadata lens <metadata-lens>`: a DFS or 8-bit ADFS file is
always written as ``,load-exec``, so its I/O-processor addresses
survive. ``filename-loadexec`` writes ``,load-exec`` for every file,
keeping a filetyped file's datestamp in the name as well.

``filename-mos`` is a deprecated name for ``filename-loadexec``,
accepted with a warning.

**You explicitly do not want metadata** (the file is plain data and
will not go back).
Use ``none``. The file is written or read as raw bytes only.


.. _metadata-import-cascade:

What gets tried on import
-------------------------

``disc put`` and ``disc import`` without ``--meta-format`` try
each metadata source in turn, stopping at the first that yields
results:

1. **Traditional INF sidecar** — ``foo.bin.inf`` next to the data
   file. The line is parsed for load, exec, attr, and (for the
   traditional form) filename.
2. **Acorn xattrs** — ``user.acorn.*`` first; if absent, the
   reader also tries the PiEconetBridge ``user.econet_*``
   namespace before giving up on xattrs. A separate explicit
   ``--meta-format xattr-pieb`` cascade step would therefore be
   unreachable.
3. **Filename suffix** — ``,xxx``, ``,load-exec`` or
   ``,llllllll,eeeeeeee`` at the end of the host filename.

If none of the three yield metadata, the file is imported with
``load_address=0``, ``exec_address=0``, and the access a new file gets
on the destination: ``WR/R`` on ADFS, ``WR/`` on AFS and DFS. When a
sidecar does record access, ``disc put`` and ``disc import`` both apply
it; ``--access`` on ``put`` overrides it.

Traditional .inf files
~~~~~~~~~~~~~~~~~~~~~~

A traditional ``.inf`` is read and written per the `Stardot INF format
specification <https://github.com/stardot/inf_format/blob/main/inf_format_full.md>`_,
with J.G. Harston's choices (`Storing Acorn/BBC metadata on other systems
<https://mdfs.net/Docs/Comp/BBC/Filing/Metadata>`_) where it leaves room:

- Fields may be dropped from the right, down to ``name load``. A missing
  exec address is the load address, and a missing access field means
  ``&33`` (``WR/WR``).
- A lock marker — ``Locked``, ``LOCKED`` or a bare ``L``, as DFS-era tools
  write in place of the length or access — means ``&19`` (``LR/R``).
- A symbolic access field is case-sensitive: upper-case letters are the
  owner's rights and lower-case the public's, so ``WRr`` is ``WR/R`` and
  ``LWR`` is ``LWR/``. ``D`` is ignored. The slash form ``disc`` itself
  uses (``WR/R``) is also accepted, case-insensitively, as on the command
  line.
- Six-digit DFS-style addresses such as ``FF0E00`` are widened to
  ``&FFFF0E00``.
- A lock marker on a line with the old ``TAPE`` prefix means ``*RUN``-only
  (``&04``, owner ``E`` without ``R``), as bbcim defines it for cassette
  files.
- Names may be quoted and percent-encoded (``"MY FILE"``, ``"A%22B"``); the
  ``TAPE`` prefix and ``NEXT`` are recognised.

Extra info fields (``KEY=VALUE`` after the access) carry what a file's
own metadata cannot, as Disc Image Manager arranges them:

.. list-table::
   :header-rows: 1
   :widths: 20 30 50

   * - Field
     - Written on
     - Meaning
   * - ``OPT4``
     - ``!BOOT``'s sidecar
     - The disc's boot option.
   * - ``TITLE``, ``OPT``
     - the drive attribute file, ``out.inf`` beside the export
       directory ``out``
     - The disc title and boot option. Written when a whole disc is
       exported.
   * - ``DIRTITLE``
     - a directory's attribute file, ``Games.inf`` beside ``Games``
     - The directory's title (ADFS). The attribute file also keeps the
       directory's Acorn name and access.
   * - ``CRC``, ``CRC32``
     - (not written)
     - A CRC16/XMODEM or ZIP-style CRC-32 of the data, checked on import.

``disc import`` and ``disc put`` apply each of these where the image can
hold it; a title or boot option it cannot take, and a CRC that does not
match the data, are reported as warnings. Other fields are kept on the
parsed metadata but have no effect.

``disc get`` and ``disc export`` write 8-digit addresses and a 2-digit hex
access byte, and quote and percent-encode any name that needs it. A name
is written in the image's own character set, as its bytes are stored on
the disc: on DFS, ``£`` is byte ``&60``, so the sidecar for ``$.COST£``
holds that byte, not Latin-1's ``&A3``. ``disc put`` and ``disc import`` decode a sidecar name in the
destination image's character set. A ZIP
member without Acorn attributes has access ``&33``, and its bundled
``.inf`` files are read by the same rules.

To override the cascade, pass ``--meta-format VALUE`` and only
that format is consulted. Pass ``--meta-format none`` to ignore
all metadata sources and import bytes only.


Overriding metadata at import time
----------------------------------

``disc put`` also accepts ``--load HEX`` and ``--exec HEX`` for
ad-hoc cases that don't fit any of the sidecar formats — for
example, putting a freshly-built binary onto a disc with an
explicit load address::

    disc put 'hello.ssd:$.PROG' build/prog.bin --load 0x1900 --exec 0x1900

These override whatever the chosen ``--meta-format`` would have
read. ``--access`` does the same for the file's access; see
`File access`_ below.


File access
-----------

Access is written as an *access string*: the owner's rights to the left
of a ``/``, the public's (other users of a file server) to the right.

.. list-table::
   :header-rows: 1
   :widths: 10 90

   * - Letter
     - Meaning
   * - ``R``
     - may be read (and ``*RUN``)
   * - ``W``
     - may be written
   * - ``E``
     - may be executed; for the owner without ``R``, the file is
       ``*RUN``-only
   * - ``L``
     - locked: may not be deleted, renamed or overwritten
   * - ``P``
     - private, written before the owner's letters: the public may not
       delete, rename or overwrite it (bit 7 of the access byte, the same
       as ``L`` after the ``/``)

So ``WR/R`` is owner read and write with public read, and ``LR/`` a
locked, read-only file other users cannot read. ``E/`` is a ``*RUN``-only
file: it may be run but not loaded, the copy protection ROMFS and
cassette files use. Most filing systems treat a readable file as
executable, so ``E`` is shown only when neither ``R`` nor ``W`` is,
for the owner and the public alike (``WR/E``). The same value can be
given as the hex access byte (``0x13``, ``19``), which ``disc ls -H``
displays.

Each filing system stores what it can. DFS records only a lock bit,
which also means read-only, so a DFS file reads as ``WR/`` or ``LR/``
and writing to DFS keeps only ``L``. ADFS stores owner ``R``, ``W``,
``E`` and ``L``, public ``R``, ``W`` and ``E``, and ``P`` (New-format
D, E and F discs drop both execute bits and ``P``); AFS stores owner
and public ``R`` and ``W`` and ``L``;
ROMFS whether a file is readable (``R/``) or ``*RUN``-only (``E/``). A copy between filing systems keeps as much as the
destination can store — so a file copied from DFS arrives with no public
access. A ``*RUN``-only file (``E/``) copied to a filing system that cannot
store execute — AFS, DFS, or a New-format (D, E, F) ADFS disc — becomes
readable (``R/``) there instead, and ``disc`` warns that the copy protection
was not kept.

To change access:

- ``disc chmod`` (Acorn alias ``*ACCESS``) sets it on existing files,
  with wildcards and ``-r``; ``--dry-run`` lists what would change.
- ``--access`` on ``disc cp`` and ``disc put`` sets it as the files are
  written.

Both take an absolute string (``R/R``, ``0x19``), which replaces the
access, or an incremental one starting with ``+`` or ``-``, which edits
it: ``+/R`` grants public read, ``-W`` removes owner write, and clauses
combine (``+L-W``). On a Level 3 File Server, binaries other users run —
the contents of ``$.Library``, shared games — need public read::

    disc cp -r 'game.dsd::0.G' 'scsi0.dat:afs:$.EliteGame' --access +/R
    disc chmod 'scsi0.dat:afs:$.Library.Elite*' R/R


Where the in-image name comes from
----------------------------------

An Acorn filename can hold characters a host filename cannot. A ``/``
is an ordinary character in an Acorn leaf but the host's path
separator, while ``.`` is Acorn's separator and so never appears in a
leaf. ``disc export`` and ``disc get`` swap the two, as RISC OS's DOSFS
does: ``METAL/2`` on disc is ``METAL.2`` on the host, with the true name
in the sidecar. Other exporters transliterate differently — some store
``test8/3`` as ``test8_3`` — which is why the sidecar's name wins. On
import, ``disc`` chooses the in-image leaf name highest-priority first
from:

1. ``--name`` — an explicit override (``disc put`` only), for a leaf
   the path syntax cannot express: one containing ``.`` (the Acorn
   separator), a leading space, or a file under a non-``$`` root.
2. the destination leaf, when ``disc put`` is given one that names a
   file (``disc put img:$.PROG file`` names it ``PROG``).
3. the Acorn name the metadata source carries — a traditional INF's
   filename field, or a filename-encoded name — recovering the name
   the host filename transliterated.
4. the host filename, with any encoded suffix stripped and ``.``
   swapped back to ``/`` (a bare ``READ.ME`` arrives as ``READ/ME``).

A ``disc put`` destination that names a *directory* — the root
``$``, or an existing directory — puts the file *into* it under the
derived name, so the sidecar name is used::

    disc put tube.ssd:$ original/test8_3 --meta-format inf-trad
    # -> in-image file  test8/3   (from the INF, not the host's test8_3)

``disc import`` always targets a directory, so every file it imports
uses its sidecar name where one is present, else the host filename.


Mixing formats in one direction
-------------------------------

The chosen format applies uniformly across a bulk command —
``disc export`` writes every file in the chosen ``--meta-format``.
For mixed exports (some files as INF, others as RISC OS filenames)
run ``disc get`` per file with different ``--meta-format``
values.

Imports are more flexible because the default cascade tries
multiple formats per file, so a host directory mixing INF
sidecars, xattr'd files, and filename-suffixed files imports
correctly as one ``disc import HOST_DIR`` invocation.


Datestamps are reported at face value
-------------------------------------

A RISC OS file's datestamp (held in the load/exec fields alongside
the filetype) is a count of centiseconds since 1900 with **no
timezone** recorded. ``disc ls``, ``disc stat`` and ``disc
get-datestamp`` report it **exactly as stored** — no timezone or
daylight-saving conversion, and no guess about which era's
convention produced it.

This matters because the meaning of the stored instant is not
fixed: RISC OS 3 and later store datestamps in UTC, while RISC OS 2
and earlier (the Arthur era) used the uncorrected system clock,
usually set to local time. The disc does not record which. Reporting
verbatim keeps oaknut's output reproducible and independent of where
or when you run it.

One visible consequence: a RISC OS Filer adjusts datestamps to the
machine's *current* timezone and daylight-saving setting when it
displays them (a proleptic adjustment that ignores whether DST was
actually in force on the file's date). So on a DST-active machine the
Filer can read up to an hour ahead of what oaknut reports. That is
the Filer applying a local-time conversion oaknut deliberately does
not — not a disagreement about the bytes.


Datestamps are preserved
------------------------

Copying keeps datestamps, as RISC OS ``*Copy`` does. Every file and
directory that ``disc cp`` or ``disc gather`` copies keeps the datestamp
of the object it came from, re-encoded in the destination's own form; an
object with no datestamp to carry is datestamped as new. ``--datestamp``
(``now`` or an ISO 8601 time) restamps everything a command writes
instead, like ``*Copy``'s ``S`` option — on ``cp``, ``gather``,
``put``, ``import``, ``mkdir``, ``afs init`` and ``afs merge``.

A script that must write the same image every time can give each of these
a fixed date. ``afs init --datestamp`` also sets the creation date of the
AFS partition, which nothing else can change. On AFS, ``put`` takes
``--datestamp`` along with ``--load`` and ``--exec``.

To check a rebuilt image against an earlier one, use ``disc compare``. It
ignores what nobody using the disc would see, such as directory sequence
numbers, which can change from one version of ``disc`` to the next.

Across the host boundary a datestamp travels as the host object's
modification time, the stored value read as UTC with no shift:

- ``disc export`` and ``disc get`` set each host file's (and directory's)
  modification time from its datestamp;
- ``disc import`` and ``disc put`` keep a datestamp the metadata already
  encodes, and otherwise take the host modification time — except on
  8-bit ADFS, whose load/exec hold addresses, and on ADFS for a file
  whose sidecar or ``--load``/``--exec`` gives real addresses, which a
  datestamp would displace. AFS keeps its date beside the addresses, so
  it always takes one.

A file written onto a RISC OS disc with no addresses is stamped as RISC
OS stamps a file it saves: a Data (``&FFD``) file — or, when it replaces
a typed file, that file's type — dated now. So a host file imported with
no metadata becomes a Data file dated by its host modification time, and
data piped into ``disc put`` a Data file dated now. The 8-bit ADFS
formats keep zero addresses.


DFS host (I/O processor) addresses
----------------------------------

A DFS catalogue holds load and execution addresses in 18 bits. When the
top two of those bits are both set, the address belongs to the I/O
processor rather than a Second Processor, and DFS reports it as the
32-bit value ``&FFFFxxxx``; any other pattern is a Second Processor
address below ``&30000``. oaknut reads the same values, so a file copied
from DFS to AFS or ADFS still loads and runs in the I/O processor, and
the ``.inf`` sidecar ``disc get`` writes records ``FFFF1900``.

DFS listings show the low three bytes, as ``*INFO`` does — ``FF1900`` —
while the machine formats (``--as json``, ``--as tsv``) carry the full
value. Writing ``&FFFF1900``, ``&FF1900`` or the raw ``&31900`` to DFS
stores the same address. A 32-bit address with bits 16 and 17 both set,
such as ``&00031900``, has no separate DFS form: it reads back as
``&FFFF1900``.


.. _metadata-lens:

Address or datestamp? ``--metadata-lens``
-----------------------------------------

On ADFS a file's load/exec fields hold *either* a real address pair
*or* a filetype-and-datestamp — distinguished by the RISC OS marker
"the top twelve bits of the load address are ``&FFF``". But that
marker overlaps genuine addresses — the ``&FFFFxxxx`` host-address
convention and the ``&FFFFFFFF`` "unset" sentinel both trip it — so
the reading cannot be chosen reliably from a single file's bytes. It
is a *format* question: on DFS and the 8-bit ADFS shapes (S/M/L) a
load/exec pair is almost always a genuine address, while on the
Arthur and RISC OS ADFS shapes (D, E, F and their successors) it is
almost always a filetype and datestamp.

``disc ls`` and ``disc stat`` therefore default to a **lens** each
filing system declares. Under the *type-date* lens a marked file
shows *Filetype* and *Datestamp* columns and its raw load/exec are
hidden from the human view (they are only the encoding); under the
*addresses* lens the *Load* and *Exec* columns are shown and the
decode is suppressed. The raw values are never lost either way — they
stay in ``--as json`` / ``--as tsv`` output, and ``disc get-load`` /
``disc get-exec`` always report them.

Override the default with **``--metadata-lens``**:

- ``--metadata-lens=addresses`` forces the *Load*/*Exec* reading — use
  it when a RISC OS disc holds a genuinely addressed file, or when a
  coincidental ``&FFF`` shows a spurious date.
- ``--metadata-lens=type-date`` forces the filetype/datestamp reading
  — use it to see a filetype you set on an 8-bit ADFS disc, which
  defaults to addresses.
- ``--metadata-lens=auto`` (the default) follows the filing system.

It never changes the stored bytes. On ``disc ls`` and ``disc stat``
it changes the display. On ``disc get`` and ``disc export`` it decides
how ``--meta-format filename-riscos`` names a marked file: ``,xxx``
under the type-date lens, ``,load-exec`` under the addresses lens.
The ``,load-exec`` form keeps every bit of the load and exec words,
so a file that RISC OS wrote to an 8-bit disc, read under the default
addresses lens, loses nothing but a readable filetype in its name;
pass ``--metadata-lens=type-date`` to get ``,xxx`` names from such a
disc. Set ``OAKNUT_DISC_METADATA_LENS=addresses`` (or ``type-date``)
to make a reading the default across commands.

A filing system that keeps its datestamp *outside* load/exec — the
Acorn File Server, with its native two-byte date — is unaffected by
the lens: its *Datestamp* column shows under either reading, alongside
the real load/exec addresses.

.. note::

   ``--raw-addresses`` (and ``OAKNUT_DISC_RAW_ADDRESSES``) is a
   deprecated alias for ``--metadata-lens=addresses``, retained for
   existing scripts.


Cross-host gotchas
------------------

- **xattr survival depends on the filesystem and the transport.**
  Local Linux ext4 and macOS APFS preserve xattrs through ``cp``
  and ``mv``. ZIP, tar (without ``--xattrs``), FAT, exFAT, NTFS
  (the Linux driver), SMB/CIFS, and most cloud-storage clients
  strip them silently. If your files will travel, prefer
  ``inf-trad`` or ``filename-riscos``.
- **Sidecar files double the file count.** A directory of 1000
  Acorn files exported as ``inf-trad`` lands as 2000 host files.
  ``filename-riscos`` keeps the count at 1000 — useful for
  filename-sensitive contexts like ZIP archives.
- **Filename-encoded metadata changes the host filename.** A file
  saved as ``$.PROG`` with load address ``&1900`` and exec address
  ``&8023`` exports under ``filename-riscos`` as ``PROG,1900-8023`` —
  handy for round-trip preservation, but you cannot also use the host
  filename to identify the file.
- **The type-date lens reads I/O-processor addresses as a filetype.**
  An address such as ``&FFFF1900`` has the top twelve bits RISC OS
  uses to mark a filetype, so under ``--metadata-lens=type-date``
  ``filename-riscos`` writes the file as ``PROG,f19`` and its addresses
  are lost, as RISC OS ``HostFS`` would do. Under the addresses lens,
  the default for DFS and 8-bit ADFS, it writes
  ``PROG,ffff1900-ffff8023``.
- **The Acorn-side filename is only preserved by ``inf-trad``.**
  All other formats use the host filename as the disc-side
  filename on re-import. If your Acorn filenames contain
  characters the host rejects (or vice-versa), the only
  round-trip-safe format is ``inf-trad``.

When in doubt, ``--meta-format inf-trad`` is the safest default
for archival and the most widely supported across other
Acorn-aware tooling.
