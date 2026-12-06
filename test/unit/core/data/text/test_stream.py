import codecs

import pytest

from pylizlib.core.data.text.stream import StreamTextDecoder


@pytest.mark.parametrize(
    ("bom", "codec"),
    [
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
    ],
)
def test_detects_bom_and_characters_split_across_chunks(bom, codec):
    decoder = StreamTextDecoder()
    message = "caffè 🌍"
    encoded = bom + message.encode(codec)
    pieces = [decoder.decode(bytes([byte])) for byte in encoded]
    assert "".join(pieces) + decoder.decode(b"", final=True) == message


def test_mixed_utf8_and_legacy_bytes():
    decoder = StreamTextDecoder(fallback_encoding="cp1252")
    first = decoder.decode(b"hello \xc3")
    second = decoder.decode(b"\xa8 and \x80\x81", final=True)
    assert first + second == "hello è and \x80\x81"


def test_explicit_encoding_and_short_stream():
    assert StreamTextDecoder("cp1252").decode(b"\x80") == "€"
    decoder = StreamTextDecoder()
    assert decoder.decode(b"ok") == ""
    assert decoder.decode(b"", final=True) == "ok"
