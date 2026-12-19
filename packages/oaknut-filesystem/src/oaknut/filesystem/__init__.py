"""The pluggable filesystem contract for the oaknut family.

A *filesystem* (Acorn DFS, Watford DFS, ADFS, AFS, …) is the unit of
extension, registered on the ``oaknut.filesystem`` entry-point axis. Each
:class:`Filesystem` detects itself (:meth:`Filesystem.probe`), opens a
region into a :class:`Mount` exposing a small core plus opt-in capability
protocols, and declares its physical :class:`Geometry` grammar.

Geometry (the physical byte→sector layout) and the filesystem (the
logical structure) are kept strictly apart. :func:`identify` runs the
registered filesystems over an image, ranks the candidates, and recurses
into reserved regions to build a per-partition :class:`Identification`
tree — depending on, and importing, no concrete filesystem package.
"""

from oaknut.filesystem.beebscsi import BeebScsiConfig, geometry_from_cfg
from oaknut.filesystem.capabilities import (
    AcornMetadata,
    Aspect,
    Bootable,
    Compactable,
    Datestamped,
    DirectoryTitled,
    DiscGeometry,
    Entry,
    Filetyped,
    Fix,
    FreeMap,
    FreeMapData,
    FreeSpace,
    HierarchicalDirectories,
    Lens,
    MetadataLensed,
    Mount,
    NameGrammar,
    PhysicalGeometry,
    RegionHost,
    RewritesImage,
    Sized,
    StatusReporting,
    StorageOrdered,
    Titled,
    UserDatabase,
    Validatable,
    VolumeFact,
    VolumeFacts,
    WildcardMatching,
    WildcardSyntax,
    fix_of,
)
from oaknut.filesystem.compare import (
    Difference,
    Snapshot,
    compare_snapshots,
    take_snapshot,
)
from oaknut.filesystem.coordinator import (
    create_filesystem,
    creating_filesystem,
    describe_filesystem,
    filesystem_names,
    identify,
    survey,
)
from oaknut.filesystem.copy import (
    CopyError,
    CopyPlan,
    DirectoryCopy,
    FileCopy,
    apply_copy,
    destination_access,
    plan_copy,
    wildcard_matcher,
)
from oaknut.filesystem.decoder import DecodedImage, ImageDecoder
from oaknut.filesystem.exceptions import (
    BeebScsiConfigError,
    FilesystemError,
    FilesystemExtensionError,
    GeometryError,
    InvalidNameError,
    InvalidTitleError,
    NoSuchVolumeError,
    ReadOnlyFilesystemError,
    VolumeNotFormattedError,
    VolumeRequiredError,
)
from oaknut.filesystem.filesystem import (
    FILESYSTEM_KIND,
    FILESYSTEM_NAMESPACE,
    Filesystem,
)
from oaknut.filesystem.geometry import (
    FLOPPY,
    WINCHESTER,
    Geometry,
    GeometryGrammar,
    floppy_geometry,
    geometry_from_dsc,
    region_reader,
    winchester_geometry,
)
from oaknut.filesystem.host import (
    export_datestamp,
    export_host_file,
    export_host_tree,
    import_datestamp,
    import_host_file,
    import_host_tree,
)
from oaknut.filesystem.identification import (
    Confidence,
    Identification,
    Partition,
    Rejection,
    Survey,
    Volume,
    describe_bytes,
)
from oaknut.filesystem.reader import ImageReader, ImageSource, reader_for

__version__ = "16.1.0"

__all__ = [
    "Aspect",
    "Difference",
    "Snapshot",
    "VolumeFact",
    "VolumeFacts",
    "compare_snapshots",
    "take_snapshot",
    # copying
    "CopyError",
    "CopyPlan",
    "DirectoryCopy",
    "FileCopy",
    "apply_copy",
    "destination_access",
    "plan_copy",
    "wildcard_matcher",
    # the host boundary
    "export_datestamp",
    "export_host_file",
    "export_host_tree",
    "import_datestamp",
    "import_host_file",
    "import_host_tree",
    # contract
    "Filesystem",
    "FILESYSTEM_KIND",
    "FILESYSTEM_NAMESPACE",
    # capabilities
    "Mount",
    "Entry",
    "HierarchicalDirectories",
    "AcornMetadata",
    "Filetyped",
    "Datestamped",
    "Lens",
    "MetadataLensed",
    "Titled",
    "DirectoryTitled",
    "Bootable",
    "FreeSpace",
    "FreeMap",
    "FreeMapData",
    "Sized",
    "PhysicalGeometry",
    "DiscGeometry",
    "Compactable",
    "Validatable",
    "Fix",
    "fix_of",
    "UserDatabase",
    "RegionHost",
    "RewritesImage",
    "StatusReporting",
    "StorageOrdered",
    "WildcardMatching",
    "WildcardSyntax",
    "NameGrammar",
    # geometry
    "Geometry",
    "GeometryGrammar",
    "floppy_geometry",
    "winchester_geometry",
    "geometry_from_dsc",
    "geometry_from_cfg",
    "BeebScsiConfig",
    "region_reader",
    "FLOPPY",
    "WINCHESTER",
    # identification
    "Confidence",
    "Identification",
    "Rejection",
    "describe_bytes",
    "Survey",
    "Partition",
    "Volume",
    # coordinator
    "identify",
    "survey",
    "filesystem_names",
    "describe_filesystem",
    "create_filesystem",
    "creating_filesystem",
    # reader
    "DecodedImage",
    "ImageDecoder",
    "ImageReader",
    "ImageSource",
    "reader_for",
    # exceptions
    "FilesystemError",
    "GeometryError",
    "BeebScsiConfigError",
    "NoSuchVolumeError",
    "VolumeNotFormattedError",
    "VolumeRequiredError",
    "ReadOnlyFilesystemError",
    "InvalidNameError",
    "InvalidTitleError",
    "FilesystemExtensionError",
]
