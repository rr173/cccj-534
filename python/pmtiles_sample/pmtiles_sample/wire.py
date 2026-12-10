"""Streaming readers for length-bounded protobuf messages and gzip streams.

Design
------
Every reader owns an append-only byte buffer and an independent cursor.
A nested :class:`SubMessage` pulls bytes through its parent reader without
sharing or mutating the parent's cursor, so sibling and nested messages can
each keep their own position safely.  Nothing here ever materialises a full
decompressed tile: bytes are produced in fixed chunks by zlib (or read in
ranges from the archive) and discarded once every reader that can still see
them has advanced past them.

Every reader is bound to an exact logical length, so a length-delimited
field overrunning its parent message raises a clear error instead of
silently reading into the next message.
"""

from __future__ import annotations

import zlib
from typing import Callable, Optional

from .errors import TileContentError

# A byte source returns ``length`` bytes starting at ``offset``.
ByteSource = Callable[[int, int], bytes]

# Protobuf wire types accepted in MVT (proto3) messages.
_WIRE_VARINT = 0
_WIRE_FIXED64 = 1
_WIRE_LEN = 2
_WIRE_FIXED32 = 5

_CHUNK = 1 << 16  # 64 KiB
_GZIP_MAGIC = b"\x1f\x8b"


class Reader:
    """Append-only buffered stream with one absolute cursor.

    The buffer holds only bytes at or after the cursor: when the cursor
    reaches the end of the current buffer the consumed prefix is dropped.
    Subclasses implement :meth:`_feed`, appending one chunk to ``self._buf``
    (or returning False when the source is exhausted).
    """

    __slots__ = ("_buf", "_pos", "_limit", "_fed")

    def __init__(self, limit: int):
        self._buf = bytearray()
        # Cursor relative to the start of the logical stream.
        self._pos = 0
        # Logical number of bytes this reader may expose.
        self._limit = limit
        # Total bytes produced into the current (possibly compacted) buffer,
        # measured as a stream-absolute offset.
        self._fed = 0

    # ------------------------------------------------------------------ #
    # Core stream primitives
    # ------------------------------------------------------------------ #

    @property
    def position(self) -> int:
        return self._pos

    @property
    def remaining(self) -> int:
        return self._limit - self._pos

    @property
    def eof(self) -> bool:
        return self._pos >= self._limit

    def _feed(self) -> bool:
        raise NotImplementedError

    def _ensure(self, target: int) -> None:
        """Buffer through the stream-absolute offset ``target`` if possible."""
        while self._fed < target and self._fed < self._limit:
            if not self._feed():
                break

    def _compact_if_drained(self) -> None:
        if self._pos == self._fed and self._buf:
            self._buf.clear()

    def read_byte(self) -> int:
        if self._pos >= self._limit:
            raise EOFError("unexpected end of message")
        local = self._pos - (self._fed - len(self._buf))
        if local >= len(self._buf):
            self._ensure(self._pos + 1)
            local = self._pos - (self._fed - len(self._buf))
        if local >= len(self._buf):
            raise EOFError("unexpected end of message")
        b = self._buf[local]
        self._pos += 1
        self._compact_if_drained()
        return b

    def read_exact(self, n: int) -> bytes:
        if n < 0:
            raise ValueError("negative read length")
        if self._pos + n > self._limit:
            raise EOFError("read exceeds the declared message boundary")
        self._ensure(self._pos + n)
        base = self._fed - len(self._buf)
        start = self._pos - base
        end = start + n
        if end > len(self._buf):
            raise EOFError("unexpected end of message")
        out = bytes(self._buf[start:end])
        self._pos += n
        self._compact_if_drained()
        return out

    def skip(self, n: int) -> None:
        if n < 0:
            raise ValueError("negative skip length")
        if self._pos + n > self._limit:
            raise EOFError("skip exceeds the declared message boundary")
        self._ensure(self._pos + n)
        base = self._fed - len(self._buf)
        if self._pos + n - base > len(self._buf):
            raise EOFError("unexpected end of message")
        self._pos += n
        self._compact_if_drained()

    def peek_block(self, want: int) -> "memoryview":
        """Return up to ``want`` contiguous buffered bytes and consume them.

        A short-lived ``bytes`` copy is returned (never a view), so the
        internal buffer stays free to compact on the very next read.  The
        copy is at most one streaming chunk and is discarded immediately by
        the block scanner, so resident memory does not grow with the tile.
        """
        if want <= 0 or self._pos >= self._limit:
            return b""
        self._ensure(self._pos + 1)
        base = self._fed - len(self._buf)
        start = self._pos - base
        if start >= len(self._buf):
            return b""
        take = min(want, len(self._buf) - start)
        # Copy first: the buffer must not be resized while this is a view.
        out = bytes(self._buf[start:start + take])
        self._pos += take
        self._compact_if_drained()
        return out


class RangeReader(Reader):
    """Reads a fixed byte range directly from a random-access source."""

    __slots__ = ("_source", "_offset", "_end", "_coord", "_what")

    def __init__(
        self,
        source: ByteSource,
        offset: int,
        length: int,
        coord: Optional[tuple[int, int, int]] = None,
        what: str = "tile body",
    ):
        super().__init__(length)
        self._source = source
        self._offset = offset
        self._end = offset + length
        self._coord = coord
        self._what = what

    def _feed(self) -> bool:
        if self._offset >= self._end:
            return False
        take = min(_CHUNK, self._end - self._offset)
        chunk = self._source(self._offset, take)
        if not chunk or len(chunk) != take:
            raise EOFError("truncated read: archive ended before message")
        self._offset += take
        self._buf += chunk
        self._fed += len(chunk)
        return True

    def fail(self, detail: str, part: Optional[str] = None) -> TileContentError:
        if self._coord is not None:
            z, x, y = self._coord
        else:
            z = x = y = -1
        return TileContentError(
            z, x, y, part or self._what, f"byte {self._pos}: {detail}"
        )


class GzipReader(Reader):
    """Streaming gzip decompressor over a bounded compressed byte range.

    zlib does not raise when a gzip member is truncated; it simply never
    reaches ``eof``.  :meth:`finish` enforces a completed member, validates
    the CRC32/size trailer (zlib does that itself) and rejects any trailing
    bytes inside the claimed range.
    """

    __slots__ = (
        "_decomp", "_source", "_offset", "_end", "_coord",
        "_decompressed_length",
    )

    def __init__(
        self,
        source: ByteSource,
        offset: int,
        length: int,
        coord: tuple[int, int, int],
    ):
        super().__init__(1 << 62)  # refined from the gzip ISIZE trailer
        self._decomp = zlib.decompressobj(31)  # gzip member wrapper
        self._source = source
        self._offset = offset
        self._end = offset + length
        self._coord = coord
        self._decompressed_length: Optional[int] = None

        # Validate magic and learn the exact inflated length up front, so
        # every nested message has a precise boundary before decoding starts.
        head = source(offset, min(2, length))
        if len(head) < 2 or head != _GZIP_MAGIC:
            z, x, y = self._coord
            raise TileContentError(
                z, x, y, "gzip body", "not a gzip member (bad magic bytes)"
            )
        if length >= 4:
            tail = source(offset + length - 4, 4)
            if len(tail) == 4:
                self._decompressed_length = int.from_bytes(tail, "little")
                self._limit = self._decompressed_length

    @property
    def eof(self) -> bool:
        # A truncated member (decomp not finished) is never a clean EOF.
        if self._pos < self._limit:
            return False
        return self._decomp.eof

    def _gzip_error(self, detail: str) -> TileContentError:
        z, x, y = self._coord
        return TileContentError(z, x, y, "gzip body", detail)

    def _feed(self) -> bool:
        if self._decomp.eof:
            return False
        if self._offset >= self._end:
            raise self._gzip_error(
                "gzip member is incomplete (stream truncated before trailer)"
            )
        take = min(_CHUNK, self._end - self._offset)
        comp = self._source(self._offset, take)
        if not comp or len(comp) != take:
            raise self._gzip_error(
                "archive range ended inside the gzip body (truncated)"
            )
        self._offset += take
        try:
            produced = self._decomp.decompress(comp)
        except zlib.error as exc:
            raise self._gzip_error(f"gzip stream corrupt: {exc}") from exc
        if produced:
            self._buf += produced
            self._fed += len(produced)
        if self._decomp.eof:
            try:
                tail = self._decomp.flush()
            except zlib.error as exc:
                raise self._gzip_error(
                    f"gzip trailer corrupt: {exc}"
                ) from exc
            if tail:
                self._buf += tail
                self._fed += len(tail)
            # Cross-check the actual inflated size against ISIZE.
            if (
                self._decompressed_length is not None
                and self._fed != self._decompressed_length
            ):
                raise self._gzip_error(
                    "gzip ISIZE does not match the inflated byte count "
                    f"(header says {self._decompressed_length}, "
                    f"inflated {self._fed})"
                )
        return bool(produced) or self._decomp.eof

    def finish(self) -> None:
        """Pump remaining bytes and verify a clean single gzip member."""
        while not self._decomp.eof:
            if not self._feed():
                break
        if not self._decomp.eof:
            z, x, y = self._coord
            raise TileContentError(
                z, x, y, "gzip body",
                "gzip member is incomplete (stream truncated before trailer)",
            )
        if self._decomp.unused_data:
            z, x, y = self._coord
            raise TileContentError(
                z, x, y, "gzip body",
                f"{len(self._decomp.unused_data)} trailing byte(s) after "
                "gzip member inside the tile range",
            )
        if (
            self._decompressed_length is not None
            and self._fed != self._decompressed_length
        ):
            z, x, y = self._coord
            raise TileContentError(
                z, x, y, "gzip body",
                "gzip ISIZE does not match the inflated byte count",
            )


def read_varint(reader: Reader) -> int:
    """Strict protobuf base-128 varint (max 10 bytes, 64-bit value)."""
    result = 0
    for i in range(10):
        b = reader.read_byte()
        if i == 9 and (b & 0x7E):
            raise ValueError("varint exceeds 64-bit range")
        result |= (b & 0x7F) << (7 * i)
        if not (b & 0x80):
            return result
    raise ValueError("varint longer than 10 bytes")


def skip_field(reader: Reader, wire_type: int) -> None:
    if wire_type == _WIRE_VARINT:
        read_varint(reader)
    elif wire_type == _WIRE_FIXED64:
        reader.skip(8)
    elif wire_type == _WIRE_FIXED32:
        reader.skip(4)
    elif wire_type == _WIRE_LEN:
        length = read_varint(reader)
        reader.skip(length)
    else:
        raise ValueError(f"unsupported protobuf wire type {wire_type}")


class SubMessage:
    """A length-delimited protobuf message nested inside another reader.

    This is a zero-copy transparent view over the parent stream: every read
    is forwarded to the parent while this object tracks its own logical
    position and enforces its declared length.  It never copies bytes, so a
    deeply nested geometry costs only bookkeeping memory.
    """

    __slots__ = ("_parent", "_coord", "_path", "_pos", "_limit")

    def __init__(
        self,
        parent: "Reader",
        length: int,
        coord: tuple[int, int, int],
        path: str,
    ):
        self._parent = parent
        self._coord = coord
        self._path = path
        self._pos = 0
        self._limit = length

    @property
    def position(self) -> int:
        return self._pos

    @property
    def remaining(self) -> int:
        return self._limit - self._pos

    @property
    def eof(self) -> bool:
        return self._pos >= self._limit

    def read_byte(self) -> int:
        if self._pos >= self._limit:
            raise EOFError("unexpected end of message")
        b = self._parent.read_byte()
        self._pos += 1
        return b

    def read_exact(self, n: int) -> bytes:
        if n < 0:
            raise ValueError("negative read length")
        if self._pos + n > self._limit:
            raise EOFError("read exceeds the declared message boundary")
        chunk = self._parent.read_exact(n)
        self._pos += n
        return chunk

    def skip(self, n: int) -> None:
        if n < 0:
            raise ValueError("negative skip length")
        if self._pos + n > self._limit:
            raise EOFError("skip exceeds the declared message boundary")
        self._parent.skip(n)
        self._pos += n

    def peek_block(self, want: int) -> bytes:
        """Return exactly ``want`` contiguous bytes, or b"" at end of stream.

        Pulls from the parent as many times as needed to satisfy the request;
        each underlying chunk is already a short-lived bytes copy.
        """
        if want <= 0 or self._pos >= self._limit:
            return b""
        take = min(want, self._limit - self._pos)
        parts = []
        gathered = 0
        while gathered < take:
            chunk = self._parent.peek_block(take - gathered)
            if not chunk:
                break
            parts.append(chunk)
            gathered += len(chunk)
        block = b"".join(parts)
        self._pos += len(block)
        return block

    def next_block(self) -> bytes:
        """Return the next streaming chunk as bytes (empty at end of message).

        The chunk size is capped but its boundary need not align with this
        message's logical limit; the scanner simply loops until EOF.
        """
        if self._pos >= self._limit:
            return b""
        want = min(_CHUNK, self._limit - self._pos)
        block = self.peek_block(want)
        return block

    def fail(self, detail: str) -> TileContentError:
        z, x, y = self._coord
        return TileContentError(
            z, x, y, self._path, f"byte {self._pos}: {detail}"
        )

    def assert_consumed(self) -> None:
        if self._pos != self._limit:
            raise self.fail(
                f"message declared {self._limit} bytes but stopped at "
                f"{self._pos} byte(s)"
            )


def iter_fields(reader: SubMessage):
    """Yield ``(field_number, wire_type)`` tuples for a message.

    Length-delimited payloads stay unread; the caller either opens a
    :class:`SubMessage` over them or skips the declared length.
    """
    while not reader.eof:
        tag = read_varint(reader)
        field_number = tag >> 3
        wire_type = tag & 7
        if field_number == 0:
            raise reader.fail("field number 0 is not legal")
        if wire_type not in (
            _WIRE_VARINT, _WIRE_FIXED64, _WIRE_LEN, _WIRE_FIXED32
        ):
            raise reader.fail(
                f"field {field_number} uses reserved/illegal wire type "
                f"{wire_type}"
            )
        yield field_number, wire_type


def read_len_value(reader: Reader) -> bytes:
    length = read_varint(reader)
    return reader.read_exact(length)
