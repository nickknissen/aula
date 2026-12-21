"""What Aula sent in a shape no live account has confirmed, with a sample fit to share.

A sample keeps every key and the values that cannot say who someone is: true, false, null,
counts and codes, and text that is Aula's or a provider's own wording. Other text is
replaced by its length, or by its format when it is a date or time, and an id by a note
that there was one. Aula's answers carry children's names, pickup people, messages and
teachers' notes.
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

# Text under these keys is a code or Aula's or a provider's own wording, the same for
# every user. EasyIQ explains a refusal in ErrorDescription, e.g. "Not licensed".
SAFE_TEXT_KEYS = frozenset(
    {
        "messageType",
        "moduleType",
        "itemType",
        "type",
        "status",
        "state",
        "lessonStatus",
        "ErrorCode",
        "errorCode",
        "ErrorDescription",
        "errorDescription",
    }
)
_LONGEST_SAFE_TEXT = 80
# Counts, codes and minutes stay below this; ids and phone numbers do not.
_LARGEST_NUMBER_KEPT = 1_000_000
_MAX_DEPTH = 6
_MAX_KEYS = 50
_MAX_ITEMS = 10
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_DATE_OR_TIME = re.compile(r"[0-9][0-9:.+\-TZ/ ]{0,39}")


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


def shareable(value: Any, key: str = "", depth: int = 0) -> Any:
    """Return ``value`` with its keys and only the values that cannot identify anyone."""
    if isinstance(value, dict):
        if depth >= _MAX_DEPTH:
            return f"<object, {len(value)} keys>"
        items = list(value.items())
        kept = {
            _shareable_key(name): shareable(item, str(name), depth + 1)
            for name, item in items[:_MAX_KEYS]
        }
        if len(items) > _MAX_KEYS:
            kept["<more>"] = f"<{len(items) - _MAX_KEYS} more keys>"
        return kept
    if isinstance(value, list | tuple):
        if depth >= _MAX_DEPTH:
            return f"<list, {len(value)} items>"
        kept_items = [shareable(item, key, depth + 1) for item in value[:_MAX_ITEMS]]
        if len(value) > _MAX_ITEMS:
            kept_items.append(f"<{len(value) - _MAX_ITEMS} more items>")
        return kept_items
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        if _names_an_id(key) or abs(value) >= _LARGEST_NUMBER_KEPT:
            return "<number>"
        return value
    if isinstance(value, str):
        return _shareable_text(value, key)
    return f"<{type(value).__name__}>"


def _shareable_text(text: str, key: str) -> str:
    if not text:
        return text
    if key in SAFE_TEXT_KEYS and len(text) <= _LONGEST_SAFE_TEXT:
        return text
    if _DATE_OR_TIME.fullmatch(text):
        return f"<text like {re.sub(r'[0-9]', '9', text)}>"
    return f"<text, {len(text)} characters>"


def _names_an_id(key: str) -> bool:
    return key.lower().endswith("id")


def _shareable_key(key: Any) -> str:
    # A key that is not a field name may be an id, a date or a name.
    text = str(key)
    return text if _KEY.fullmatch(text) else "<key>"
