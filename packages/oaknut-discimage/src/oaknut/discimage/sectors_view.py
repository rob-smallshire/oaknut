"""SectorsView: presents multiple sectors as a single buffer-like object."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Union

#: One run of bytes in a buffer: ``(buffer, start, stop)``.
_Span = tuple[memoryview, int, int]


class SectorsView:
    """
    Presents multiple disc sectors as a single logical buffer.

    Supports reads via __getitem__ and writes via __setitem__. For reads,
    data is materialised from the underlying buffer on demand. For writes,
    changes are written back to the underlying buffer immediately.

    A view made by :meth:`spanning` holds the buffer it reads and the byte
    ranges it covers, never slices of it: each access slices the buffer
    for just as long as it takes, inside a ``with`` block, so a view
    pins nothing. That is what lets the buffer's owner close it — an
    ``mmap`` cannot close while a view it exported is alive — however
    many sector views have been made and kept. Once the buffer is
    released, using the view raises ``ValueError``.

    This class does not distinguish between physically contiguous and
    non-contiguous sectors - it uses the same code path for both cases.

    Example:
        # Single sector
        view = SectorsView([memoryview(buffer)[0:256]])
        data = view[:100]  # Read first 100 bytes

        # Multiple sectors
        views = [memoryview(buffer)[0:256], memoryview(buffer)[256:512]]
        view = SectorsView(views)
        view[10:20] = b"new data"  # Writes back to underlying buffers
    """

    def __init__(self, views: list[memoryview]):
        """
        Initialize sectors view.

        Args:
            views: List of memoryviews, one per sector (even if just one
                sector). The view holds these for its life; to hold none,
                make it with :meth:`spanning`.
        """
        if not isinstance(views, list):
            raise TypeError("views must be a list of memoryview objects")
        self._init_spans((view, 0, len(view)) for view in views)

    @classmethod
    def spanning(cls, buffer: memoryview, ranges: Iterable[tuple[int, int]]) -> SectorsView:
        """A view of the byte *ranges* ``(start, stop)`` of *buffer*, in order.

        The view keeps *buffer* and the ranges, and slices only while
        reading or writing, so it never keeps a slice of *buffer* alive.
        """
        view = cls.__new__(cls)
        view._init_spans((buffer, start, stop) for start, stop in ranges)
        return view

    @classmethod
    def _joined(cls, views: Iterable[SectorsView]) -> SectorsView:
        """The concatenation of *views*, sharing their spans."""
        joined = cls.__new__(cls)
        joined._init_spans(span for view in views for span in view._spans)
        return joined

    def _init_spans(self, spans: Iterable[_Span]) -> None:
        self._spans: list[_Span] = list(spans)
        self._length = sum(stop - start for _, start, stop in self._spans)

    def _overlaps(self, start: int, stop: int) -> Iterator[tuple[memoryview, int, int, int]]:
        """``(buffer, first, last, offset)`` for each span part in ``[start, stop)``.

        *first* and *last* index the buffer; *offset* is where the part
        begins within ``[start, stop)``.
        """
        position = 0
        for buffer, span_start, span_stop in self._spans:
            span_end = position + span_stop - span_start
            if span_end > start and position < stop:
                local_start = max(start, position) - position
                local_stop = min(stop, span_end) - position
                yield (
                    buffer,
                    span_start + local_start,
                    span_start + local_stop,
                    position + local_start - start,
                )
            if span_end >= stop:
                return
            position = span_end

    def _locate(self, index: int) -> tuple[memoryview, int]:
        """The buffer and buffer index holding byte *index* of this view.

        A plain loop, not :meth:`_overlaps`: single-byte access is the hot
        path of directory and map parsing.
        """
        if index < 0:
            index += self._length
        if not 0 <= index < self._length:
            raise IndexError("index out of range")
        for buffer, span_start, span_stop in self._spans:
            span_length = span_stop - span_start
            if index < span_length:
                return buffer, span_start + index
            index -= span_length
        raise IndexError("index out of range")

    def __len__(self) -> int:
        """Get total length in bytes."""
        return self._length

    def __getitem__(self, key: Union[int, slice]) -> Union[int, bytes]:
        """
        Support indexing and slicing for reading.

        Args:
            key: Integer index or slice

        Returns:
            Single byte (as int) for index, bytes for slice

        Raises:
            IndexError: If index out of range
            TypeError: If key is not int or slice
        """
        if isinstance(key, int):
            buffer, index = self._locate(key)
            return buffer[index]
        if isinstance(key, slice):
            start, stop, step = key.indices(self._length)
            if step != 1:
                # Non-unit step requires copying byte by byte
                return bytes(self[i] for i in range(start, stop, step))
            if start >= stop:
                return b""
            result = bytearray()
            for buffer, first, last, _offset in self._overlaps(start, stop):
                with buffer[first:last] as chunk:
                    result += chunk
            return bytes(result)
        raise TypeError(f"indices must be integers or slices, not {type(key).__name__}")

    def __setitem__(self, key: Union[int, slice], value: Union[int, bytes]) -> None:
        """
        Support indexing and slicing for writing.

        Writes are immediately applied to the underlying buffer.

        Args:
            key: Integer index or slice
            value: Byte value (int 0-255) for index, bytes for slice

        Raises:
            IndexError: If index out of range
            TypeError: If key/value types are invalid
            ValueError: If value size doesn't match slice size
        """
        if isinstance(key, int):
            buffer, index = self._locate(key)
            if not isinstance(value, int):
                raise TypeError("value must be an integer")
            if not 0 <= value <= 255:
                raise ValueError("value must be 0-255")
            buffer[index] = value
            return
        if isinstance(key, slice):
            start, stop, step = key.indices(self._length)
            if step != 1:
                raise NotImplementedError("Extended slices not supported for writing")
            if start >= stop:
                if len(value) != 0:
                    raise ValueError("cannot assign non-empty sequence to empty slice")
                return
            if len(value) != stop - start:
                raise ValueError(
                    f"value length {len(value)} does not match slice length {stop - start}"
                )
            for buffer, first, last, offset in self._overlaps(start, stop):
                buffer[first:last] = value[offset : offset + last - first]
            return
        raise TypeError(f"indices must be integers or slices, not {type(key).__name__}")

    def tobytes(self) -> bytes:
        """
        Convert to bytes.

        Materializes all sectors into a single bytes object.

        Returns:
            bytes containing all data
        """
        return self[0 : self._length]

    def __repr__(self) -> str:
        """String representation for debugging."""
        return f"SectorsView({len(self._spans)} sectors, {self._length} bytes)"
