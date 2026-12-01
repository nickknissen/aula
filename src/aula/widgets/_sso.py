"""Single sign-on into widget providers that log in through a SAML form.

Aula opens some widgets by posting an SSO form to the provider, which then
sends the browser through SAML POST-binding forms: ``SAMLRequest`` towards the
identity provider and ``SAMLResponse`` back. A browser submits those forms by
itself; :func:`find_saml_form` finds them so the widgets client can do the same.
"""

from bs4 import BeautifulSoup, Tag

from ..auth._utils import parse_form
from ..auth.exceptions import SAMLError

MAX_SAML_HOPS = 5
"""How many SAML forms one sign-on may pass through before it is given up."""

SSO_HEADERS = {"Accept": "text/html,application/xhtml+xml"}

_SAML_FIELDS = ("SAMLRequest", "SAMLResponse")


def find_saml_form(html: str) -> tuple[str, dict[str, str]] | None:
    """Return the action and fields of the page's SAML form, or ``None`` if it has none.

    The form is found by its ``SAMLRequest`` or ``SAMLResponse`` field, so a
    provider's own forms are never mistaken for a SAML hop.

    Raises:
        SAMLError: If the SAML form is not a POST form or has no action.
    """
    soup = BeautifulSoup(html, "html.parser")
    for name in _SAML_FIELDS:
        field = soup.find("input", attrs={"name": name})
        if not isinstance(field, Tag):
            continue
        form = field.find_parent("form")
        if not isinstance(form, Tag):
            raise SAMLError(f"{name} field is not inside a form")
        method = str(form.get("method") or "post").lower()
        if method != "post":
            raise SAMLError(f"SAML form is sent with {method.upper()}, expected POST")
        return parse_form(form)
    return None
