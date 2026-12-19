``oaknut.filesystem``
=====================

The pluggable filesystem contract shared by the disc family. A
*filesystem* (Acorn DFS, Watford DFS, ADFS, AFS, …) is the unit of
extension, registered on the ``oaknut.filesystem`` entry-point axis.
Each :class:`~oaknut.filesystem.Filesystem` detects itself
(:meth:`~oaknut.filesystem.Filesystem.probe`), opens a region into a
:class:`~oaknut.filesystem.Mount` exposing a small core plus opt-in
capability protocols, and declares its physical
:class:`~oaknut.filesystem.Geometry` grammar.

Geometry (the physical byte→sector layout) and the filesystem (the
logical structure) are kept strictly apart.
:func:`~oaknut.filesystem.identify` runs the registered filesystems over
an image, ranks the candidates, and recurses into reserved regions to
build a per-partition :class:`~oaknut.filesystem.Identification` tree —
depending on, and importing, no concrete filesystem package.

Every name documented here is importable directly from
``oaknut.filesystem``.


The filesystem contract
-----------------------

.. autoclass:: oaknut.filesystem.Filesystem
   :members:

.. autodata:: oaknut.filesystem.FILESYSTEM_KIND

.. autodata:: oaknut.filesystem.FILESYSTEM_NAMESPACE


Capabilities
------------

A mount exposes a small required core (:class:`~oaknut.filesystem.Mount`)
plus whichever of these ``runtime_checkable`` protocols its filesystem
supports. Commands gate on the capability, never on the filesystem type,
so a filesystem that cannot do something simply does not implement the
protocol.

.. autoclass:: oaknut.filesystem.Mount
   :members:

.. autoclass:: oaknut.filesystem.Entry
   :members:

.. autoclass:: oaknut.filesystem.HierarchicalDirectories
   :members:

.. autoclass:: oaknut.filesystem.AcornMetadata
   :members:

.. autoclass:: oaknut.filesystem.Filetyped
   :members:

.. autoclass:: oaknut.filesystem.Datestamped
   :members:

.. autoclass:: oaknut.filesystem.Lens
   :members:

.. autoclass:: oaknut.filesystem.MetadataLensed
   :members:

.. autoclass:: oaknut.filesystem.Titled
   :members:

.. autoclass:: oaknut.filesystem.DirectoryTitled
   :members:

.. autoclass:: oaknut.filesystem.Bootable
   :members:

.. autoclass:: oaknut.filesystem.FreeSpace
   :members:

.. autoclass:: oaknut.filesystem.FreeMap
   :members:

.. autoclass:: oaknut.filesystem.FreeMapData
   :members:

.. autoclass:: oaknut.filesystem.Sized
   :members:

.. autoclass:: oaknut.filesystem.PhysicalGeometry
   :members:

.. autoclass:: oaknut.filesystem.DiscGeometry
   :members:

.. autoclass:: oaknut.filesystem.Compactable
   :members:

.. autoclass:: oaknut.filesystem.Validatable
   :members:

A finding a filesystem knows how to correct carries a
:class:`~oaknut.filesystem.Fix`, which ``disc repair`` applies.

.. autoclass:: oaknut.filesystem.Fix
   :members:

.. autofunction:: oaknut.filesystem.fix_of

.. autoclass:: oaknut.filesystem.RewritesImage
   :members:

.. autoclass:: oaknut.filesystem.StatusReporting
   :members:

.. autoclass:: oaknut.filesystem.StorageOrdered
   :members:

.. autoclass:: oaknut.filesystem.WildcardMatching
   :members:

.. autoclass:: oaknut.filesystem.WildcardSyntax
   :members:

.. autoclass:: oaknut.filesystem.NameGrammar
   :members:

.. autoclass:: oaknut.filesystem.UserDatabase
   :members:

.. autoclass:: oaknut.filesystem.VolumeFacts
   :members:

.. autoclass:: oaknut.filesystem.VolumeFact
   :members:

.. autoclass:: oaknut.filesystem.RegionHost
   :members:


Geometry
--------

The physical layout beneath a filesystem. A filesystem declares a
:class:`~oaknut.filesystem.GeometryGrammar` (named presets plus a
parameterised form), ``--geometry`` is resolved against it, and
:meth:`~oaknut.filesystem.Filesystem.probe` proposes one in the same
terms.

.. autoclass:: oaknut.filesystem.Geometry
   :members:

.. autoclass:: oaknut.filesystem.GeometryGrammar
   :members:

.. autofunction:: oaknut.filesystem.floppy_geometry

.. autofunction:: oaknut.filesystem.winchester_geometry

.. autofunction:: oaknut.filesystem.geometry_from_dsc

.. autofunction:: oaknut.filesystem.geometry_from_cfg

.. autoclass:: oaknut.filesystem.BeebScsiConfig
   :members:

.. autofunction:: oaknut.filesystem.region_reader

.. autodata:: oaknut.filesystem.FLOPPY

.. autodata:: oaknut.filesystem.WINCHESTER


Identification
--------------

The result model returned by :func:`~oaknut.filesystem.identify`: a tree
of per-region :class:`~oaknut.filesystem.Identification` nodes, each with
a :class:`~oaknut.filesystem.Confidence` and the
:class:`~oaknut.filesystem.Partition` it describes.

.. autoclass:: oaknut.filesystem.Confidence
   :members:

.. autoclass:: oaknut.filesystem.Identification
   :members:

.. autoclass:: oaknut.filesystem.Partition
   :members:

.. autoclass:: oaknut.filesystem.Volume
   :members:

A filesystem that declines a region returns a
:class:`~oaknut.filesystem.Rejection` naming the check that failed.
:func:`~oaknut.filesystem.survey` gathers every filesystem's verdict into a
:class:`~oaknut.filesystem.Survey`: the candidates, and why each of the
others declined.

.. autoclass:: oaknut.filesystem.Rejection
   :members:

.. autoclass:: oaknut.filesystem.Survey
   :members:

.. autofunction:: oaknut.filesystem.describe_bytes


The coordinator
---------------

Discovery and enumeration over the ``oaknut.filesystem`` axis. Every
installed filesystem package contributes automatically, so the set grows
with what is installed; nothing here imports a concrete filesystem.

.. autofunction:: oaknut.filesystem.identify

.. autofunction:: oaknut.filesystem.survey

.. autofunction:: oaknut.filesystem.filesystem_names

.. autofunction:: oaknut.filesystem.describe_filesystem

.. autofunction:: oaknut.filesystem.create_filesystem

.. autofunction:: oaknut.filesystem.creating_filesystem


Reading images
--------------

.. autoclass:: oaknut.filesystem.ImageReader
   :members:

.. autodata:: oaknut.filesystem.ImageSource

.. autofunction:: oaknut.filesystem.reader_for


Image decoders
--------------

.. automodule:: oaknut.filesystem.decoder
   :no-members:

.. autoclass:: oaknut.filesystem.ImageDecoder
   :members: recognises, decode, extensions

.. autoclass:: oaknut.filesystem.DecodedImage
   :members:


Copying between mounts
----------------------

A copy runs in two phases: :func:`~oaknut.filesystem.plan_copy` reads
everything it needs from the source into a
:class:`~oaknut.filesystem.CopyPlan`, and
:func:`~oaknut.filesystem.apply_copy` writes that plan to the destination.
The source is fully read before anything is written, so a copy within one
image is safe. Metadata crosses through the capabilities, so each
destination re-encodes a filetype or datestamp in its own form.

Each copied file and directory keeps the datestamp of the object it was
copied from, as RISC OS ``*Copy`` does by default; an object with none to
carry is datestamped as new. Passing ``datestamp=`` to
:func:`~oaknut.filesystem.apply_copy` restamps everything written instead,
like ``*Copy``'s ``S`` option.

.. autofunction:: oaknut.filesystem.plan_copy

.. autofunction:: oaknut.filesystem.apply_copy

.. autoclass:: oaknut.filesystem.CopyPlan
   :members:

.. autoclass:: oaknut.filesystem.DirectoryCopy
   :members:

.. autoclass:: oaknut.filesystem.FileCopy
   :members:

.. autofunction:: oaknut.filesystem.destination_access

.. autofunction:: oaknut.filesystem.wildcard_matcher


Comparing volumes
-----------------

Two images can hold the same disc and still differ byte for byte. To ask
whether they are equivalent to whoever uses them, take a
:class:`~oaknut.filesystem.Snapshot` of each mounted volume with
:func:`~oaknut.filesystem.take_snapshot`, and compare the two with
:func:`~oaknut.filesystem.compare_snapshots`, which returns a list of
:class:`~oaknut.filesystem.Difference`\ s. An empty list means that they
are equivalent. A snapshot keeps no mount open.

.. autofunction:: oaknut.filesystem.take_snapshot

.. autofunction:: oaknut.filesystem.compare_snapshots

.. autoclass:: oaknut.filesystem.Snapshot

.. autoclass:: oaknut.filesystem.Difference
   :members:

.. autoclass:: oaknut.filesystem.Aspect
   :members:
   :undoc-members:


Copying to and from the host
----------------------------

Trees and single files cross between a mount and the host filesystem
with their Acorn metadata in a host side-channel (see
:class:`~oaknut.file.MetaFormat`) and their datestamp as the host
object's modification time, the naive datestamp read as UTC.

Export sets each host file's and directory's modification time from its
source's datestamp. Import keeps a datestamp the metadata already
encodes, otherwise takes the host modification time where the mount can
hold it without loss: not on 8-bit ADFS, whose load/exec hold addresses,
and on ADFS not for a file whose metadata gives real load/exec addresses.
``datestamp=`` restamps everything an import writes.

.. autofunction:: oaknut.filesystem.export_host_tree

.. autofunction:: oaknut.filesystem.export_host_file

.. autofunction:: oaknut.filesystem.import_host_tree

.. autofunction:: oaknut.filesystem.import_host_file

.. autofunction:: oaknut.filesystem.export_datestamp

.. autofunction:: oaknut.filesystem.import_datestamp


Exceptions
----------

.. autoexception:: oaknut.filesystem.FilesystemError

.. autoexception:: oaknut.filesystem.CopyError

.. autoexception:: oaknut.filesystem.GeometryError

.. autoexception:: oaknut.filesystem.BeebScsiConfigError

.. autoexception:: oaknut.filesystem.NoSuchVolumeError

.. autoexception:: oaknut.filesystem.VolumeNotFormattedError

.. autoexception:: oaknut.filesystem.VolumeRequiredError

.. autoexception:: oaknut.filesystem.ReadOnlyFilesystemError

.. autoexception:: oaknut.filesystem.InvalidNameError

.. autoexception:: oaknut.filesystem.InvalidTitleError

.. autoexception:: oaknut.filesystem.FilesystemExtensionError
