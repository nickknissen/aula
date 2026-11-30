"""A child's SFO status as IST SFOweb shows it to a guardian."""

import re
from dataclasses import dataclass, field
from datetime import time
from enum import StrEnum

from bs4 import BeautifulSoup

from .base import AulaDataClass


class SfoWebState(StrEnum):
    """Where SFOweb says the child is, named like :class:`PresenceState`."""

    NOT_PRESENT = "not_present"
    PRESENT = "present"
    CHECKED_OUT = "checked_out"


_STATES = {
    "ikke kommet": SfoWebState.NOT_PRESENT,
    "kommet": SfoWebState.PRESENT,
    "gået hjem": SfoWebState.CHECKED_OUT,
}
_TIME = re.compile(r"\s+kl\.\s*(?P<hour>\d{1,2})[:.](?P<minute>\d{2})$", re.IGNORECASE)


@dataclass
class SfoWebStatus(AulaDataClass):
    """The status SFOweb shows for the child that is active in the session.

    SFOweb shows a single time: when the child arrived while it is there, and
    when it left once it has gone home. The arrival time is no longer shown
    after the child has gone home, so ``check_in_time`` is ``None`` then.

    The widgets client also fills in SFOweb's id and name for the child, and
    ``aula_child_id`` when exactly one Aula child has the same full name.
    """

    state: SfoWebState | None
    check_in_time: time | None = None
    check_out_time: time | None = None
    raw_text: str | None = None
    sfoweb_child_id: str | None = None
    name: str | None = None
    aula_child_id: int | None = None
    _raw: dict | None = field(default=None, repr=False)

    @classmethod
    def from_html(cls, html: str) -> SfoWebStatus | None:
        """Read the Status panel of an SFOweb page, or return ``None`` if it has none.

        Only the ``<h4>`` in the panel body is read. The panel heading is an
        ``<h4>`` as well, and other text in the body must not end up in the status.
        """
        soup = BeautifulSoup(html, "html.parser")
        for panel in soup.select(".panel"):
            heading = panel.select_one(".panel-heading")
            if heading is None or " ".join(heading.stripped_strings).casefold() != "status":
                continue
            status = panel.select_one(".panel-body h4")
            return cls.from_text(" ".join(status.stripped_strings) if status else "")
        return None

    @classmethod
    def from_text(cls, text: str) -> SfoWebStatus:
        """Parse a status line such as ``Kommet kl. 07:40`` or ``Gået hjem kl. 15:12``.

        Text SFOweb uses for anything else gives ``state=None`` and is kept in
        ``raw_text``.
        """
        raw_text = " ".join(text.split())
        match = _TIME.search(raw_text)
        label = raw_text[: match.start()] if match else raw_text
        at = _clock(match["hour"], match["minute"]) if match else None
        state = _STATES.get(label.casefold())
        return cls(
            state=state,
            check_in_time=at if state is SfoWebState.PRESENT else None,
            check_out_time=at if state is SfoWebState.CHECKED_OUT else None,
            raw_text=raw_text or None,
        )


def _clock(hour: str, minute: str) -> time | None:
    """Return the time of day, or ``None`` if it is not a real one."""
    h, m = int(hour), int(minute)
    return time(h, m) if h < 24 and m < 60 else None
