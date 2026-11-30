"""A child as IST SFOweb lists it in its child picker."""

import re
from dataclasses import dataclass, field

from bs4 import BeautifulSoup

from .base import AulaDataClass

_SELECTOR = re.compile(r'submitTopMenuForm\(\s*"F_News"\s*,\s*""\s*,\s*"(?P<selector>[^"]+)"')


@dataclass
class SfoWebChild(AulaDataClass):
    """A child in the guardian's SFOweb session.

    ``selector`` is what SFOweb's child picker posts to switch to the child:
    ``<sfoweb_child_id>|<institution>|<n>``. Its first part is SFOweb's own id
    for the child, which is also how a page names the child it is about.
    SFOweb shows no Aula id anywhere, so this is the only stable key.
    """

    sfoweb_child_id: str
    name: str
    selector: str
    _raw: dict | None = field(default=None, repr=False)

    @classmethod
    def from_html(cls, html: str) -> list[SfoWebChild]:
        """Return the children in the page's child picker, or ``[]`` if it has none."""
        children: dict[str, SfoWebChild] = {}
        for link in BeautifulSoup(html, "html.parser").select("#change_child_content a"):
            match = _SELECTOR.search(str(link.get("onclick") or ""))
            name = " ".join(link.get_text(" ").split())
            if match and name:
                selector = match["selector"]
                child_id = selector.split("|", 1)[0]
                children.setdefault(
                    child_id, cls(sfoweb_child_id=child_id, name=name, selector=selector)
                )
        return list(children.values())
