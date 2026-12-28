from pylizlib.core.data.text.encoding import decode_text_or_none
from pylizlib.core.data.text.matching import contains_casefold


def test_decode_complete_text():
    assert decode_text_or_none("Città".encode("utf-16")) == "Città"
    assert decode_text_or_none(bytes(range(128))) is None


def test_unicode_literal_matching():
    assert contains_casefold("Straße", "STRASSE")
    assert not contains_casefold("abc", "a.c")
