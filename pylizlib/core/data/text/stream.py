"""Incremental text decoding for byte streams produced by commands."""

import codecs
import os
import re

_BOM_ENCODINGS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
    (codecs.BOM_UTF8, "utf-8-sig"),
)
_PREFIX_LENGTH = max(len(marker) for marker, _ in _BOM_ENCODINGS)
_LEGACY_BYTES = re.compile(r"[\udc80-\udcff]+")


class StreamTextDecoder:
    """Decode consecutive chunks from one stream, including split multibyte sequences."""

    def __init__(self, encoding: str = "", *, fallback_encoding: str | None = None):
        """Create a decoder for a single stream.

        Args:
            encoding (str): Explicit text encoding, or an empty string for automatic detection.
            fallback_encoding (str | None): Codec for invalid UTF-8 bytes in automatic mode.
                Defaults to the Windows OEM codec on Windows and Windows-1252 elsewhere.

        Returns:
            None: The decoder is initialized with an empty buffer.
        """
        self._decoder = codecs.getincrementaldecoder(encoding)(errors="replace") if encoding else None
        self._decode_legacy = False
        self._prefix = b""
        self._fallback_encoding = fallback_encoding or ("oem" if os.name == "nt" else "cp1252")

    def decode(self, contents: bytes, *, final: bool = False) -> str:
        """Decode a chunk and flush any pending bytes when the stream ends.

        Args:
            contents (bytes): Next bytes in the stream.
            final (bool): Whether this is the last chunk.

        Returns:
            str: Text decoded from this chunk and any previously buffered bytes.
        """
        if self._decoder is None:
            contents = self._prefix + contents
            if len(contents) < _PREFIX_LENGTH and not final:
                self._prefix = contents
                return ""
            self._prefix = b""
            self._decoder = self._detect_decoder(contents)

        text = self._decoder.decode(contents, final=final)
        return _LEGACY_BYTES.sub(self._decode_legacy_bytes, text) if self._decode_legacy else text

    def _detect_decoder(self, contents: bytes) -> codecs.IncrementalDecoder:
        """Choose the decoder using the initial byte order mark when present.

        Args:
            contents (bytes): Buffered prefix of the stream.

        Returns:
            codecs.IncrementalDecoder: Decoder for the detected encoding or UTF-8.
        """
        for marker, encoding in _BOM_ENCODINGS:
            if contents.startswith(marker):
                return codecs.getincrementaldecoder(encoding)(errors="replace")
        self._decode_legacy = True
        return codecs.getincrementaldecoder("utf-8")(errors="surrogateescape")

    def _decode_legacy_bytes(self, match: re.Match[str]) -> str:
        """Decode a consecutive run of bytes rejected by UTF-8.

        Args:
            match (re.Match[str]): Surrogates representing the original bytes.

        Returns:
            str: Text decoded using the fallback codec or Latin-1.
        """
        original = match.group().encode("utf-8", errors="surrogateescape")
        try:
            return original.decode(self._fallback_encoding)
        except UnicodeDecodeError:
            return original.decode("latin-1")
