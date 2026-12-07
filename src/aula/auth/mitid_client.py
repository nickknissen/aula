"""Aula login: OAuth 2.0 with PKCE at login.aula.dk, through the UniLogin broker to MitID.

The MitID part at NemLog-in lives in :mod:`aula.auth.nemlogin`; this module does the
OAuth start, the broker's pages before and after MitID, the SAML hand-over to Aula
and the token requests.
"""

import base64
import hashlib
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any, Self

import httpx
import qrcode
from bs4 import BeautifulSoup, Tag

from ..const import (
    APP_REDIRECT_URI,
    AUTH_BASE_URL,
    OAUTH_AUTHORIZE_PATH,
    OAUTH_CLIENT_ID,
    OAUTH_SCOPE,
    OAUTH_TOKEN_PATH,
    STIL_SECURITY_CHECK_HOST,
    USER_AGENT,
)
from ..utils.diagnostics import credential_logger, diagnostic_url
from ._utils import parse_form
from .browser_client import BrowserClient
from .exceptions import (
    MitIDAuthError,
    MitIDError,
    NetworkError,
    OAuthError,
    PrivateOrganisationError,
    RateLimitedError,
    SAMLError,
    SecurityCheckError,
    TokenServerUnavailableError,
)
from .nemlogin import (
    AuthMethod,
    MitIDLogin,
    PageSession,
    SamlResponsePage,
    element_text,
    find_form_with_input,
    redirect_target,
    with_page_text,
)

_LOGGER = credential_logger(__name__)

_AUTH_METHODS: dict[str, AuthMethod] = {"app": "app", "token": "token"}
_BUTTON_TYPES = {"submit", "button", "image", "reset"}
_PARENT_ROLE = "KONTAKT"
_TOKEN_URL = f"{AUTH_BASE_URL}{OAUTH_TOKEN_PATH}"


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _refuse_security_check(url: httpx.URL) -> None:
    if url.host == STIL_SECURITY_CHECK_HOST:
        raise SecurityCheckError(
            "The login was stopped by a bot check, most likely because you are not "
            "connecting from a Danish IP address.\n"
            f"The UniLogin broker sent the login to {STIL_SECURITY_CHECK_HOST}, which only "
            "a browser can pass. Try again from a connection in Denmark."
        )


def _soup(response: httpx.Response) -> BeautifulSoup:
    return BeautifulSoup(response.text, "html.parser")


def _next_button_form(soup: BeautifulSoup) -> Tag | None:
    """The broker's "logged in" page: a form with only a Next button."""
    return soup.select_one("form:has(#confirmation-button)")


def _form_inputs(form: Tag) -> tuple[str, dict[str, str]]:
    """The form's action and its input fields, leaving out buttons as a browser does."""
    action, fields = parse_form(form)
    for field in form.find_all("input"):
        if isinstance(field, Tag) and str(field.get("type", "")).lower() in _BUTTON_TYPES:
            fields.pop(str(field.get("name", "")), None)
    return action, fields


def _with_expiry(tokens: dict[str, Any]) -> dict[str, Any]:
    expires_in = tokens.get("expires_in")
    if expires_in is not None:
        try:
            tokens["expires_at"] = time.time() + int(expires_in)
        except TypeError, ValueError:
            _LOGGER.warning("Token answer has an expires_in that is not a number")
    return tokens


def _token_dict(response: httpx.Response, failure: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as err:
        raise OAuthError(f"{failure}: the answer is not JSON") from err
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise OAuthError(f"{failure}: the answer has no access_token")
    return payload


async def refresh_tokens(
    refresh_token: str, httpx_client: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    """Swap a refresh token for new tokens at Aula's token server.

    Uses ``httpx_client`` without closing it, or makes and closes its own.
    Raises only ``MitIDAuthError`` subclasses: ``NetworkError`` (and its
    subclasses) when the token server cannot answer, ``OAuthError`` when it
    refuses the refresh token.
    """
    try:
        if httpx_client is not None:
            return await _request_refresh(httpx_client, refresh_token)
        async with httpx.AsyncClient(
            follow_redirects=False, timeout=30, headers={"User-Agent": USER_AGENT}
        ) as own_client:
            return await _request_refresh(own_client, refresh_token)
    except MitIDAuthError:
        raise
    except httpx.TransportError as error:
        raise NetworkError(f"Could not reach the token server: {type(error).__name__}") from error
    except Exception as error:
        raise OAuthError(f"Token refresh failed: unexpected {type(error).__name__}") from error


async def _request_refresh(client: httpx.AsyncClient, refresh_token: str) -> dict[str, Any]:
    _LOGGER.info("Refreshing the access token at %s", diagnostic_url(_TOKEN_URL))
    response = await PageSession(client, USER_AGENT).post_form(
        _TOKEN_URL,
        {
            "grant_type": "refresh_token",
            "client_id": OAUTH_CLIENT_ID,
            "refresh_token": refresh_token,
        },
        headers={"Accept": "application/json"},
    )
    status = response.status_code
    if response.is_success:
        tokens = _token_dict(response, "Token refresh failed")
        if not tokens.get("refresh_token"):
            tokens["refresh_token"] = refresh_token
        return _with_expiry(tokens)
    # Aula answers a redirect, a timeout or a 5xx while it is down for maintenance.
    if status == 408 or response.is_server_error or 300 <= status < 400:
        raise TokenServerUnavailableError(status)
    if status == 429:
        raise RateLimitedError("The token server is rate limiting refresh requests")
    raise OAuthError(f"Token refresh failed: HTTP {status}")


class _CallbackGuard:
    """Remembers what the caller's callbacks raised, so it can reach them unchanged."""

    def __init__(self) -> None:
        self._raised: BaseException | None = None

    def raised(self, error: BaseException) -> bool:
        return error is self._raised

    def sync[**P, R](self, callback: Callable[P, R] | None) -> Callable[P, R] | None:
        if callback is None:
            return None

        def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return callback(*args, **kwargs)
            except Exception as error:
                self._raised = error
                raise

        return guarded

    def awaitable[**P, R](
        self, callback: Callable[P, Awaitable[R]] | None
    ) -> Callable[P, Awaitable[R]] | None:
        if callback is None:
            return None

        async def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return await callback(*args, **kwargs)
            except Exception as error:
                self._raised = error
                raise

        return guarded


_MITID_IDP = "nemlogin3"
_PRIVATE_ORGANISATION_IDP = "nemlogin3_privat"


class MitIDAuthClient:
    """Logs in to Aula with MitID and refreshes the tokens it gets."""

    def __init__(
        self,
        mitid_username: str,
        timeout: int = 30,
        on_qr_codes: Callable[[qrcode.QRCode, qrcode.QRCode], None] | None = None,
        on_qr_done: Callable[[], None] | None = None,
        httpx_client: httpx.AsyncClient | None = None,
        on_identity_selected: Callable[[list[str]], Awaitable[int]] | None = None,
        auth_method: str = "app",
        on_token_digits: Callable[[], Awaitable[str]] | None = None,
        on_password: Callable[[], Awaitable[str]] | None = None,
        on_otp_code: Callable[[str], None] | None = None,
        private_organisation: bool = False,
    ) -> None:
        if auth_method not in _AUTH_METHODS:
            raise ValueError(f"auth_method must be 'app' or 'token', not {auth_method!r}")
        self._mitid_username = mitid_username
        self._auth_method = _AUTH_METHODS[auth_method]
        self._idp = _PRIVATE_ORGANISATION_IDP if private_organisation else _MITID_IDP
        self._on_qr_codes = on_qr_codes
        self._on_qr_done = on_qr_done
        self._on_identity_selected = on_identity_selected
        self._on_token_digits = on_token_digits
        self._on_password = on_password
        self._on_otp_code = on_otp_code
        self._owns_client = httpx_client is None
        self._client = (
            httpx_client
            if httpx_client is not None
            else httpx.AsyncClient(follow_redirects=False, timeout=timeout)
        )
        self._session = PageSession(self._client, USER_AGENT)
        self._mitid_login: MitIDLogin | None = None
        self.tokens: dict[str, Any] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @property
    def access_token(self) -> str | None:
        return self.tokens.get("access_token") if self.tokens else None

    @property
    def refresh_token(self) -> str | None:
        return self.tokens.get("refresh_token") if self.tokens else None

    @property
    def is_authenticated(self) -> bool:
        return bool(self.access_token)

    @property
    def cookies(self) -> dict[str, str]:
        """Cookies for aula.dk and its subdomains, the ones Aula's API session needs."""
        return {
            cookie.name: cookie.value
            for cookie in self._client.cookies.jar
            if cookie.value is not None
            and (cookie.domain.lstrip(".") == "aula.dk" or cookie.domain.endswith(".aula.dk"))
        }

    @property
    def mitid_client(self) -> BrowserClient | None:
        return self._mitid_login.browser_client if self._mitid_login else None

    async def authenticate(self) -> dict[str, Any]:
        """Log in through MitID and return ``{"success": True, "tokens": ...}``.

        Every failure is a ``MitIDAuthError``, except what the caller's callbacks
        raise, which reaches the caller unchanged.
        """
        if not self._mitid_username:
            raise MitIDError("A MitID username is needed to log in")
        guard = _CallbackGuard()
        try:
            tokens = await self._log_in(guard)
        except MitIDAuthError:
            raise
        except Exception as error:
            if guard.raised(error):
                raise
            if isinstance(error, httpx.TransportError):
                raise NetworkError(
                    f"Authentication failed: could not reach the login servers "
                    f"({type(error).__name__})"
                ) from error
            raise MitIDAuthError(
                f"Authentication failed: unexpected {type(error).__name__}"
            ) from error
        self.tokens = tokens
        return {"success": True, "tokens": tokens}

    async def _log_in(self, guard: _CallbackGuard) -> dict[str, Any]:
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(32)
        broker_url = await self._start_oauth(state, challenge)
        idp_page = await self._open_broker(broker_url)
        mitid_url = await self._choose_mitid(idp_page)
        self._mitid_login = MitIDLogin(
            self._session,
            mitid_username=self._mitid_username,
            auth_method=self._auth_method,
            on_qr_codes=guard.sync(self._on_qr_codes),
            on_qr_done=guard.sync(self._on_qr_done),
            on_otp_code=guard.sync(self._on_otp_code),
            on_token_digits=guard.awaitable(self._on_token_digits),
            on_password=guard.awaitable(self._on_password),
            on_identity_selected=guard.awaitable(self._on_identity_selected),
        )
        saml_page = await self._mitid_login.login(mitid_url)
        post_broker_login = await self._return_to_broker(saml_page)
        aula_saml_page = await self._finish_at_broker(post_broker_login)
        authorize_url = await self._hand_saml_to_aula(aula_saml_page)
        code = await self._read_code(authorize_url, state)
        return await self._exchange_code(code, verifier)

    async def _follow(
        self, response: httpx.Response, purpose: str, **kwargs: Any
    ) -> httpx.Response:
        return await self._session.follow(
            response, purpose=purpose, check=_refuse_security_check, **kwargs
        )

    async def _start_oauth(self, state: str, challenge: str) -> httpx.URL:
        url = f"{AUTH_BASE_URL}{OAUTH_AUTHORIZE_PATH}"
        _LOGGER.info("Step 1: starting OAuth at %s", diagnostic_url(url))
        response = await self._session.get(
            url,
            params={
                "response_type": "code",
                "client_id": OAUTH_CLIENT_ID,
                "scope": OAUTH_SCOPE,
                "redirect_uri": APP_REDIRECT_URI,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        if not response.is_redirect:
            raise OAuthError(
                f"Starting OAuth: expected a redirect, got HTTP {response.status_code}"
            )
        target = redirect_target(response)
        _LOGGER.info("Step 1: OAuth sent the login on to %s", diagnostic_url(target))
        return target

    async def _open_broker(self, broker_url: httpx.URL) -> httpx.Response:
        _LOGGER.info("Step 2: opening the broker's login choice at %s", diagnostic_url(broker_url))
        _refuse_security_check(broker_url)
        purpose = "Opening the broker's login choice"
        response = await self._follow(await self._session.get(broker_url), purpose)
        if response.status_code != 200:
            raise SAMLError(f"{purpose}: unexpected HTTP {response.status_code}")
        return response

    async def _choose_mitid(self, idp_page: httpx.Response) -> httpx.URL:
        purpose = "Choosing MitID at the broker"
        form = _soup(idp_page).select_one("form:has([name=selectedIdp][value=nemlogin3])")
        if form is None:
            raise SAMLError(f"{purpose}: no MitID choice on the page (HTTP {idp_page.status_code})")
        action, _ = parse_form(form)
        action_url = idp_page.url.join(action)
        _LOGGER.info("Step 3: choosing MitID at %s", diagnostic_url(action_url))
        response = await self._session.post_form(action_url, {"selectedIdp": self._idp})
        if not response.is_redirect:
            raise SAMLError(f"{purpose}: expected a redirect, got HTTP {response.status_code}")
        response = await self._follow(
            response, purpose, stop_before=lambda url: url.path == "/login/mitid"
        )
        if not response.is_redirect:
            raise SAMLError(
                f"{purpose}: the MitID page was not reached (HTTP {response.status_code})"
            )
        return redirect_target(response)

    async def _return_to_broker(self, saml_page: SamlResponsePage) -> httpx.Response:
        purpose = "Returning from MitID to the broker"
        form = find_form_with_input(BeautifulSoup(saml_page.html, "html.parser"), "SAMLResponse")
        if form is None:
            raise SAMLError(f"{purpose}: no SAMLResponse form")
        action, fields = parse_form(form)
        action_url = saml_page.url.join(action)
        _LOGGER.info("Step 8: returning to the broker at %s", diagnostic_url(action_url))
        data = {name: fields[name] for name in ("RelayState", "SAMLResponse") if name in fields}
        response = await self._session.post_form(action_url, data)
        if not response.is_redirect:
            raise SAMLError(f"{purpose}: expected a redirect, got HTTP {response.status_code}")
        return response

    async def _finish_at_broker(self, redirect: httpx.Response) -> httpx.Response:
        purpose = "Finishing at the broker's post-broker-login page"
        _LOGGER.info("Step 9: opening %s", diagnostic_url(redirect_target(redirect)))
        page = await self._follow(redirect, purpose)
        soup = _soup(page)
        form = soup.select_one("form[method=post i]")
        if form is None:
            raise self._broker_page_error(page, soup)

        action, fields = _form_inputs(form)
        if "selected-aktoer" in fields:
            # Users with several UniLogin roles pick one; the parent role is the one Aula wants.
            fields["selected-aktoer"] = _PARENT_ROLE
        _LOGGER.info("Step 9: posting the broker's form with fields: %s", ", ".join(fields))
        response = await self._session.post_form(page.url.join(action), fields)

        if response.status_code == 200:
            confirmation = _soup(response)
            confirm_form = find_form_with_input(confirmation, "confirmed") or _next_button_form(
                confirmation
            )
            if confirm_form is not None:
                _LOGGER.info("Step 9: confirming at the broker")
                action, fields = _form_inputs(confirm_form)
                if "confirmed" in fields:
                    fields["confirmed"] = "true"
                response = await self._session.post_form(response.url.join(action), fields)

        if not response.is_redirect:
            refusal = _soup(response)
            error_text = element_text(refusal, "#kc-error-message") or element_text(
                refusal, "#kc-page-title"
            )
            message = f"No redirect from post-broker-login: HTTP {response.status_code}"
            raise SAMLError(with_page_text(message, error_text))
        return await self._follow(response, purpose)

    @staticmethod
    def _broker_page_error(page: httpx.Response, soup: BeautifulSoup) -> SAMLError:
        feedback = element_text(soup, ".alert-text, .kc-feedback-text")
        if feedback and "privat" in feedback.lower():
            return PrivateOrganisationError(
                "UniLogin refused the login because this MitID is tied to a private "
                'organisation. Log in through "MitID for private organisation" instead. '
                f"Page says: {feedback}"
            )
        message = f"The post-broker-login page has no form: HTTP {page.status_code}"
        return SAMLError(with_page_text(message, feedback))

    async def _hand_saml_to_aula(self, page: httpx.Response) -> httpx.URL:
        purpose = "Handing the SAML response to Aula"
        form = find_form_with_input(_soup(page), "SAMLResponse")
        if form is None:
            raise SAMLError(f"{purpose}: no SAMLResponse form (HTTP {page.status_code})")
        action, fields = _form_inputs(form)
        action_url = page.url.join(action)
        _LOGGER.info("Step 10: posting SAML to %s", diagnostic_url(action_url))
        response = await self._session.post_form(action_url, fields)
        if not response.is_redirect:
            raise SAMLError(f"{purpose}: expected a redirect, got HTTP {response.status_code}")
        return redirect_target(response)

    async def _read_code(self, authorize_url: httpx.URL, state: str) -> str:
        purpose = "Reading the authorization code"
        _LOGGER.info("Step 11: reading the code from %s", diagnostic_url(authorize_url))
        response = await self._session.get(authorize_url)
        if not response.is_redirect:
            raise OAuthError(f"{purpose}: expected a redirect, got HTTP {response.status_code}")
        target = redirect_target(response)
        app = httpx.URL(APP_REDIRECT_URI)
        if (target.scheme, target.host) != (app.scheme, app.host):
            raise OAuthError(f"{purpose}: the redirect does not go to the app's redirect URI")
        returned_state = target.params.get("state")
        if not returned_state or not secrets.compare_digest(returned_state, state):
            raise OAuthError(f"{purpose}: the state is missing or not the one sent")
        code = target.params.get("code")
        if not code:
            raise OAuthError("No authorization code in the redirect to the app")
        return code

    async def _post_token(self, fields: dict[str, str]) -> httpx.Response:
        return await self._session.post_form(
            _TOKEN_URL, fields, headers={"Accept": "application/json"}
        )

    async def _exchange_code(self, code: str, verifier: str) -> dict[str, Any]:
        _LOGGER.info("Step 12: exchanging the code for tokens at %s", diagnostic_url(_TOKEN_URL))
        response = await self._post_token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": APP_REDIRECT_URI,
                "client_id": OAUTH_CLIENT_ID,
                "code_verifier": verifier,
            }
        )
        if not response.is_success:
            raise OAuthError(f"Token exchange failed: HTTP {response.status_code}")
        return _with_expiry(_token_dict(response, "Token exchange failed"))

    async def refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        """Swap a refresh token for new tokens, which become this client's tokens.

        Raises the same errors as :func:`refresh_tokens`.
        """
        self.tokens = await refresh_tokens(refresh_token, self._client)
        return self.tokens
