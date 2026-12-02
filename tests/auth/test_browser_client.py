"""Tests for aula.auth.browser_client — the MitID kodeviser (TOKEN) flow."""

import asyncio
import json
import logging
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest

from aula.auth import browser_client as browser_client_module
from aula.auth.browser_client import _COMBINATION_ID_TO_NAME, BrowserClient
from aula.auth.exceptions import (
    MitIDError,
    MitIDTimeoutError,
    PasswordInvalidError,
    TokenInvalidError,
)
from aula.const import USER_AGENT

SESSION_ID = "auth-session-1"
TOKEN_SESSION_ID = "token-session-1"
PASSWORD_SESSION_ID = "password-session-1"
FINALIZATION_SESSION_ID = "final-session-1"
AUTHORIZATION_CODE = "authorization-code-xyz"

CORE = "https://www.mitid.dk/mitid-core-client-backend"
TOKEN_AUTH = "https://www.mitid.dk/mitid-code-token-auth/v1/authenticator-sessions"
PASSWORD_AUTH = "https://www.mitid.dk/mitid-password-auth/v1/authenticator-sessions"


def _authenticator(auth_type: str, session_id: str) -> dict:
    return {
        "authenticatorType": auth_type,
        "authenticatorSessionFlowKey": "flow-key",
        "eafeHash": "eafe-hash",
        "authenticatorSessionId": session_id,
    }


def _srp_init(with_pbkdf2: bool = False) -> dict:
    """SRP values the real backend returns; any well-formed hex works here."""
    payload = {"srpSalt": {"value": "a1b2c3d4"}, "randomB": {"value": "4f5e6d7c8b"}}
    if with_pbkdf2:
        payload["pbkdf2Salt"] = {"value": "0f1e2d3c"}
    return payload


class FakeMitID:
    """Minimal MitID backend covering identify -> kodeviser -> password -> finalize."""

    def __init__(
        self,
        *,
        latency: float = 0.0,
        totp_invalid: bool = False,
        password_invalid: bool = False,
        authenticator_after_token: str = "PASSWORD",
        extra_combinations: list[dict] | None = None,
        combinations: list[dict] | None = None,
        default_authenticator: str = "APP",
    ):
        self.latency = latency
        self.totp_invalid = totp_invalid
        self.password_invalid = password_invalid
        self.authenticator_after_token = authenticator_after_token
        self.extra_combinations = extra_combinations or []
        self.combinations = combinations or [
            {"id": "S3", "combinationItems": [{"name": "MitID app"}]},
            {"id": "S1", "combinationItems": [{"name": "MitID kodeviser"}]},
        ]
        self.default_authenticator = default_authenticator
        # Combination ids the client asked for, in order.
        self.selected: list[str] = []

        self.paths: list[str] = []
        self.bodies: dict[str, dict] = {}
        self._token_proved = False
        self._password_proved = False

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.latency:
            await asyncio.sleep(self.latency)

        url = str(request.url)
        self.paths.append(f"{request.method} {request.url.path}")

        if request.method == "GET" and url == f"{CORE}/v1/authentication-sessions/{SESSION_ID}":
            return httpx.Response(
                200,
                json={
                    "brokerSecurityContext": "broker-context",
                    "serviceProviderName": "Aula",
                    "referenceTextHeader": "Log ind",
                    "referenceTextBody": "Aula",
                },
            )

        if request.method == "PUT" and url == f"{CORE}/v1/authentication-sessions/{SESSION_ID}":
            return httpx.Response(200, json={})

        if url == f"{CORE}/v2/authentication-sessions/{SESSION_ID}/next":
            return self._handle_next(request)

        if url == f"{TOKEN_AUTH}/{TOKEN_SESSION_ID}/codetoken-init":
            return httpx.Response(200, json=_srp_init())

        if url == f"{TOKEN_AUTH}/{TOKEN_SESSION_ID}/codetoken-prove":
            self.bodies["codetoken-prove"] = _json_body(request)
            self._token_proved = True
            return httpx.Response(204)

        if url == f"{PASSWORD_AUTH}/{PASSWORD_SESSION_ID}/init":
            return httpx.Response(200, json=_srp_init(with_pbkdf2=True))

        if url == f"{PASSWORD_AUTH}/{PASSWORD_SESSION_ID}/password-prove":
            self.bodies["password-prove"] = _json_body(request)
            self._password_proved = True
            return httpx.Response(204)

        if url == f"{CORE}/v1/authentication-sessions/{FINALIZATION_SESSION_ID}/finalization":
            return httpx.Response(200, json={"authorizationCode": AUTHORIZATION_CODE})

        raise AssertionError(f"unexpected request: {request.method} {url}")

    def _handle_next(self, request: httpx.Request) -> httpx.Response:
        combination_id = _json_body(request)["combinationId"]

        # Selecting an authenticator explicitly. MitID answers with whatever the
        # requested combination maps to, so unoffered ids never get this far.
        if combination_id:
            self.selected.append(combination_id)
            if combination_id not in [combo["id"] for combo in self._all_combinations()]:
                return httpx.Response(400, json={"errorCode": "control.no_such_combination"})
            name = _COMBINATION_ID_TO_NAME[combination_id]
            session_id = TOKEN_SESSION_ID if name == "TOKEN" else "app-session-2"
            return httpx.Response(
                200,
                json={"errors": [], "nextAuthenticator": _authenticator(name, session_id)},
            )

        # Advancing after the password proof: hand back the finalization session.
        if self._password_proved:
            if self.password_invalid:
                return httpx.Response(
                    200,
                    json={"errors": [{"errorCode": "PASSWORD_INVALID", "message": "wrong"}]},
                )
            return httpx.Response(
                200, json={"errors": [], "nextSessionId": FINALIZATION_SESSION_ID}
            )

        # Advancing after the kodeviser proof: the backend asks for the password.
        if self._token_proved:
            if self.totp_invalid:
                return httpx.Response(
                    200, json={"errors": [{"errorCode": "TOTP_INVALID", "message": "wrong"}]}
                )
            return httpx.Response(
                200,
                json={
                    "errors": [],
                    "nextAuthenticator": _authenticator(
                        self.authenticator_after_token, PASSWORD_SESSION_ID
                    ),
                },
            )

        # The identify step: MitID hands back a default authenticator.
        return httpx.Response(
            200,
            json={
                "errors": [],
                "nextAuthenticator": _authenticator(self.default_authenticator, "app-session-1"),
                "combinations": self._all_combinations(),
            },
        )

    def _all_combinations(self) -> list[dict]:
        return [*self.combinations, *self.extra_combinations]


def _json_body(request: httpx.Request) -> dict:
    return json.loads(request.content)


async def _identified_client(server: FakeMitID) -> tuple[BrowserClient, dict[str, str]]:
    """Run initialize + identify, leaving the client ready to authenticate."""
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    client = BrowserClient("client-hash", SESSION_ID, http_client)
    await client.initialize()
    authenticators = await client.identify_as_user_and_get_available_authenticators("tester")
    return client, authenticators


class TestKodeviserFlow:
    @pytest.mark.asyncio
    async def test_returns_authorization_code(self):
        server = FakeMitID()
        client, _ = await _identified_client(server)

        await client.authenticate_with_token_and_password("123456", "hunter2")
        code = await client.finalize_authentication_and_get_authorization_code()

        assert code == AUTHORIZATION_CODE

    @pytest.mark.asyncio
    async def test_walks_the_two_phase_handshake_in_order(self):
        """Kodeviser proof must precede the password phase; MitID rejects any other order."""
        server = FakeMitID()
        client, _ = await _identified_client(server)

        await client.authenticate_with_token_and_password("123456", "hunter2")
        await client.finalize_authentication_and_get_authorization_code()

        proof_steps = [p for p in server.paths if p.endswith(("prove", "finalization"))]
        assert proof_steps == [
            f"POST /mitid-code-token-auth/v1/authenticator-sessions/{TOKEN_SESSION_ID}"
            "/codetoken-prove",
            f"POST /mitid-password-auth/v1/authenticator-sessions/{PASSWORD_SESSION_ID}"
            "/password-prove",
            f"PUT /mitid-core-client-backend/v1/authentication-sessions"
            f"/{FINALIZATION_SESSION_ID}/finalization",
        ]

    @pytest.mark.asyncio
    async def test_identify_reports_kodeviser_as_available(self):
        server = FakeMitID()
        _, authenticators = await _identified_client(server)

        assert authenticators == {"APP": "MitID app", "TOKEN": "MitID kodeviser"}

    @pytest.mark.asyncio
    async def test_each_proof_carries_m1_and_flow_value_proof(self):
        server = FakeMitID()
        client, _ = await _identified_client(server)

        await client.authenticate_with_token_and_password("123456", "hunter2")

        for step in ("codetoken-prove", "password-prove"):
            body = server.bodies[step]
            assert body["m1"]["value"]
            assert body["flowValueProof"]["value"]

    @pytest.mark.asyncio
    async def test_rejected_token_code_raises_token_invalid(self):
        server = FakeMitID(totp_invalid=True)
        client, _ = await _identified_client(server)

        with pytest.raises(TokenInvalidError):
            await client.authenticate_with_token_and_password("000000", "hunter2")

    @pytest.mark.asyncio
    async def test_rejected_password_raises_password_invalid(self):
        server = FakeMitID(password_invalid=True)
        client, _ = await _identified_client(server)

        with pytest.raises(PasswordInvalidError):
            await client.authenticate_with_token_and_password("123456", "wrong")

    @pytest.mark.asyncio
    async def test_unexpected_authenticator_after_token_is_rejected(self):
        """A backend that asks for something other than the password is not a flow we can drive."""
        server = FakeMitID(authenticator_after_token="CHIP")
        client, _ = await _identified_client(server)

        with pytest.raises(MitIDError, match="Expected PASSWORD"):
            await client.authenticate_with_token_and_password("123456", "hunter2")

    @pytest.mark.asyncio
    async def test_unsupported_combinations_are_logged_not_dropped_silently(self, caplog):
        """Chip and audio readers show up here; users need to know why they're unusable."""
        server = FakeMitID(
            extra_combinations=[{"id": "S9", "combinationItems": [{"name": "MitID chip"}]}]
        )

        with caplog.at_level(logging.WARNING, logger="aula.auth.browser_client"):
            _, authenticators = await _identified_client(server)

        assert "S9" not in authenticators
        assert "S9" in caplog.text


APP = {"id": "S3", "combinationItems": [{"name": "MitID app"}]}
APP_CHIP = {"id": "S4", "combinationItems": [{"name": "MitID app + chip"}]}
APP_LOW = {"id": "L2", "combinationItems": [{"name": "MitID app"}]}
KODEVISER = {"id": "S1", "combinationItems": [{"name": "MitID kodeviser"}]}


class TestAuthenticatorSelection:
    """MitID serves the same authenticator under different combination ids per account,
    so the id the server listed during identify is the one to post back."""

    @pytest.mark.asyncio
    async def test_selects_the_id_the_account_was_offered(self):
        """This account carries the app as S4; posting a hardcoded S3 would fail."""
        server = FakeMitID(combinations=[APP_CHIP, KODEVISER], default_authenticator="TOKEN")
        client, _ = await _identified_client(server)

        await client._select_authenticator("APP")

        assert server.selected == ["S4"]
        assert client._authenticator_type == "APP"

    @pytest.mark.asyncio
    async def test_prefers_the_plain_app_over_the_chip_variant(self):
        """S4 needs a physical chip, so it must not win when a plain app is offered."""
        server = FakeMitID(
            combinations=[APP_CHIP, APP, APP_LOW, KODEVISER], default_authenticator="TOKEN"
        )
        client, _ = await _identified_client(server)

        await client._select_authenticator("APP")

        assert server.selected == ["S3"]

    @pytest.mark.asyncio
    async def test_falls_back_to_the_low_assurance_app(self):
        server = FakeMitID(combinations=[APP_LOW, KODEVISER], default_authenticator="TOKEN")
        client, _ = await _identified_client(server)

        await client._select_authenticator("APP")

        assert server.selected == ["L2"]

    @pytest.mark.asyncio
    async def test_unknown_ids_do_not_disturb_selection(self):
        """An id we have no name for (S2 and friends) is skipped, not treated as the app."""
        server = FakeMitID(
            combinations=[{"id": "S2", "combinationItems": [{"name": "?"}]}, APP_CHIP, KODEVISER],
            default_authenticator="TOKEN",
        )
        client, _ = await _identified_client(server)

        await client._select_authenticator("APP")

        assert server.selected == ["S4"]

    @pytest.mark.asyncio
    async def test_kodeviser_selection_is_unchanged(self):
        server = FakeMitID()
        client, _ = await _identified_client(server)

        await client._select_authenticator("TOKEN")

        assert server.selected == ["S1"]

    @pytest.mark.asyncio
    async def test_refuses_an_authenticator_the_account_does_not_have(self):
        """Better a named error than an HTTP failure on a combination MitID never listed."""
        server = FakeMitID(combinations=[KODEVISER], default_authenticator="TOKEN")
        client, _ = await _identified_client(server)

        with pytest.raises(MitIDError, match="APP authentication is not available"):
            await client._select_authenticator("APP")

        assert server.selected == []

    @pytest.mark.asyncio
    async def test_rejects_a_name_no_authenticator_maps_to(self):
        server = FakeMitID()
        client, _ = await _identified_client(server)

        with pytest.raises(MitIDError, match="No such authenticator name"):
            await client._select_authenticator("FACE_ID")

    @pytest.mark.asyncio
    async def test_falls_back_to_the_static_table_without_identify(self):
        """Selecting without identifying first has no offered ids to go on."""
        server = FakeMitID()
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(server))
        client = BrowserClient("client-hash", SESSION_ID, http_client)

        await client._select_authenticator("APP")

        assert server.selected == ["S3"]


class TestFrontEndProcessingTime:
    """MitID is told how long the client spent on crypto; network time is not that."""

    @pytest.mark.asyncio
    async def test_excludes_network_latency(self):
        latency = 0.2
        server = FakeMitID(latency=latency)
        client, _ = await _identified_client(server)

        await client.authenticate_with_token_and_password("123456", "hunter2")

        # Two round trips (authenticator select + codetoken-init) precede this proof,
        # so a timer spanning them would report at least 2 * latency.
        assert server.bodies["codetoken-prove"]["frontEndProcessingTime"] < latency * 2 * 1000

    @pytest.mark.asyncio
    async def test_still_measures_real_compute(self):
        """PBKDF2 at 20k iterations is the bulk of it; reporting zero would be a lie."""
        server = FakeMitID()
        client, _ = await _identified_client(server)

        await client.authenticate_with_token_and_password("123456", "hunter2")

        assert server.bodies["password-prove"]["frontEndProcessingTime"] > 0


class TestSharedClient:
    @pytest.mark.asyncio
    async def test_requests_send_aula_user_agent_and_leave_client_headers(self):
        server = FakeMitID()
        seen: list[str] = []

        def endpoint(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers["User-Agent"])
            return server(request)

        transport = httpx.MockTransport(endpoint)
        http_client = httpx.AsyncClient(transport=transport, headers={"User-Agent": "shared/1.0"})
        client = BrowserClient("client-hash", SESSION_ID, http_client)

        await client.initialize()
        await client.identify_as_user_and_get_available_authenticators("tester")
        await client.authenticate_with_token_and_password("123456", "hunter2")

        assert seen
        assert set(seen) == {USER_AGENT}
        assert http_client.headers["User-Agent"] == "shared/1.0"


class TestCorrelationId:
    """The MitID web client tags every call of one login with the same id."""

    @pytest.mark.asyncio
    async def test_every_call_of_a_login_carries_one_uuid(self):
        server = FakeMitID()
        seen: list[str | None] = []

        def endpoint(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("x-correlation-id"))
            return server(request)

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(endpoint))
        client = BrowserClient("client-hash", SESSION_ID, http_client)

        await client.initialize()
        await client.identify_as_user_and_get_available_authenticators("tester")
        await client.authenticate_with_token_and_password("123456", "hunter2")
        await client.finalize_authentication_and_get_authorization_code()

        assert len(set(seen)) == 1
        assert uuid.UUID(seen[0]).version == 4

    @pytest.mark.asyncio
    async def test_each_login_gets_its_own_id(self):
        seen: list[str] = []

        def endpoint(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers["x-correlation-id"])
            return httpx.Response(200, json=_confirmed())

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(endpoint))
        for _ in range(2):
            client = BrowserClient("client-hash", SESSION_ID, http_client)
            await client._poll_for_app_confirmation(POLL_URL, "ticket")

        assert seen[0] != seen[1]


class TestReferenceText:
    @pytest.mark.asyncio
    async def test_reference_text_is_logged_so_the_user_can_match_the_app(self, caplog):
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(FakeMitID()))
        client = BrowserClient("client-hash", SESSION_ID, http_client)

        with caplog.at_level(logging.INFO, logger=browser_client_module.__name__):
            await client.initialize()

        assert "Log ind" in caplog.text
        assert "Aula" in client.status_message
        assert "Log ind" in client.status_message


POLL_URL = "https://www.mitid.dk/mitid-code-app-auth/v1/authenticator-sessions/web/poll"


def _tqr(binding: str = "0123456789abcdef", update_count: int = 1) -> dict:
    return {
        "status": "channel_validation_tqr",
        "channelBindingValue": binding,
        "updateCount": update_count,
    }


def _verified() -> dict:
    return {"status": "channel_verified"}


def _otp(code: str = "A1B2") -> dict:
    return {"status": "channel_validation_otp", "channelBindingValue": code}


def _confirmed() -> dict:
    return {
        "status": "OK",
        "confirmation": True,
        "payload": {"response": "cmVzcG9uc2U=", "responseSignature": "c2lnbmF0dXJl"},
    }


class FakePoll:
    """MitID's app poll endpoint, answering a scripted sequence of statuses."""

    def __init__(self, responses: list[dict]):
        self._responses = list(responses)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        return httpx.Response(200, json=payload)


def _polling_client(responses: list[dict], **callbacks) -> BrowserClient:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(FakePoll(responses)))
    return BrowserClient("client-hash", SESSION_ID, http_client, **callbacks)


@pytest.fixture
def _no_poll_waiting(monkeypatch):
    monkeypatch.setattr(browser_client_module, "_POLL_SECONDS", 0)


class RecordingPoll(FakePoll):
    """FakePoll that also keeps the body of every poll request."""

    def __init__(self, responses: list[dict]):
        super().__init__(responses)
        self.bodies: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(_json_body(request))
        return await super().__call__(request)


class TestLongPoll:
    """MitID holds each poll open until the state moves past the updateCount sent."""

    @pytest.mark.asyncio
    async def test_sends_zero_first_then_the_count_of_the_last_answer(self, _no_poll_waiting):
        poll = RecordingPoll(
            [
                _tqr(update_count=1),
                {"status": "channel_verified", "updateCount": 2},
                {**_confirmed(), "updateCount": 3},
            ]
        )
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(poll))
        client = BrowserClient("client-hash", SESSION_ID, http_client)

        await client._poll_for_app_confirmation(POLL_URL, "ticket")

        assert poll.bodies == [
            {"ticket": "ticket", "updateCount": 0},
            {"ticket": "ticket", "updateCount": 1},
            {"ticket": "ticket", "updateCount": 2},
        ]

    @pytest.mark.asyncio
    async def test_polls_again_at_once_when_the_state_moved(self, monkeypatch):
        sleep = AsyncMock()
        monkeypatch.setattr(browser_client_module.asyncio, "sleep", sleep)
        client = _polling_client(
            [
                _tqr(update_count=1),
                {"status": "channel_verified", "updateCount": 2},
                {**_confirmed(), "updateCount": 3},
            ]
        )

        await client._poll_for_app_confirmation(POLL_URL, "ticket")

        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_backs_off_when_an_answer_brings_nothing_new(self, monkeypatch):
        """A held poll that expires answers timeout; re-polling at once would spin."""
        sleep = AsyncMock()
        monkeypatch.setattr(browser_client_module.asyncio, "sleep", sleep)
        client = _polling_client(
            [{"status": "timeout"}, {"status": "timeout", "updateCount": 0}, _confirmed()]
        )

        await client._poll_for_app_confirmation(POLL_URL, "ticket")

        assert sleep.await_count == 2

    @pytest.mark.asyncio
    async def test_a_held_poll_outlasts_the_shared_clients_read_timeout(self, _no_poll_waiting):
        read_timeouts: list[float | None] = []

        def endpoint(request: httpx.Request) -> httpx.Response:
            read_timeouts.append(request.extensions["timeout"]["read"])
            return httpx.Response(200, json=_confirmed())

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(endpoint), timeout=5.0)
        client = BrowserClient("client-hash", SESSION_ID, http_client)

        await client._poll_for_app_confirmation(POLL_URL, "ticket")

        assert read_timeouts[0] > 30


class TestAppQrCodes:
    """MitID repeats the codes on every poll, but they only change now and then."""

    @pytest.mark.asyncio
    async def test_notifies_once_while_the_codes_are_unchanged(self, _no_poll_waiting):
        """Repeating the same codes makes consumers redraw art the user is already scanning."""
        shown = []
        client = _polling_client(
            [_tqr(), _tqr(), _tqr(), _confirmed()],
            on_qr_codes=lambda qr1, qr2: shown.append((qr1, qr2)),
        )

        await client._poll_for_app_confirmation(POLL_URL, "ticket")

        assert len(shown) == 1

    @pytest.mark.asyncio
    async def test_notifies_again_when_the_codes_rotate(self, _no_poll_waiting):
        """Only the current codes can be scanned, so a rotation has to reach the user."""
        shown = []
        client = _polling_client(
            [_tqr(update_count=1), _tqr(update_count=1), _tqr(update_count=2), _confirmed()],
            on_qr_codes=lambda qr1, qr2: shown.append((qr1, qr2)),
        )

        await client._poll_for_app_confirmation(POLL_URL, "ticket")

        assert len(shown) == 2

    @pytest.mark.asyncio
    async def test_signals_the_codes_are_spent_once_the_app_has_read_them(self, _no_poll_waiting):
        """The codes stop working the moment the app has them, so they have to come down."""
        events = []
        client = _polling_client(
            [_tqr(), _verified(), _confirmed()],
            on_qr_codes=lambda qr1, qr2: events.append("shown"),
            on_qr_done=lambda: events.append("done"),
        )

        await client._poll_for_app_confirmation(POLL_URL, "ticket")

        assert events == ["shown", "done"]

    @pytest.mark.asyncio
    async def test_stays_quiet_when_no_codes_were_shown(self, _no_poll_waiting):
        """App users who type the code instead of scanning never see a QR code."""
        events = []
        client = _polling_client(
            [_otp(), _verified(), _confirmed()],
            on_qr_done=lambda: events.append("done"),
        )

        await client._poll_for_app_confirmation(POLL_URL, "ticket")

        assert events == []


class TestPollDeadline:
    @pytest.mark.asyncio
    async def test_raises_when_the_server_answers_timeout_forever(
        self, _no_poll_waiting, monkeypatch
    ):
        monkeypatch.setattr(browser_client_module, "_POLL_DEADLINE_SECONDS", 0.05)
        client = _polling_client([{"status": "timeout"}])

        with pytest.raises(MitIDTimeoutError, match="not received within"):
            await client._poll_for_app_confirmation(POLL_URL, "ticket")

    @pytest.mark.asyncio
    async def test_non_json_error_page_raises_mitid_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="<html>Bad gateway</html>")

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = BrowserClient("client-hash", SESSION_ID, http_client)

        with pytest.raises(MitIDError, match="HTTP 500"):
            await client._poll_for_app_confirmation(POLL_URL, "ticket")

    @pytest.mark.asyncio
    async def test_non_json_success_page_raises_mitid_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>Maintenance</html>")

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = BrowserClient("client-hash", SESSION_ID, http_client)

        with pytest.raises(MitIDError, match="not JSON"):
            await client._poll_for_app_confirmation(POLL_URL, "ticket")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rejection", "unexpected", "transport", "cancelled"])
async def test_app_login_failure_retires_qr_and_allows_same_payload_again(
    failure, _no_poll_waiting
):
    shown = []
    done = []
    waiting = asyncio.Event()
    polls = 0
    network_error = httpx.ConnectError("offline transport failure")

    async def endpoint(request):
        nonlocal polls
        if request.url.path.endswith("/next"):
            return httpx.Response(
                200, json={"errors": [], "nextAuthenticator": _authenticator("APP", "app-session")}
            )
        if request.url.path.endswith("/init-auth"):
            polls = 0
            return httpx.Response(200, json={"pollUrl": POLL_URL, "ticket": "ticket"})
        polls += 1
        if polls == 1:
            return httpx.Response(200, json=_tqr())
        if failure == "rejection":
            return httpx.Response(403, json={})
        if failure == "unexpected":
            return httpx.Response(200, json={"status": "rejected"})
        if failure == "transport":
            raise network_error
        waiting.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
        client = BrowserClient(
            "client-hash",
            SESSION_ID,
            http,
            on_qr_codes=lambda *codes: shown.append(codes),
            on_qr_done=lambda: done.append("done"),
        )
        for attempt in range(2):
            task = asyncio.create_task(client.authenticate_with_app())
            if failure == "cancelled":
                await waiting.wait()
                waiting.clear()
                task.cancel()
                expected = asyncio.CancelledError
            else:
                expected = httpx.ConnectError if failure == "transport" else MitIDError
            with pytest.raises(expected) as exc:
                await task
            if failure == "transport":
                assert exc.value is network_error
            assert client.get_current_qr_codes() is None
            assert client._qr_state is None
            assert len(shown) == attempt + 1
            assert done == []


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True])
async def test_successful_app_login_announces_scan_once(verified, _no_poll_waiting):
    responses = [_tqr(), *([_verified()] if verified else []), _confirmed()]
    events = []

    async def endpoint(request):
        if request.url.path.endswith("/next"):
            return httpx.Response(
                200, json={"errors": [], "nextAuthenticator": _authenticator("APP", "app-session")}
            )
        if request.url.path.endswith("/init-auth"):
            return httpx.Response(200, json={"pollUrl": POLL_URL, "ticket": "ticket"})
        return httpx.Response(200, json=responses.pop(0))

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
        client = BrowserClient(
            "client-hash",
            SESSION_ID,
            http,
            on_qr_codes=lambda *codes: events.append("shown"),
            on_qr_done=lambda: events.append("done"),
        )
        client._perform_srp_handshake = AsyncMock()
        await client.authenticate_with_app()
        assert events == ["shown", "done"]
        assert client.get_current_qr_codes() is None
        client._perform_srp_handshake.assert_awaited_once()
