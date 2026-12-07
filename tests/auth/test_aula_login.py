"""The Aula login from OAuth start to tokens, against a fake set of login servers."""

import ast
import asyncio
import base64
import hashlib
import importlib.util
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from aula.auth import nemlogin
from aula.auth.exceptions import (
    MitIDAuthError,
    MitIDError,
    NetworkError,
    OAuthError,
    PrivateOrganisationError,
    SAMLError,
    SecurityCheckError,
    TokenInvalidError,
)
from aula.auth.mitid_client import MitIDAuthClient
from aula.const import USER_AGENT

from .login_fakes import (
    AULA_CODE,
    CHALLENGE,
    CHECKSUM_BYTES,
    MITID,
    MITID_CODE,
    REALM,
    SESSION_ID,
    SESSION_UUID,
    TOKEN,
    VERIFICATION_FIELD,
    BrowserScript,
    FakeLogin,
    Identity,
    fake_browser_client,
    form_body,
    redirect,
)


@pytest.fixture
def script():
    script = BrowserScript()
    with patch.object(nemlogin, "BrowserClient", fake_browser_client(script)):
        yield script


async def log_in(server: FakeLogin, **kwargs) -> tuple[MitIDAuthClient, dict]:
    async with httpx.AsyncClient(transport=server.transport()) as http:
        client = MitIDAuthClient("bruger-et", httpx_client=http, **kwargs)
        result = await client.authenticate()
        return client, result


@pytest.mark.asyncio
async def test_full_login_with_one_identity_one_role_and_the_app(script):
    server = FakeLogin()
    client, result = await log_in(server)

    assert result["success"] is True
    assert result["tokens"]["access_token"] == "access-1"
    assert result["tokens"]["expires_at"] > 0
    assert client.tokens == result["tokens"]
    assert client.access_token == "access-1"
    assert client.refresh_token == "refresh-1"
    assert client.is_authenticated
    assert client.mitid_client is not None

    checksum, session_id, _, callbacks = script.created_with
    assert checksum == CHECKSUM_BYTES.hex()
    assert session_id == SESSION_ID
    assert set(callbacks) == {"on_qr_codes", "on_qr_done", "on_otp_code"}

    oauth = server.oauth_query
    assert oauth["response_type"] == "code"
    assert oauth["code_challenge_method"] == "S256"

    (initialize,) = server.sent("POST", f"{MITID}/login/mitid/initialize")
    assert form_body(initialize) == {
        "__RequestVerificationToken": VERIFICATION_FIELD,
        "SessionStorageActiveSessionUuid": SESSION_UUID,
        "SessionStorageActiveChallenge": CHALLENGE,
    }
    assert initialize.headers["X-Requested-With"] == "XMLHttpRequest"
    assert initialize.headers["Origin"] == MITID
    assert initialize.headers["Referer"] == f"{MITID}/login/mitid"

    finish = server.sent("POST", f"{MITID}/login/mitid")[-1]
    assert form_body(finish) == {
        "__RequestVerificationToken": VERIFICATION_FIELD,
        "NewCulture": "",
        "MitIDUseConfirmed": "True",
        "MitIDAuthCode": MITID_CODE,
        "MitIDAuthenticationCancelled": "",
        "MitIDCoreClientError": "",
        "SessionStorageActiveSessionUuid": SESSION_UUID,
        "SessionStorageActiveChallenge": CHALLENGE,
    }

    (broker_endpoint,) = server.sent("POST", f"{REALM}/broker/nemlogin3/endpoint")
    assert set(form_body(broker_endpoint)) == {"RelayState", "SAMLResponse"}

    assert not server.sent("GET", "https://app-private.aula.dk")


@pytest.mark.asyncio
async def test_bot_check_raises_security_check_error(script):
    server = FakeLogin(bot_check=True)
    with pytest.raises(SecurityCheckError) as caught:
        await log_in(server)
    message = str(caught.value)
    assert "Danish IP address" in message.splitlines()[0]
    assert "security-check.stil.dk" in message
    assert not server.sent("GET", "https://security-check.stil.dk")


@pytest.mark.asyncio
async def test_several_identities_are_offered_and_the_chosen_one_posted(script):
    server = FakeLogin(
        identities=[
            Identity("Værge Et", "Privat", '{"id":"option-1"}'),
            Identity("Firma Et", "", '{"id":"option-2"}'),
        ]
    )
    offered: list[list[str]] = []

    async def choose(labels: list[str]) -> int:
        offered.append(labels)
        return 1

    await log_in(server, on_identity_selected=choose)

    assert offered == [["Værge Et (Privat)", "Firma Et"]]
    (chosen,) = server.sent("POST", f"{MITID}/loginoption")
    assert str(chosen.url) == f"{MITID}/loginoption?returnUrl=x"
    assert form_body(chosen) == {
        "__RequestVerificationToken": "option-token",
        "ChosenOptionJson": '{"id":"option-2"}',
        "SessionStorageActiveSessionUuid": SESSION_UUID,
        "SessionStorageActiveChallenge": CHALLENGE,
    }
    assert server.sent("GET", f"{MITID}/login/chosen")


@pytest.mark.asyncio
async def test_without_a_callback_the_first_identity_is_taken(script):
    server = FakeLogin(
        identities=[Identity("Værge Et", "Privat", "first"), Identity("Firma Et", "", "second")]
    )
    await log_in(server)
    (chosen,) = server.sent("POST", f"{MITID}/loginoption")
    assert form_body(chosen)["ChosenOptionJson"] == "first"


@pytest.mark.asyncio
async def test_error_page_after_mitid_is_named_in_the_saml_error(script):
    server = FakeLogin(mitid_error="Login mislykkedes.")
    with pytest.raises(SAMLError) as caught:
        await log_in(server)
    assert "/login/error" in str(caught.value)
    assert "Login mislykkedes." in str(caught.value)


@pytest.mark.asyncio
async def test_several_roles_post_the_parent_role(script):
    server = FakeLogin(roles=True)
    await log_in(server)
    (posted,) = server.sent("POST", f"{REALM}/login-actions/post-broker-login")
    assert form_body(posted) == {"state": "broker-state", "selected-aktoer": "KONTAKT"}


@pytest.mark.asyncio
async def test_form_without_roles_is_posted_unchanged_and_without_its_button(script):
    server = FakeLogin()
    await log_in(server)
    (posted,) = server.sent("POST", f"{REALM}/login-actions/post-broker-login")
    assert form_body(posted) == {"state": "broker-state"}
    assert str(posted.url).endswith(
        "?client_data=d&client_id=c&execution=e&session_code=s&tab_id=t"
    )


@pytest.mark.asyncio
async def test_confirmation_page_is_posted_with_confirmed_true(script):
    server = FakeLogin(confirmation=True)
    await log_in(server)
    (confirm,) = server.sent("POST", f"{REALM}/login-actions/confirm")
    assert form_body(confirm) == {"confirmed": "true", "code": "confirm-1"}


@pytest.mark.asyncio
async def test_refused_post_broker_login_quotes_the_page(script):
    server = FakeLogin(refuse_post_broker_login=True)
    with pytest.raises(SAMLError) as caught:
        await log_in(server)
    message = str(caught.value)
    assert "No redirect from post-broker-login" in message
    assert "400" in message
    assert "Ugyldig anmodning." in message


@pytest.mark.asyncio
async def test_private_organisation_raises_with_its_text_and_posts_nothing(script):
    server = FakeLogin(private_organisation=True)
    with pytest.raises(PrivateOrganisationError) as caught:
        await log_in(server)
    message = str(caught.value)
    assert isinstance(caught.value, SAMLError)
    assert "private organisation" in message
    assert '"MitID for private organisation"' in message
    assert "Du er tilknyttet en privat organisation." in message
    assert "private_organisation=True" not in message
    assert "--" not in message
    assert not server.sent("POST", f"{REALM}/login-actions/post-broker-login")


@pytest.mark.asyncio
async def test_private_organisation_refusal_in_alert_text_raises_and_posts_nothing(script):
    server = FakeLogin(private_organisation=True, refusal_class="alert-text")
    with pytest.raises(PrivateOrganisationError) as caught:
        await log_in(server)
    assert "Du er tilknyttet en privat organisation." in str(caught.value)
    assert not server.sent("POST", f"{REALM}/login-actions/post-broker-login")


def test_private_organisation_error_is_exported_from_aula_auth():
    from aula.auth import PrivateOrganisationError as exported

    assert exported is PrivateOrganisationError


@pytest.mark.asyncio
async def test_confirmation_page_with_only_a_next_button_is_submitted(script):
    server = FakeLogin(confirmation_button=True)
    _, result = await log_in(server)
    assert result["tokens"]["access_token"] == "access-1"
    (confirm,) = server.sent("POST", f"{REALM}/login-actions/confirm")
    assert form_body(confirm) == {}


@pytest.mark.asyncio
async def test_private_organisation_login_chooses_the_private_idp(script):
    server = FakeLogin(private_organisation=True)
    _, result = await log_in(server, private_organisation=True)
    assert result["tokens"]["access_token"] == "access-1"
    (choice,) = server.sent("POST", f"{REALM}/login-actions/authenticate")
    assert form_body(choice) == {"selectedIdp": "nemlogin3_privat"}
    assert server.sent("POST", f"{REALM}/broker/nemlogin3_privat/endpoint")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "message"),
    [
        (lambda state: f"https://app-private.aula.dk?code={AULA_CODE}", "state"),
        (lambda state: f"https://app-private.aula.dk?code={AULA_CODE}&state=", "state"),
        (lambda state: f"https://app-private.aula.dk?code={AULA_CODE}&state=other", "state"),
        (lambda state: f"https://app-private.aula.dk?state={state}", "No authorization code"),
    ],
    ids=["state-missing", "state-empty", "state-wrong", "code-missing"],
)
async def test_bad_state_or_missing_code_requests_no_tokens(script, location, message):
    server = FakeLogin(app_redirect=location)
    with pytest.raises(OAuthError, match=message):
        await log_in(server)
    assert not server.sent("POST", TOKEN)


@pytest.mark.asyncio
async def test_redirect_to_a_look_alike_host_raises(script):
    server = FakeLogin(
        app_redirect=lambda state: (
            f"https://app-private.aula.dk.evil.example/?code={AULA_CODE}&state={state}"
        )
    )
    with pytest.raises(OAuthError):
        await log_in(server)
    assert not server.sent("POST", TOKEN)


@pytest.mark.asyncio
async def test_token_request_carries_the_code_verifier(script):
    server = FakeLogin()
    await log_in(server)
    (token_request,) = server.sent("POST", TOKEN)
    body = form_body(token_request)
    assert body["grant_type"] == "authorization_code"
    assert body["code"] == AULA_CODE
    assert body["redirect_uri"] == "https://app-private.aula.dk"
    digest = hashlib.sha256(body["code_verifier"].encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert challenge == server.oauth_query["code_challenge"]
    assert token_request.headers["Accept"] == "application/json"


def answer(value: str):
    async def callback() -> str:
        return value

    return callback


@pytest.mark.asyncio
async def test_token_login_strips_the_digits_and_passes_the_password(script):
    script.offered = {"TOKEN": "Kodeviser"}
    await log_in(
        FakeLogin(),
        auth_method="token",
        on_token_digits=answer(" 123456 "),
        on_password=answer("hemmelig"),
    )
    assert script.token_login == ("123456", "hemmelig")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"on_password": answer("pw")}, "6 digits"),
        ({"on_token_digits": answer("12a456"), "on_password": answer("pw")}, "numbers"),
        ({"on_token_digits": answer("12345"), "on_password": answer("pw")}, "5"),
        ({"on_token_digits": answer("123456")}, "password"),
        ({"on_token_digits": answer("123456"), "on_password": answer("")}, "password"),
    ],
    ids=["no-digits-callback", "not-numeric", "wrong-length", "no-password-callback", "empty"],
)
async def test_token_login_checks_what_the_caller_gives(script, kwargs, message):
    script.offered = {"TOKEN": "Kodeviser"}
    with pytest.raises(MitIDError, match=message):
        await log_in(FakeLogin(), auth_method="token", **kwargs)
    assert script.token_login is None


@pytest.mark.asyncio
async def test_authenticator_not_offered_names_wanted_and_offered(script):
    script.offered = {"TOKEN": "Kodeviser"}
    with pytest.raises(MitIDError) as caught:
        await log_in(FakeLogin())
    assert "APP" in str(caught.value)
    assert "Kodeviser" in str(caught.value)


@pytest.mark.asyncio
async def test_no_authenticators_offered_says_so(script):
    script.offered = {}
    with pytest.raises(MitIDError, match="none"):
        await log_in(FakeLogin(), auth_method="token")


class CallerError(Exception):
    pass


@pytest.mark.asyncio
async def test_identity_callback_error_reaches_the_caller_unchanged(script):
    error = CallerError("closed")

    async def choose(labels: list[str]) -> int:
        raise error

    server = FakeLogin(identities=[Identity("Værge Et", "Privat", "first")])
    with pytest.raises(CallerError) as caught:
        await log_in(server, on_identity_selected=choose)
    assert caught.value is error


@pytest.mark.asyncio
async def test_callback_called_by_browser_client_reaches_the_caller_unchanged(script):
    error = CallerError("display failed")
    script.call_qr_codes = True

    def show(first, second) -> None:
        raise error

    with pytest.raises(CallerError) as caught:
        await log_in(FakeLogin(), on_qr_codes=show)
    assert caught.value is error


@pytest.mark.asyncio
async def test_other_failures_are_wrapped_as_authentication_failed(script):
    error = RuntimeError("boom")
    script.error = error
    with pytest.raises(MitIDAuthError, match="^Authentication failed") as caught:
        await log_in(FakeLogin())
    assert caught.value.__cause__ is error


@pytest.mark.asyncio
async def test_connection_failure_is_a_network_error(script):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
        with pytest.raises(NetworkError, match="^Authentication failed"):
            await MitIDAuthClient("bruger-et", httpx_client=http).authenticate()


@pytest.mark.asyncio
async def test_token_invalid_error_reaches_the_caller_as_the_same_object(script):
    error = TokenInvalidError("wrong digits")
    script.error = error
    with pytest.raises(TokenInvalidError) as caught:
        await log_in(FakeLogin())
    assert caught.value is error


@pytest.mark.asyncio
async def test_cancellation_is_not_wrapped(script):
    script.error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await log_in(FakeLogin())


@pytest.mark.asyncio
async def test_requests_send_the_aula_user_agent_and_leave_the_callers_client_alone(script):
    server = FakeLogin()
    async with httpx.AsyncClient(
        transport=server.transport(),
        follow_redirects=True,
        headers={"X-Caller": "kept"},
        timeout=7,
    ) as http:
        headers_before = dict(http.headers)
        client = MitIDAuthClient("bruger-et", httpx_client=http)
        await client.authenticate()
        http.cookies.set("other", "x", domain="example.dk")

        assert dict(http.headers) == headers_before
        assert http.follow_redirects is True
        assert http.timeout == httpx.Timeout(7)
        own_requests = [r for r in server.requests if "mitid-core-client" not in str(r.url)]
        assert own_requests
        assert {r.headers["User-Agent"] for r in own_requests} == {USER_AGENT}

        cookies = client.cookies
        assert cookies["SimpleSAML"] == "simple-1"
        assert "AUTH_SESSION_ID" not in cookies
        assert "SessionUuid" not in cookies
        assert "other" not in cookies


@pytest.mark.asyncio
async def test_too_many_redirects_stop_the_login(script):
    def loop(request: httpx.Request) -> httpx.Response:
        if request.url.host == "login.aula.dk":
            return redirect(f"{REALM}/protocol/saml-stil?n=0")
        return redirect(f"{REALM}/protocol/saml-stil?n={int(request.url.params['n']) + 1}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(loop)) as http:
        with pytest.raises(SAMLError, match="redirects"):
            await MitIDAuthClient("bruger-et", httpx_client=http).authenticate()


@pytest.mark.asyncio
async def test_empty_username_cannot_log_in():
    server = FakeLogin()
    async with httpx.AsyncClient(transport=server.transport()) as http:
        with pytest.raises(MitIDError):
            await MitIDAuthClient("", httpx_client=http).authenticate()
    assert not server.requests


def test_unknown_auth_method_raises_value_error():
    with pytest.raises(ValueError):
        MitIDAuthClient("bruger-et", auth_method="sms")


def test_nemlogin_imports_nothing_aula_specific():
    tree = ast.parse(Path(nemlogin.__file__).read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            name = "." * node.level + (node.module or "")
            imported.add(importlib.util.resolve_name(name, "aula.auth"))
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    aula_imports = {name for name in imported if name.split(".")[0] == "aula"}
    assert aula_imports
    assert aula_imports <= {
        "aula.auth.browser_client",
        "aula.auth.exceptions",
        "aula.auth._utils",
        "aula.utils.diagnostics",
    }
