"""Checked boundary for the untyped pyrlp codec without custom sedes."""

from importlib import import_module
from typing import TypeIs

type Decoded = bytes | list[Decoded]

_codec = import_module("rlp")


def _decoding_error() -> type[Exception]:
    error: object = _codec.DecodingError
    if not isinstance(error, type) or not issubclass(error, Exception):
        raise TypeError("invalid RLP decoding exception")
    return error


DecodingError = _decoding_error()


def encode(value: object) -> bytes:
    """Let pyrlp select the serializer, then verify the raw byte representation."""
    encoded: object = _codec.encode(value)
    if not isinstance(encoded, bytes):
        raise TypeError("RLP encoder did not return bytes")
    return encoded


def _is_tree(value: object) -> TypeIs[Decoded]:
    return isinstance(value, bytes) or (
        isinstance(value, list) and all(_is_tree(child) for child in value)
    )


def decode(value: bytes, *, strict: bool = True) -> Decoded:
    """Reject codec output other than a byte string or nested lists of byte strings."""
    tree: object = _codec.decode(value, strict=strict)
    if not _is_tree(tree):
        raise TypeError("invalid RLP decoding result")
    return tree
