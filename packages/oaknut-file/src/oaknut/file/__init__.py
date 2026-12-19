"""Acorn file metadata handling.

Shared metadata layer for the oaknut package family: INF sidecar
parsing/formatting, filename encoding schemes, extended attributes,
and access flag management.
"""

__version__ = "16.0.0"

# Side-effect import registers the 'acorn' text codec on package import.
import oaknut.file.acorn_encoding  # noqa: F401
from oaknut.file.access import (
    Access,
    format_access_hex,
    format_access_text,
    parse_access,
    parse_access_spec,
)
from oaknut.file.access_convention import (
    DIRECTORY_CONTEXT,
    FILE_CONTEXT,
    AccessContext,
    AccessConvention,
    translate_access,
)
from oaknut.file.address import parse_address
from oaknut.file.boot_option import BootOption
from oaknut.file.copy import copy_file
from oaknut.file.datestamp import host_datestamp, set_host_datestamp
from oaknut.file.exceptions import (
    FilesystemClosedError,
    FSError,
    InvalidAddressError,
    TitleNotSupportedError,
    UnsafeHostFilenameError,
)
from oaknut.file.filename_encoding import (
    build_filename_suffix,
    build_loadexec_filename_suffix,
    build_mos_filename_suffix,
    parse_encoded_filename,
)
from oaknut.file.formats import (
    DEPRECATED_META_FORMATS,
    SOURCE_DIR,
    SOURCE_FILENAME,
    SOURCE_INF_PIEB,
    SOURCE_INF_TRAD,
    SOURCE_SPARKFS,
    MetaFormat,
)
from oaknut.file.host_bridge import (
    DEFAULT_EXPORT_META_FORMAT,
    DEFAULT_IMPORT_META_FORMATS,
    SOURCE_XATTR_ACORN,
    SOURCE_XATTR_PIEB,
    export_directory_metadata,
    export_with_metadata,
    import_directory_metadata,
    import_with_metadata,
)
from oaknut.file.host_name import acorn_to_host_filename, host_to_acorn_filename
from oaknut.file.inf import (
    format_pieb_inf_line,
    format_trad_inf_line,
    parse_inf_line,
    read_inf_file,
    write_inf_file,
)
from oaknut.file.meta import AcornMeta
from oaknut.file.path import AcornPath, names_parent, resolving_io
from oaknut.file.pieb import PIEB_ACCESS, PiEconetBridgeAccessConvention
from oaknut.file.stat import Stat
from oaknut.file.text_io import decode_text, encode_text
from oaknut.file.xattr import (
    read_acorn_xattrs,
    read_econet_xattrs,
    write_acorn_xattrs,
    write_econet_xattrs,
)

__all__ = [
    "Access",
    "acorn_to_host_filename",
    "host_to_acorn_filename",
    "AccessContext",
    "AccessConvention",
    "DIRECTORY_CONTEXT",
    "FILE_CONTEXT",
    "PIEB_ACCESS",
    "PiEconetBridgeAccessConvention",
    "AcornMeta",
    "AcornPath",
    "names_parent",
    "resolving_io",
    "copy_file",
    "BootOption",
    "DEFAULT_EXPORT_META_FORMAT",
    "DEFAULT_IMPORT_META_FORMATS",
    "DEPRECATED_META_FORMATS",
    "FSError",
    "FilesystemClosedError",
    "InvalidAddressError",
    "TitleNotSupportedError",
    "UnsafeHostFilenameError",
    "parse_address",
    "MetaFormat",
    "SOURCE_DIR",
    "SOURCE_FILENAME",
    "SOURCE_INF_PIEB",
    "SOURCE_INF_TRAD",
    "SOURCE_SPARKFS",
    "SOURCE_XATTR_ACORN",
    "SOURCE_XATTR_PIEB",
    "Stat",
    "decode_text",
    "encode_text",
    "export_directory_metadata",
    "export_with_metadata",
    "host_datestamp",
    "import_directory_metadata",
    "import_with_metadata",
    "build_filename_suffix",
    "build_loadexec_filename_suffix",
    "build_mos_filename_suffix",
    "format_access_hex",
    "format_access_text",
    "parse_access",
    "parse_access_spec",
    "translate_access",
    "format_pieb_inf_line",
    "format_trad_inf_line",
    "parse_encoded_filename",
    "parse_inf_line",
    "read_acorn_xattrs",
    "read_econet_xattrs",
    "read_inf_file",
    "write_acorn_xattrs",
    "write_econet_xattrs",
    "write_inf_file",
    "set_host_datestamp",
]
