"""The untyped codec must return a byte tree before consumers inspect fields."""

import pytest

from oasis_agent.evm import rlp


def test_rlp_nested_round_trip_and_strict_trailing_data() -> None:
    value: rlp.Decoded = [b"payload", [], [b"\x01", [b""]]]
    encoded = rlp.encode(value)
    assert rlp.decode(encoded) == value
    with pytest.raises(rlp.DecodingError):
        rlp.decode(encoded + b"\x00")
    assert rlp.decode(encoded + b"\x00", strict=False) == value


def test_rlp_rejects_unexpected_codec_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rlp._codec, "encode", lambda _: "not bytes")
    with pytest.raises(TypeError, match="bytes"):
        rlp.encode(b"")
    monkeypatch.setattr(rlp._codec, "decode", lambda *args, **kwargs: [b"", [7]])
    with pytest.raises(TypeError, match="decoding result"):
        rlp.decode(b"\xc0")
