"""What Aula sent in a shape no live account has confirmed, with a sample fit to share.

A sample keeps the key names and, at most, the one value that was unexpected. Every other
value is replaced by its type: Aula's answers carry children's names, pickup people,
messages and teachers' notes.
"""

from __future__ import annotations

import re
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .base import AulaDataClass


class UnconfirmedKind(StrEnum):
    PRESENCE_STATUS = "presence_status"
    """A presence status number outside ``PresenceState``, or ``NOT_ARRIVED``, which only
    the mobile app's enum has."""
    MESSAGE_TYPE = "message_type"
    """A ``messageType`` in a thread that the client does not know."""
    WIDGET_BODY = "widget_body"
    """A provider's 2xx answer that holds none of the data the client reads."""


@dataclass
class UnconfirmedShape(AulaDataClass):
    kind: UnconfirmedKind
    sample: dict[str, Any]


_collector: ContextVar[list[UnconfirmedShape] | None] = ContextVar("aula_unconfirmed", default=None)

_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_CODE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")
_MAX_DEPTH = 4
_MAX_KEYS = 50
_TYPE_NAMES = {type(None): "null", bool: "bool", int: "int", float: "float", str: "str"}


@contextmanager
def collect_unconfirmed() -> Generator[list[UnconfirmedShape]]:
    """Collect what the calls made inside the block report, in the order they report it."""
    found: list[UnconfirmedShape] = []
    token = _collector.set(found)
    try:
        yield found
    finally:
        _collector.reset(token)


def report_unconfirmed(kind: UnconfirmedKind, sample: dict[str, Any]) -> None:
    """Hand ``sample`` to the innermost ``collect_unconfirmed`` block, if there is one."""
    found = _collector.get()
    if found is not None:
        found.append(UnconfirmedShape(kind=kind, sample=sample))


def payload_shape(value: Any, depth: int = 0) -> Any:
    """Return ``value`` with its keys kept and every value replaced by its type's name."""
    if isinstance(value, dict):
        if depth >= _MAX_DEPTH:
            return "object"
        return {
            _shape_key(key): payload_shape(item, depth + 1)
            for key, item in list(value.items())[:_MAX_KEYS]
        }
    if isinstance(value, list | tuple):
        if depth >= _MAX_DEPTH:
            return "list"
        return [payload_shape(value[0], depth + 1)] if value else []
    return _TYPE_NAMES.get(type(value), type(value).__name__)


def shareable_code(value: Any) -> Any:
    """Return ``value`` if it reads as a code such as ``AutoReply`` or ``9``, else its type."""
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 1000:
        return value
    if isinstance(value, str) and _CODE.fullmatch(value):
        return value
    return payload_shape(value)


def _shape_key(key: Any) -> str:
    # A key that is not a field name may be an id, a date or a name.
    text = str(key)
    return text if _KEY.fullmatch(text) else "<key>"
