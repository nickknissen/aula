"""Shared utility functions for the auth module."""

import binascii

from bs4 import Tag

from .exceptions import SAMLError


def int_to_bytes(x: int) -> bytes:
    """Convert a positive integer to big-endian bytes."""
    return x.to_bytes((x.bit_length() + 7) // 8, "big")


def hex_to_int(x: str) -> int:
    """Convert a hex string to an integer."""
    return int(x, 16)


def bytes_to_hex(x: bytes) -> str:
    """Convert bytes to a hex string."""
    return binascii.hexlify(x).decode("utf-8")


def parse_form(form: Tag) -> tuple[str, dict[str, str]]:
    """Extract the action URL and input values from a form.

    Raises:
        SAMLError: If the form has no action attribute.
    """
    action = form.get("action", "")
    if not action:
        raise SAMLError("Form has no action attribute")

    data: dict[str, str] = {}
    for inp in form.find_all("input"):
        if not isinstance(inp, Tag):
            continue
        name = str(inp.get("name", ""))
        if name:
            data[name] = str(inp.get("value", ""))

    return str(action), data
