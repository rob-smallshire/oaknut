"""Exceptions for the filesystem contract."""

from __future__ import annotations

from oaknut.exception import DataError, ExitCode
from oaknut.extension import ExtensionError


class FilesystemError(DataError):
    """Base for errors raised by the oaknut filesystem layer."""


class InvalidNameError(FilesystemError, ValueError):
    """A filesystem cannot store a name: too long, a forbidden character, …

    Raised by :meth:`NameGrammar.validate`. As a :class:`FilesystemError`
    the CLI boundary renders it without a traceback, exiting with
    :data:`ExitCode.USAGE`, the code for name-validation failures; it also
    subclasses :class:`ValueError`, the historical contract of name
    validation.
    """

    _exit_code = ExitCode.USAGE


class InvalidTitleError(FilesystemError, ValueError):
    """A filesystem cannot store a title: too long, a character outside its
    character set, or its terminator.

    Raised before anything is written, so a refused title leaves the disc
    unchanged. Like :class:`InvalidNameError` it exits with
    :data:`ExitCode.USAGE` and is also a :class:`ValueError`.
    """

    _exit_code = ExitCode.USAGE


class GeometryError(FilesystemError):
    """A geometry specification could not be parsed, or is invalid."""


class BeebScsiConfigError(GeometryError):
    """A BeebSCSI ``.cfg`` sidecar could not be parsed, or lacks geometry.

    A :class:`GeometryError` so sidecar geometry resolution can catch
    ``.cfg`` and ``.dsc`` failures uniformly and fall back.
    """


class NoSuchVolumeError(FilesystemError):
    """A volume designation addresses a volume the image does not have.

    Raised when a path names a volume (a DFS drive, ``:2``) that the
    geometry has no surface for — e.g. drive ``:2`` on a single-sided
    image. The addressed thing is absent, so this carries the
    "path not found" exit code. The message quotes the
    *designation*, never the internal surface index.
    """

    _exit_code = ExitCode.OS_FILE


class VolumeRequiredError(FilesystemError):
    """A path names no volume of an image that holds several.

    Raised when a double-sided DFS disc has both sides formatted and
    a command that works on one volume is given a path naming neither
    (``game.dsd:$.ELITE`` rather than ``game.dsd::0.$.ELITE``). Guessing
    the first would quietly act on half the disc, so the message offers
    the addresses of each. The image is fine; the invocation is
    ambiguous, so this carries the usage exit code.
    """

    _exit_code = ExitCode.USAGE


class VolumeNotFormattedError(FilesystemError):
    """An addressed volume's surface carries no valid filesystem.

    The surface exists in the geometry but holds no valid structure —
    e.g. the second side implied for a length-ambiguous image turns out
    to be unformatted, so the image was single-sided after all. The data
    on that surface is not what the filesystem requires, so this carries
    the invalid-data exit code (the :class:`FilesystemError` default).
    """


class ReadOnlyFilesystemError(FilesystemError):
    """A mutating operation was attempted on a read-only mount.

    Raised by a :class:`~oaknut.filesystem.Mount` whose backing
    filesystem cannot be written (a ZIP archive, say). Carries the
    "operation not permitted" exit code so the CLI reports a clear
    refusal rather than a generic data error.
    """

    _exit_code = ExitCode.NO_PERM


class FilesystemExtensionError(ExtensionError):
    """A filesystem extension could not be discovered or loaded.

    A missing or mis-registered filesystem plug-in is an environment
    problem, so this inherits the configuration exit code via
    :class:`~oaknut.extension.ExtensionError`.
    """
