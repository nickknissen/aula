"""MitID login through NemLog-in, from the MitID page to the SAMLResponse form.

Knows nothing about the service that asked for the login: it starts at the
NemLog-in ``/login/mitid`` page and stops at the page that holds the
``SAMLResponse`` form, which the service's own SAML broker then receives.
"""

import base64
import binascii
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal

import httpx
import qrcode
from bs4 import BeautifulSoup, Tag

from ..utils.diagnostics import credential_logger, diagnostic_url
from .browser_client import BrowserClient
from .exceptions import MitIDAuthError, MitIDError, SAMLError

_LOGGER = credential_logger(__name__)

MAX_REDIRECTS = 10

AuthMethod = Literal["app", "token"]
_AUTHENTICATOR_CODES: dict[AuthMethod, str] = {"app": "APP", "token": "TOKEN"}
_TOKEN_DIGITS = 6

_VERIFICATION_TOKEN = "__RequestVerificationToken"
_SESSION_UUID_COOKIE = "SessionUuid"
_CHALLENGE_COOKIE = "Challenge"


@dataclass(frozen=True)
class SamlResponsePage:
    """The page NemLog-in ends on: a form that posts ``SAMLResponse`` to the broker."""

    url: httpx.URL
    html: str


def redirect_target(response: httpx.Response) -> httpx.URL:
    """Resolve a redirect's ``Location`` against the address that answered."""
    return response.url.join(response.headers["location"])


def find_form_with_input(soup: BeautifulSoup, name: str) -> Tag | None:
    for form in soup.find_all("form"):
        if isinstance(form, Tag) and form.find("input", attrs={"name": name}):
            return form
    return None


def element_text(soup: BeautifulSoup, selector: str) -> str:
    element = soup.select_one(selector)
    return element.get_text(" ", strip=True) if isinstance(element, Tag) else ""


class PageSession:
    """Sends requests through the caller's client, one redirect at a time.

    The caller's client keeps its own headers and settings; every request passes
    its User-Agent and ``follow_redirects=False`` itself.
    """

    def __init__(self, client: httpx.AsyncClient, user_agent: str) -> None:
        self.client = client
        self._user_agent = user_agent

    async def request(
        self,
        method: str,
        url: httpx.URL | str,
        *,
        data: Mapping[str, str] | None = None,
        content: bytes | None = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        return await self.client.request(
            method,
            url,
            data=data,
            content=content,
            params=params,
            headers={"User-Agent": self._user_agent, **(headers or {})},
            follow_redirects=False,
        )

    async def get(
        self, url: httpx.URL | str, *, params: Mapping[str, str] | None = None
    ) -> httpx.Response:
        return await self.request("GET", url, params=params)

    async def post_form(
        self,
        url: httpx.URL | str,
        data: Mapping[str, str],
        *,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        return await self.request("POST", url, data=data, headers=headers)

    async def follow(
        self,
        response: httpx.Response,
        *,
        error: type[MitIDAuthError],
        purpose: str,
        stop_before: Callable[[httpx.URL], bool] | None = None,
        check: Callable[[httpx.URL], None] | None = None,
    ) -> httpx.Response:
        """Follow redirects until a page, or until the next target matches ``stop_before``.

        Returns the page, or the redirect whose target matched ``stop_before``.
        """
        hops = 0
        while response.is_redirect:
            target = redirect_target(response)
            if stop_before is not None and stop_before(target):
                return response
            if check is not None:
                check(target)
            hops += 1
            if hops > MAX_REDIRECTS:
                raise error(f"{purpose}: more than {MAX_REDIRECTS} redirects in a row")
            _LOGGER.debug("%s: redirected to %s", purpose, diagnostic_url(target))
            if response.status_code in (307, 308):
                sent = response.request
                content_type = sent.headers.get("content-type")
                response = await self.request(
                    sent.method,
                    target,
                    content=sent.content,
                    headers={"Content-Type": content_type} if content_type else None,
                )
            else:
                response = await self.get(target)
        return response

    def cookie(self, name: str, host: str) -> str | None:
        """Read a cookie set for exactly ``host``, with or without a leading dot."""
        for cookie in self.client.cookies.jar:
            if cookie.name == name and cookie.domain.lstrip(".") == host:
                return cookie.value
        return None


def _expect_page(response: httpx.Response, purpose: str) -> BeautifulSoup:
    if response.status_code != 200:
        raise SAMLError(f"{purpose}: unexpected HTTP {response.status_code}")
    return BeautifulSoup(response.text, "html.parser")


def _decode_base64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _read_aux(payload: object) -> tuple[str, str]:
    """Return the core client checksum as lower-case hex, and the authentication session id."""
    if not isinstance(payload, dict) or not payload.get("Aux"):
        raise MitIDError("Starting MitID: the answer has no Aux")
    try:
        aux = json.loads(_decode_base64(payload["Aux"]))
        checksum = _decode_base64(aux["coreClient"]["checksum"]).hex()
        session_id = aux["parameters"]["authenticationSessionId"]
    except (binascii.Error, ValueError, KeyError, TypeError) as err:
        raise MitIDError(f"Starting MitID: Aux cannot be read ({type(err).__name__})") from err
    if not isinstance(session_id, str) or not session_id:
        raise MitIDError("Starting MitID: Aux has no authentication session id")
    return checksum, session_id


def _identity_label(link: Tag) -> str:
    name = link.find("div", class_="list-link-text")
    detail = link.find("div", class_="link-list-detail")
    name_text = name.get_text(" ", strip=True) if isinstance(name, Tag) else ""
    detail_text = detail.get_text(" ", strip=True) if isinstance(detail, Tag) else ""
    return f"{name_text} ({detail_text})" if detail_text else name_text


def _hidden_inputs(soup: BeautifulSoup) -> dict[str, str]:
    fields: dict[str, str] = {}
    for field in soup.find_all("input", attrs={"type": "hidden"}):
        if isinstance(field, Tag) and field.get("name"):
            fields[str(field["name"])] = str(field.get("value", ""))
    return fields


class MitIDLogin:
    """Logs a user in with MitID at NemLog-in and returns the SAMLResponse page.

    ``browser_client`` is the MitID ``BrowserClient`` once the login has created it.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        user_agent: str,
        mitid_username: str,
        auth_method: AuthMethod = "app",
        on_qr_codes: Callable[[qrcode.QRCode, qrcode.QRCode], None] | None = None,
        on_qr_done: Callable[[], None] | None = None,
        on_otp_code: Callable[[str], None] | None = None,
        on_token_digits: Callable[[], Awaitable[str]] | None = None,
        on_password: Callable[[], Awaitable[str]] | None = None,
        on_identity_selected: Callable[[list[str]], Awaitable[int]] | None = None,
    ) -> None:
        self._client = client
        self._session = PageSession(client, user_agent)
        self._mitid_username = mitid_username
        self._auth_method: AuthMethod = auth_method
        self._on_qr_codes = on_qr_codes
        self._on_qr_done = on_qr_done
        self._on_otp_code = on_otp_code
        self._on_token_digits = on_token_digits
        self._on_password = on_password
        self._on_identity_selected = on_identity_selected
        self.browser_client: BrowserClient | None = None

    async def login(self, mitid_url: httpx.URL) -> SamlResponsePage:
        verification_token = await self._open_mitid_page(mitid_url)
        session_uuid, challenge = self._session_storage(mitid_url.host)
        checksum, authentication_session_id = await self._start_mitid(
            mitid_url, verification_token, session_uuid, challenge
        )
        auth_code = await self._approve(checksum, authentication_session_id)
        return await self._finish_mitid(
            mitid_url, verification_token, auth_code, session_uuid, challenge
        )

    async def _open_mitid_page(self, mitid_url: httpx.URL) -> str:
        _LOGGER.info("Opening the MitID page at %s", diagnostic_url(mitid_url))
        soup = _expect_page(await self._session.get(mitid_url), "Opening the MitID page")
        field = soup.find("input", attrs={"name": _VERIFICATION_TOKEN})
        if not isinstance(field, Tag) or not field.get("value"):
            raise SAMLError(f"Opening the MitID page: no {_VERIFICATION_TOKEN} field")
        return str(field["value"])

    def _session_storage(self, host: str) -> tuple[str, str]:
        """The values the MitID page's script copies from these cookies into session storage."""
        session_uuid = self._session.cookie(_SESSION_UUID_COOKIE, host)
        challenge = self._session.cookie(_CHALLENGE_COOKIE, host)
        if not session_uuid or not challenge:
            raise SAMLError(
                f"MitID session: the {_SESSION_UUID_COOKIE} or {_CHALLENGE_COOKIE} "
                "cookie is missing"
            )
        return session_uuid, challenge

    async def _start_mitid(
        self, mitid_url: httpx.URL, verification_token: str, session_uuid: str, challenge: str
    ) -> tuple[str, str]:
        initialize_url = mitid_url.join("/login/mitid/initialize")
        _LOGGER.info("Starting MitID at %s", diagnostic_url(initialize_url))
        response = await self._session.post_form(
            initialize_url,
            {
                _VERIFICATION_TOKEN: verification_token,
                "SessionStorageActiveSessionUuid": session_uuid,
                "SessionStorageActiveChallenge": challenge,
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Origin": f"{mitid_url.scheme}://{mitid_url.netloc.decode('ascii')}",
                "Referer": str(mitid_url),
            },
        )
        if response.status_code != 200:
            raise SAMLError(f"Starting MitID: unexpected HTTP {response.status_code}")
        try:
            payload = response.json()
            # The body is a JSON string that holds the JSON object.
            if isinstance(payload, str):
                payload = json.loads(payload)
        except ValueError as err:
            raise SAMLError("Starting MitID: the answer is not JSON (HTTP 200)") from err
        return _read_aux(payload)

    async def _approve(self, checksum: str, authentication_session_id: str) -> str:
        _LOGGER.info("Waiting for MitID approval with the %s authenticator", self._auth_method)
        browser = BrowserClient(
            checksum,
            authentication_session_id,
            self._client,
            on_qr_codes=self._on_qr_codes,
            on_qr_done=self._on_qr_done,
            on_otp_code=self._on_otp_code,
        )
        self.browser_client = browser
        await browser.initialize()
        offered = await browser.identify_as_user_and_get_available_authenticators(
            self._mitid_username
        )
        wanted = _AUTHENTICATOR_CODES[self._auth_method]
        if wanted not in offered:
            available = ", ".join(offered.values()) if offered else "none are offered"
            raise MitIDError(
                f"The MitID authenticator {wanted} is not available for this user. "
                f"Offered: {available}"
            )
        if self._auth_method == "app":
            await browser.authenticate_with_app()
        else:
            digits, password = await self._ask_token_and_password()
            await browser.authenticate_with_token_and_password(digits, password)
        return await browser.finalize_authentication_and_get_authorization_code()

    async def _ask_token_and_password(self) -> tuple[str, str]:
        if self._on_token_digits is None:
            raise MitIDError("A code display login needs a callback for the 6 digits")
        if self._on_password is None:
            raise MitIDError("A code display login needs a callback for the password")
        digits = (await self._on_token_digits()).strip()
        if not (digits.isascii() and digits.isdigit()):
            raise MitIDError("The code display digits must be numbers only")
        if len(digits) != _TOKEN_DIGITS:
            raise MitIDError(
                f"The code display shows {_TOKEN_DIGITS} digits, but {len(digits)} were given"
            )
        password = await self._on_password()
        if not password:
            raise MitIDError("The MitID password is empty")
        return digits, password

    async def _finish_mitid(
        self,
        mitid_url: httpx.URL,
        verification_token: str,
        auth_code: str,
        session_uuid: str,
        challenge: str,
    ) -> SamlResponsePage:
        _LOGGER.info("Finishing MitID at %s", diagnostic_url(mitid_url))
        response = await self._session.post_form(
            mitid_url,
            {
                _VERIFICATION_TOKEN: verification_token,
                "NewCulture": "",
                "MitIDUseConfirmed": "True",
                "MitIDAuthCode": auth_code,
                "MitIDAuthenticationCancelled": "",
                "MitIDCoreClientError": "",
                "SessionStorageActiveSessionUuid": session_uuid,
                "SessionStorageActiveChallenge": challenge,
            },
        )
        response = await self._session.follow(response, error=SAMLError, purpose="Finishing MitID")
        if response.status_code == 200 and response.url.path == "/loginoption":
            response = await self._choose_identity(response)
        return self._saml_response_page(response)

    async def _choose_identity(self, response: httpx.Response) -> httpx.Response:
        soup = BeautifulSoup(response.text, "html.parser")
        links = [
            link
            for link in soup.find_all("a", class_="list-link")
            if isinstance(link, Tag) and link.has_attr("data-loginoptions")
        ]
        if not links:
            raise SAMLError("Choosing a MitID identity: the page lists no identities")
        labels = [_identity_label(link) for link in links]
        _LOGGER.info("Choosing between %d MitID identities", len(labels))
        index = 0
        if self._on_identity_selected is not None:
            index = await self._on_identity_selected(labels)
        if not isinstance(index, int) or not 0 <= index < len(links):
            raise MitIDError(f"Identity choice {index!r} is not one of the {len(links)} offered")

        session_uuid, challenge = self._session_storage(response.url.host)
        fields = {
            **_hidden_inputs(soup),
            "ChosenOptionJson": str(links[index]["data-loginoptions"]),
            "SessionStorageActiveSessionUuid": session_uuid,
            "SessionStorageActiveChallenge": challenge,
        }
        chosen = await self._session.post_form(response.url, fields)
        return await self._session.follow(
            chosen, error=SAMLError, purpose="Choosing a MitID identity"
        )

    def _saml_response_page(self, response: httpx.Response) -> SamlResponsePage:
        soup = BeautifulSoup(response.text, "html.parser")
        if response.status_code == 200 and find_form_with_input(soup, "SAMLResponse"):
            return SamlResponsePage(url=response.url, html=response.text)
        message = (
            f"MitID login ended without a SAMLResponse form: HTTP {response.status_code} "
            f"at {response.url.path}"
        )
        _LOGGER.warning(message)
        error_text = element_text(soup, ".validation-summary-errors")
        raise SAMLError(f"{message}: {error_text}" if error_text else message)
