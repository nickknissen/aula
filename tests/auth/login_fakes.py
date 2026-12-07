"""A fake Aula login: login.aula.dk, the UniLogin broker and NemLog-in, behind httpx.MockTransport.

The MitID approval itself (step 6) cannot be faked at the HTTP level, so tests
replace ``BrowserClient`` with :class:`FakeBrowserClient`.
"""

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx

from aula.const import APP_REDIRECT_URI

BROKER = "https://broker.unilogin.dk"
REALM = f"{BROKER}/auth/realms/broker"
NEMLOGIN = "https://login.nemlog-in.dk"
MITID = "https://nemlog-in.mitid.dk"
AUTHORIZE = "https://login.aula.dk/simplesaml/module.php/oidc/authorize.php"
ACS = "https://login.aula.dk/simplesaml/module.php/saml/sp/saml2-acs.php/app-level3-sp"
TOKEN = "https://login.aula.dk/simplesaml/module.php/oidc/token.php"

CHECKSUM_BYTES = bytes(range(0xF0, 0x100)) + b"\x00\x01\xab"
SESSION_ID = "auth-session-1"
VERIFICATION_FIELD = "verification-field-value"
SESSION_UUID = "session-uuid-1"
CHALLENGE = "challenge-1"
MITID_CODE = "mitid-code-1"
SAML_RESPONSE = "saml-response-1"
AULA_CODE = "aula-code-1"


def html(body: str) -> str:
    return f"<html><body>{body}</body></html>"


def page(body: str, status: int = 200, **kwargs: Any) -> httpx.Response:
    return httpx.Response(status, text=html(body), **kwargs)


def redirect(location: str, status: int = 302, cookies: list[str] | None = None) -> httpx.Response:
    headers = [("location", location)] + [("set-cookie", cookie) for cookie in cookies or []]
    return httpx.Response(status, headers=headers)


def form_body(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.content.decode(), keep_blank_values=True))


def encode_aux() -> str:
    aux = {
        "coreClient": {"checksum": base64.b64encode(CHECKSUM_BYTES).decode()},
        "parameters": {"authenticationSessionId": SESSION_ID},
    }
    return base64.b64encode(json.dumps(aux).encode()).decode()


IDPS = ("nemlogin3", "nemlogin3_privat")


def saml_form_page(idp: str) -> str:
    return html(
        f'<form method="post" action="{REALM}/broker/{idp}/endpoint">'
        '<input type="hidden" name="RelayState" value="relay-1">'
        f'<input type="hidden" name="SAMLResponse" value="{SAML_RESPONSE}">'
        "</form><script>document.forms[0].submit()</script>"
    )


@dataclass
class Identity:
    name: str
    detail: str
    option: str


@dataclass
class FakeLogin:
    """Answers each request the way the real servers did, with switches for the variants."""

    bot_check: bool = False
    identities: list[Identity] | None = None
    mitid_error: str | None = None
    roles: bool = False
    confirmation: bool = False
    confirmation_button: bool = False
    private_organisation: bool = False
    alert_markup: bool = False
    refuse_post_broker_login: bool = False
    idp: str = "nemlogin3"
    app_redirect: Callable[[str], str] | None = None
    tokens: dict[str, Any] = field(
        default_factory=lambda: {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 3600,
            "token_type": "Bearer",
        }
    )
    requests: list[httpx.Request] = field(default_factory=list)
    oauth_query: dict[str, str] = field(default_factory=dict)
    saml_received: bool = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def sent(self, method: str, url_prefix: str) -> list[httpx.Request]:
        return [
            request
            for request in self.requests
            if request.method == method and str(request.url).startswith(url_prefix)
        ]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url.copy_with(query=None))
        response = None
        if request.method == "GET":
            response = self._get(url, request)
        elif request.method == "POST":
            response = self._post(url, request)
        return response or httpx.Response(404, text="not found")

    def _get(self, url: str, request: httpx.Request) -> httpx.Response | None:
        query = dict(request.url.params)
        if url == AUTHORIZE:
            return self._authorize(query)
        if url == f"{REALM}/protocol/saml-stil":
            if self.bot_check:
                return redirect(f"{BROKER}/NDBD/init?x=1")
            return page(
                f'<form method="post" action="{REALM}/login-actions/authenticate'
                '?client_data=d&client_id=c&execution=e&session_code=s&tab_id=t">'
                '<button name="selectedIdp" value="uni_idp">UniLogin</button>'
                '<button name="selectedIdp" value="nemlogin3">MitID</button>'
                '<button name="showIdpList">Flere</button></form>',
                headers=[("set-cookie", "AUTH_SESSION_ID=a1; Path=/auth/realms/broker/")],
            )
        if url == f"{BROKER}/NDBD/init":
            return redirect("https://security-check.stil.dk/NDBD/validate?x=1")
        if url in [f"{REALM}/broker/{idp}/login" for idp in IDPS]:
            return redirect(f"{NEMLOGIN}/idp/saml/3.0/?RelayState=r&SAMLRequest=q")
        if url == f"{NEMLOGIN}/idp/saml/3.0/":
            return redirect(f"{MITID}/idp/saml/3.0/?RelayState=r&SAMLRequest=q", status=307)
        if url == f"{MITID}/idp/saml/3.0/":
            return redirect(
                "/login/mitid",
                cookies=[
                    f"SessionUuid={SESSION_UUID}; Domain=nemlog-in.mitid.dk; Path=/",
                    f"Challenge={CHALLENGE}; Domain=nemlog-in.mitid.dk; Path=/",
                    "AuthnTicket=t1; Path=/",
                    "Flow=f1; Path=/",
                ],
            )
        if url == f"{MITID}/login/mitid":
            fields = "".join(
                f'<input type="hidden" name="{name}" value="">'
                for name in (
                    "NewCulture",
                    "MitIDUseConfirmed",
                    "MitIDAuthCode",
                    "MitIDAuthenticationCancelled",
                    "MitIDCoreClientError",
                    "SessionStorageActiveSessionUuid",
                    "SessionStorageActiveChallenge",
                )
            )
            return page(
                '<form method="post" action="/login/mitid">'
                f'<input type="hidden" name="__RequestVerificationToken" '
                f'value="{VERIFICATION_FIELD}">{fields}</form>',
                headers=[("set-cookie", "__RequestVerificationToken=cookie-value; Path=/")],
            )
        if url == f"{MITID}/loginoption" and self.identities:
            links = "".join(
                f"<a class=\"list-link\" data-loginoptions='{identity.option}'>"
                f'<div class="list-link-text">{identity.name}</div>'
                + (
                    f'<div class="link-list-detail">{identity.detail}</div>'
                    if identity.detail
                    else ""
                )
                + "</a>"
                for identity in self.identities
            )
            return page(
                '<input type="hidden" name="__RequestVerificationToken" value="option-token">'
                f"{links}"
            )
        if url == f"{MITID}/login/chosen":
            return httpx.Response(200, text=saml_form_page(self.idp))
        if url == f"{MITID}/login/error":
            return page(
                f'<div class="validation-summary-errors"><p>{self.mitid_error}</p></div>'
                f'<input type="hidden" name="SAMLResponse" value="{SAML_RESPONSE}">'
            )
        if url == f"{REALM}/login-actions/post-broker-login":
            return self._post_broker_login_page()
        if url == f"{REALM}/broker/after-post-broker-login":
            return page(
                f'<form id="saml-post-binding" method="post" action="{ACS}">'
                f'<input type="hidden" name="SAMLResponse" value="aula-saml-1">'
                '<input type="hidden" name="RelayState" value="aula-relay-1">'
                "</form>",
                headers=[("set-cookie", "KEYCLOAK_IDENTITY=k1; Path=/auth/realms/broker/")],
            )
        return None

    def _authorize(self, query: dict[str, str]) -> httpx.Response:
        if not self.saml_received:
            self.oauth_query = query
            return redirect(
                f"{REALM}/protocol/saml-stil?SAMLRequest=q&SigAlg=a&Signature=s",
                cookies=["SimpleSAML=simple-1; Path=/; Secure"],
            )
        state = self.oauth_query["state"]
        if self.app_redirect is not None:
            return redirect(self.app_redirect(state))
        return redirect(f"{APP_REDIRECT_URI}?{urlencode({'code': AULA_CODE, 'state': state})}")

    def _post_broker_login_page(self) -> httpx.Response:
        if self.private_organisation and self.idp != "nemlogin3_privat":
            css_class = "alert-text" if self.alert_markup else "kc-feedback-text"
            return page(
                f'<p class="{css_class}">Du er tilknyttet en privat organisation. '
                "Kontakt din skole.</p>"
            )
        role_field = '<input type="hidden" name="selected-aktoer" value="">' if self.roles else ""
        return page(
            f'<form method="post" action="{REALM}/login-actions/post-broker-login'
            '?client_data=d&client_id=c&execution=e&session_code=s&tab_id=t">'
            f'<input type="hidden" name="state" value="broker-state">{role_field}'
            '<button type="submit" name="accept">OK</button></form>'
        )

    def _post(self, url: str, request: httpx.Request) -> httpx.Response | None:
        body = form_body(request)
        if url == f"{REALM}/login-actions/authenticate" and body.get("selectedIdp") in IDPS:
            self.idp = body["selectedIdp"]
            return redirect(
                f"{REALM}/broker/{self.idp}/login?client_id=c&session_code=s&tab_id=t",
                status=303,
                cookies=[f"RECENTLY_USED_IDP={self.idp}; Path=/"],
            )
        if url == f"{MITID}/login/mitid/initialize":
            payload = {"CoreClientUrl": "u", "Checksum": "c", "Algorithm": "a", "Aux": encode_aux()}
            return httpx.Response(200, json=json.dumps(payload))
        if url == f"{MITID}/login/mitid":
            if self.identities:
                return redirect("/loginoption?returnUrl=x")
            if self.mitid_error:
                return redirect("/login/error")
            return httpx.Response(200, text=saml_form_page(self.idp))
        if url == f"{MITID}/loginoption":
            return redirect("/login/chosen")
        if url in [f"{REALM}/broker/{idp}/endpoint" for idp in IDPS]:
            return redirect(
                f"{REALM}/login-actions/post-broker-login?client_data=d&client_id=c&tab_id=t"
            )
        if url == f"{REALM}/login-actions/post-broker-login":
            if self.refuse_post_broker_login or (
                self.roles and body.get("selected-aktoer") != "KONTAKT"
            ):
                return page(
                    '<h1 id="kc-page-title">Fejl</h1>'
                    '<p id="kc-error-message">Ugyldig anmodning.</p>',
                    status=400,
                )
            if self.confirmation:
                return page(
                    '<form method="post" action="/auth/realms/broker/login-actions/confirm?x=1">'
                    '<input type="hidden" name="confirmed" value="">'
                    '<input type="hidden" name="code" value="confirm-1"></form>'
                )
            if self.confirmation_button:
                return page(
                    '<form method="post" action="/auth/realms/broker/login-actions/confirm?x=1">'
                    '<button id="confirmation-button" name="accept" type="submit">Næste</button>'
                    "</form>"
                )
            return self._after_post_broker_login()
        if url == f"{REALM}/login-actions/confirm" and (
            body.get("confirmed") == "true" or self.confirmation_button
        ):
            return self._after_post_broker_login()
        if url == ACS:
            self.saml_received = True
            return redirect(f"{AUTHORIZE}?{urlencode(self.oauth_query)}", status=303)
        if url == TOKEN:
            return httpx.Response(200, json=self.tokens)
        return None

    @staticmethod
    def _after_post_broker_login() -> httpx.Response:
        return redirect(
            f"{REALM}/broker/after-post-broker-login"
            "?client_data=d&client_id=c&session_code=s&tab_id=t"
        )


@dataclass
class BrowserScript:
    """What the fake BrowserClient offers and does, and what it was given."""

    offered: dict[str, str] = field(default_factory=lambda: {"APP": "MitID app"})
    code: str = MITID_CODE
    error: BaseException | None = None
    call_qr_codes: bool = False
    created_with: tuple[Any, ...] = ()
    token_login: tuple[str, str] | None = None


def fake_browser_client(script: BrowserScript) -> type:
    class FakeBrowserClient:
        def __init__(self, checksum, session_id, http_client, **callbacks):
            script.created_with = (checksum, session_id, http_client, callbacks)
            self._callbacks = callbacks

        async def initialize(self) -> None:
            pass

        async def identify_as_user_and_get_available_authenticators(self, user_id):
            return script.offered

        async def authenticate_with_app(self) -> None:
            if script.call_qr_codes:
                self._callbacks["on_qr_codes"](object(), object())
            if script.error is not None:
                raise script.error

        async def authenticate_with_token_and_password(self, digits, password) -> None:
            script.token_login = (digits, password)

        async def finalize_authentication_and_get_authorization_code(self) -> str:
            return script.code

    return FakeBrowserClient
