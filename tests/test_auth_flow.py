"""Tests for aula.auth_flow — authenticate, create_client, authenticate_and_create_client."""

import copy
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from aula.auth.exceptions import (
    NetworkError,
    OAuthError,
    PrivateOrganisationError,
    RateLimitedError,
    TokenServerUnavailableError,
)
from aula.auth_flow import (
    _refresh_token_via_oidc,
    authenticate,
    authenticate_and_create_client,
    create_client,
)
from aula.const import API_URL, API_VERSION, CSRF_TOKEN_COOKIE, OAUTH_TOKEN_PATH
from aula.http import (
    AulaAuthenticationError,
    AulaConnectionError,
    AulaLoginRequiredError,
    AulaRateLimitError,
    AulaRefreshTokenConflictError,
    AulaRejectedError,
    AulaServerError,
    HttpResponse,
)
from tests.fakes import FakeHttpClient

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _profile_context_response() -> HttpResponse:
    return HttpResponse(status_code=200, data={"data": {"institutions": []}})


def _profile_response() -> HttpResponse:
    """Minimal valid response for get_profile / init calls."""
    return HttpResponse(
        status_code=200,
        data={
            "data": {
                "profiles": [
                    {
                        "profileId": 1,
                        "displayName": "Test",
                        "children": [],
                        "institutionProfiles": [],
                    }
                ]
            }
        },
    )


def _mock_http_client() -> AsyncMock:
    """Create a mock HttpClient that returns valid profile responses."""
    client = AsyncMock()
    client.request = AsyncMock(return_value=_profile_response())
    client.get_cookie = MagicMock(return_value="csrf-tok")
    client.close = AsyncMock()
    return client


def _mock_auth_client_factory():
    """Create a mock MitIDAuthClient with sane defaults."""
    auth = AsyncMock()
    auth.tokens = {"access_token": "fresh-tok"}
    auth.access_token = "fresh-tok"
    auth.cookies = {"PHPSESSID": "sess1", CSRF_TOKEN_COOKIE: "csrf1"}
    auth.authenticate = AsyncMock()
    auth.refresh_access_token = AsyncMock()
    auth.close = AsyncMock()
    auth.__aenter__ = AsyncMock(return_value=auth)
    auth.__aexit__ = AsyncMock(return_value=False)
    return auth


def _token_server(handler):
    """Route the httpx client that refresh_tokens makes for itself to ``handler``."""
    real_async_client = httpx.AsyncClient
    return patch(
        "aula.auth.mitid_client.httpx.AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(handler), **kwargs),
    )


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("[Errno -3] Try again", request=request)


def _maintenance_redirect(request: httpx.Request) -> httpx.Response:
    return httpx.Response(302, headers={"Location": "https://login.aula.dk/"})


# ---------------------------------------------------------------------------
# create_client
# ---------------------------------------------------------------------------


class TestCreateClient:
    """Tests for the create_client factory function."""

    @pytest.mark.asyncio
    async def test_happy_path(self):
        """Valid token_data returns a configured AulaApiClient with token cleared after init."""
        http = _mock_http_client()
        token_data = {
            "tokens": {"access_token": "tok123"},
            "cookies": {CSRF_TOKEN_COOKIE: "csrf-tok"},
        }
        client = await create_client(token_data, http_client=http)
        # access_token is cleared after init()
        assert client._access_token is None
        assert client._csrf_token == "csrf-tok"

    @pytest.mark.asyncio
    async def test_missing_access_token_raises(self):
        """Raises ValueError when access_token is missing."""
        with pytest.raises(ValueError, match="No access_token"):
            await create_client({"tokens": {}})

    @pytest.mark.asyncio
    async def test_empty_token_data_raises(self):
        """Raises ValueError when token_data has no tokens key."""
        with pytest.raises(ValueError, match="No access_token"):
            await create_client({})

    @pytest.mark.asyncio
    async def test_creates_httpx_client_when_none(self):
        """When http_client is None, an HttpxHttpClient is created from cookies."""
        token_data = {
            "tokens": {"access_token": "tok123"},
            "cookies": {"PHPSESSID": "sess1"},
        }
        with patch("aula.auth_flow.HttpxHttpClient") as MockHttpx:
            mock_instance = _mock_http_client()
            MockHttpx.return_value = mock_instance
            client = await create_client(token_data)
            MockHttpx.assert_called_once_with(cookies={"PHPSESSID": "sess1"})
            # access_token cleared after init
            assert client._access_token is None

    @pytest.mark.asyncio
    async def test_automatic_refresh_persists_and_reuses_rotated_credentials(self):
        """Reactive refresh saves the full blob and reuses token rotation."""
        http = _mock_http_client()
        token_data = {
            "timestamp": 1.0,
            "created_at": "old-created-at",
            "username": "user",
            "tokens": {
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "scope": "openid",
            },
            "cookies": {"PHPSESSID": "session-1"},
        }
        original_token_data = copy.deepcopy(token_data)
        token_storage = AsyncMock()

        client = await create_client(
            token_data,
            http_client=http,
            token_storage=token_storage,
        )
        http.request = AsyncMock(
            side_effect=[
                HttpResponse(status_code=401),
                _profile_response(),
                _profile_response(),
                _profile_response(),
                _profile_context_response(),
                HttpResponse(status_code=401),
                _profile_response(),
                _profile_response(),
                _profile_response(),
                _profile_context_response(),
            ]
        )

        with (
            patch(
                "aula.auth_flow._refresh_token_via_oidc",
                new_callable=AsyncMock,
                side_effect=[
                    {
                        "access_token": "access-2",
                        "refresh_token": "refresh-2",
                        "expires_at": 2_000.0,
                    },
                    {"access_token": "access-3", "expires_at": 3_000.0},
                ],
            ) as refresh_via_oidc,
            patch("aula.auth_flow.time.time", side_effect=[100.0, 200.0]),
            patch(
                "aula.auth_flow.time.strftime",
                side_effect=["created-after-first", "created-after-second"],
            ),
        ):
            first_profile = await client.get_profile()

            assert first_profile.display_name == "Test"
            refresh_via_oidc.assert_awaited_once_with("refresh-1")
            token_storage.save.assert_awaited_once()
            saved = token_storage.save.await_args.args[0]
            assert saved == {
                "timestamp": 100.0,
                "created_at": "created-after-first",
                "username": "user",
                "tokens": {
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "scope": "openid",
                    "expires_at": 2_000.0,
                },
                "cookies": {"PHPSESSID": "session-1"},
            }

            second_profile = await client.get_profile()

        assert second_profile.display_name == "Test"
        assert [awaited.args for awaited in refresh_via_oidc.await_args_list] == [
            ("refresh-1",),
            ("refresh-2",),
        ]
        assert saved["tokens"] == {
            "access_token": "access-3",
            "refresh_token": "refresh-2",
            "scope": "openid",
            "expires_at": 3_000.0,
        }
        assert saved["timestamp"] == 200.0
        assert saved["created_at"] == "created-after-second"
        assert token_storage.save.await_count == 2
        assert token_storage.save.await_args.args[0] is saved
        assert token_data == original_token_data

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("token_server", "raised"),
        [
            (lambda request: httpx.Response(503), AulaServerError),
            (_maintenance_redirect, AulaServerError),
            (_unreachable, AulaConnectionError),
            (lambda request: httpx.Response(429), AulaRateLimitError),
            (lambda request: httpx.Response(408), AulaServerError),
        ],
    )
    async def test_token_server_outage_is_not_reported_as_rejected_login(
        self, token_server, raised
    ):
        http = _mock_http_client()
        token_data = {
            "tokens": {"access_token": "access-1", "refresh_token": "refresh-1"},
            "cookies": {},
        }
        token_storage = AsyncMock()
        client = await create_client(token_data, http_client=http, token_storage=token_storage)
        http.request = AsyncMock(return_value=HttpResponse(status_code=401))

        with _token_server(token_server), pytest.raises(raised):
            await client.get_profile()

        token_storage.save.assert_not_awaited()
        assert token_data["tokens"]["refresh_token"] == "refresh-1"

    @pytest.mark.asyncio
    async def test_rejected_automatic_refresh_requires_login(self):
        http = _mock_http_client()
        token_data = {
            "tokens": {"access_token": "access-1", "refresh_token": "refresh-1"},
            "cookies": {},
        }
        token_storage = AsyncMock()
        client = await create_client(token_data, http_client=http, token_storage=token_storage)
        http.request = AsyncMock(return_value=HttpResponse(status_code=401))

        with (
            _token_server(lambda request: httpx.Response(400, json={"error": "invalid_grant"})),
            pytest.raises(AulaLoginRequiredError) as raised,
        ):
            await client.get_profile()

        assert type(raised.value.__cause__) is AulaAuthenticationError
        assert raised.value.__cause__.status_code == 401
        token_storage.save.assert_not_awaited()

    STORED_COOKIES = {"PHPSESSID": "session0001", CSRF_TOKEN_COOKIE: "csrf-token"}
    REFUSED = HttpResponse(200, {"status": {"code": 10}})
    OK = HttpResponse(
        200, {"status": {"code": 0}, "data": {"threads": [{"id": "1000001", "subject": "Emne"}]}}
    )

    async def _refreshed_client(self, http: FakeHttpClient, *answers: HttpResponse):
        api = f"{API_URL}{API_VERSION}"
        http.route(f"{api}?method=profiles.getProfilesByLogin", _profile_response())
        http.route(f"{api}?method=profiles.getProfileContext", _profile_context_response())
        http.route(f"{api}?method=messaging.getThreads", HttpResponse(401), *answers)
        http.cookies = dict(self.STORED_COOKIES)
        token_data = {
            "tokens": {"access_token": "access-1", "refresh_token": "refresh-1"},
            "cookies": self.STORED_COOKIES,
        }
        client = await create_client(token_data, http_client=http)
        http.cookies["SessionCookie"] = "received-after-login"
        return client, f"{api}?method=messaging.getThreads"

    @pytest.mark.asyncio
    async def test_refused_refreshed_client_starts_a_new_session_from_the_stored_cookies(self):
        http = FakeHttpClient()
        client, url = await self._refreshed_client(http, self.REFUSED, self.OK)

        with patch(
            "aula.auth_flow._refresh_token_via_oidc",
            new_callable=AsyncMock,
            return_value={"access_token": "access-2"},
        ):
            threads = await client.get_message_threads()

        assert [thread.thread_id for thread in threads] == ["1000001"]
        assert len(http.requests_to(url)) == 3
        assert http.cookies == self.STORED_COOKIES

    @pytest.mark.asyncio
    async def test_refused_new_session_raises(self):
        http = FakeHttpClient()
        client, url = await self._refreshed_client(http, self.REFUSED)

        with (
            patch(
                "aula.auth_flow._refresh_token_via_oidc",
                new_callable=AsyncMock,
                return_value={"access_token": "access-2"},
            ),
            pytest.raises(AulaRejectedError),
        ):
            await client.get_message_threads()

        assert len(http.requests_to(url)) == 3


class TestRefreshTokenViaOidc:
    @pytest.mark.asyncio
    async def test_rejected_refresh_token_requires_login(self):
        with (
            _token_server(lambda request: httpx.Response(400, json={"error": "invalid_grant"})),
            pytest.raises(AulaLoginRequiredError) as raised,
        ):
            await _refresh_token_via_oidc("refresh-1")
        assert raised.value.status_code == 401
        assert "Token refresh failed: HTTP 400" in str(raised.value)
        assert isinstance(raised.value.__cause__, OAuthError)

    @pytest.mark.asyncio
    async def test_answer_without_access_token_requires_login(self):
        with (
            _token_server(lambda request: httpx.Response(200, json={"token_type": "Bearer"})),
            pytest.raises(AulaLoginRequiredError),
        ):
            await _refresh_token_via_oidc("refresh-1")

    @pytest.mark.asyncio
    async def test_returns_the_tokens_from_refresh_tokens(self):
        new_tokens = {"access_token": "access-2", "refresh_token": "refresh-2"}
        with patch("aula.auth_flow.refresh_tokens", AsyncMock(return_value=new_tokens)) as refresh:
            assert await _refresh_token_via_oidc("refresh-1") is new_tokens
        refresh.assert_awaited_once_with("refresh-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("raised_by_refresh_tokens", "raised", "status_code"),
        [
            (TokenServerUnavailableError(503), AulaServerError, 503),
            (TokenServerUnavailableError(302), AulaServerError, 302),
            (RateLimitedError("slow down"), AulaRateLimitError, 429),
            (NetworkError("Could not reach the token server: ReadTimeout"), AulaConnectionError, 0),
            (OAuthError("Token refresh failed: HTTP 400"), AulaLoginRequiredError, 401),
        ],
        ids=["unavailable", "redirect", "rate-limited", "network", "refused"],
    )
    async def test_maps_refresh_tokens_errors_and_sends_nothing_itself(
        self, raised_by_refresh_tokens, raised, status_code
    ):
        def no_client_of_its_own(**kwargs):
            raise AssertionError("_refresh_token_via_oidc made an httpx client")

        with (
            patch("httpx.AsyncClient", no_client_of_its_own),
            patch(
                "aula.auth_flow.refresh_tokens",
                AsyncMock(side_effect=raised_by_refresh_tokens),
            ),
            pytest.raises(raised) as caught,
        ):
            await _refresh_token_via_oidc("refresh-1")
        assert type(caught.value) is raised
        assert caught.value.status_code == status_code
        assert caught.value.__cause__ is raised_by_refresh_tokens

    @pytest.mark.asyncio
    async def test_server_error_raises(self):
        with (
            _token_server(lambda request: httpx.Response(502)),
            pytest.raises(AulaServerError) as raised,
        ):
            await _refresh_token_via_oidc("refresh-1")
        assert raised.value.status_code == 502

    @pytest.mark.asyncio
    async def test_redirect_raises(self):
        with _token_server(_maintenance_redirect), pytest.raises(AulaServerError) as raised:
            await _refresh_token_via_oidc("refresh-1")
        assert raised.value.status_code == 302

    @pytest.mark.asyncio
    async def test_unreachable_server_raises(self):
        with _token_server(_unreachable), pytest.raises(AulaConnectionError):
            await _refresh_token_via_oidc("refresh-1")


def _stored(refresh_token: str) -> dict:
    return {
        "tokens": {"access_token": "access-0", "refresh_token": refresh_token},
        "cookies": {},
    }


class TestRefreshTokenConflict:
    """Another process that shares the token storage has rotated the refresh token."""

    @pytest.fixture
    def token_server_requests(self) -> list[httpx.Request]:
        return []

    def _token_server(self, requests: list[httpx.Request], response: httpx.Response):
        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return response

        return _token_server(handler)

    async def _client_with_expired_access(self, token_storage=None):
        http = _mock_http_client()
        token_data = {
            "tokens": {"access_token": "access-1", "refresh_token": "refresh-1"},
            "cookies": {},
        }
        client = await create_client(token_data, http_client=http, token_storage=token_storage)
        http.request = AsyncMock(return_value=HttpResponse(status_code=401))
        return client, http

    @pytest.mark.asyncio
    async def test_rotated_storage_raises_before_contacting_the_token_server(
        self, token_server_requests
    ):
        token_storage = AsyncMock()
        token_storage.load.return_value = _stored("refresh-2")
        client, _ = await self._client_with_expired_access(token_storage)

        with (
            self._token_server(token_server_requests, httpx.Response(200)),
            pytest.raises(AulaRefreshTokenConflictError),
        ):
            await client.get_profile()

        assert token_server_requests == []
        token_storage.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rotation_during_a_rejected_refresh_raises_with_the_rejection_as_cause(
        self, token_server_requests
    ):
        token_storage = AsyncMock()
        token_storage.load.side_effect = [_stored("refresh-1"), _stored("refresh-2")]
        client, _ = await self._client_with_expired_access(token_storage)

        with (
            self._token_server(
                token_server_requests, httpx.Response(400, json={"error": "invalid_grant"})
            ),
            pytest.raises(AulaRefreshTokenConflictError) as raised,
        ):
            await client.get_profile()

        assert len(token_server_requests) == 1
        assert isinstance(raised.value.__cause__, AulaLoginRequiredError)
        assert "HTTP 400" in str(raised.value.__cause__)
        assert "refresh-" not in str(raised.value)

    @pytest.mark.asyncio
    async def test_rejected_refresh_with_unchanged_storage_requires_login(
        self, token_server_requests
    ):
        token_storage = AsyncMock()
        token_storage.load.return_value = _stored("refresh-1")
        client, _ = await self._client_with_expired_access(token_storage)

        with (
            self._token_server(
                token_server_requests, httpx.Response(400, json={"error": "invalid_grant"})
            ),
            pytest.raises(AulaLoginRequiredError) as raised,
        ):
            await client.get_profile()

        assert type(raised.value.__cause__) is AulaAuthenticationError
        assert token_storage.load.await_count == 2

    @pytest.mark.asyncio
    async def test_token_server_outage_is_not_checked_against_storage(self, token_server_requests):
        token_storage = AsyncMock()
        token_storage.load.side_effect = [_stored("refresh-1"), _stored("refresh-2")]
        client, _ = await self._client_with_expired_access(token_storage)

        with (
            self._token_server(token_server_requests, httpx.Response(503)),
            pytest.raises(AulaServerError),
        ):
            await client.get_profile()

        assert token_storage.load.await_count == 1

    @pytest.mark.asyncio
    async def test_client_without_storage_refreshes_as_before(self, token_server_requests):
        client, http = await self._client_with_expired_access()
        http.request = AsyncMock(
            side_effect=[
                HttpResponse(status_code=401),
                _profile_response(),
                _profile_response(),
                _profile_response(),
                _profile_context_response(),
            ]
        )

        with self._token_server(
            token_server_requests,
            httpx.Response(200, json={"access_token": "access-2", "refresh_token": "refresh-2"}),
        ):
            profile = await client.get_profile()

        assert profile.display_name == "Test"
        assert len(token_server_requests) == 1
        assert b"refresh_token=refresh-1" in token_server_requests[0].content

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "loads",
        [
            [_stored("refresh-1"), _stored("refresh-2")],
            [_stored("refresh-1"), _stored("refresh-1"), _stored("refresh-2")],
        ],
        ids=["before-refresh", "after-rejection"],
    )
    async def test_startup_refresh_conflict_sends_no_mitid_request(self, loads):
        loads[0]["tokens"]["expires_at"] = time.time() - 100
        token_storage = AsyncMock()
        token_storage.load.side_effect = loads
        requests: list[httpx.Request] = []

        def server(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == OAUTH_TOKEN_PATH:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(500)

        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
            with pytest.raises(AulaRefreshTokenConflictError):
                await authenticate("user", token_storage, httpx_client=http)

        assert all(request.url.path == OAUTH_TOKEN_PATH for request in requests)
        token_storage.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_conflict_while_creating_the_client_does_not_start_mitid(self):
        with (
            patch("aula.auth_flow.authenticate", new_callable=AsyncMock) as mock_authenticate,
            patch(
                "aula.auth_flow.create_client",
                new_callable=AsyncMock,
                side_effect=AulaRefreshTokenConflictError(),
            ),
            pytest.raises(AulaRefreshTokenConflictError),
        ):
            mock_authenticate.return_value = _stored("refresh-1")
            await authenticate_and_create_client("user", AsyncMock())

        mock_authenticate.assert_awaited_once()


# ---------------------------------------------------------------------------
# authenticate (returns token_data dict)
# ---------------------------------------------------------------------------


class TestAuthenticate:
    """Tests for the authenticate function that returns raw token data."""

    @pytest.fixture
    def token_storage(self):
        storage = AsyncMock()
        storage.load = AsyncMock(return_value=None)
        storage.save = AsyncMock()
        return storage

    @pytest.fixture
    def mock_auth_client(self):
        return _mock_auth_client_factory()

    # -- Returns token_data dict --

    @pytest.mark.asyncio
    async def test_returns_token_data_dict(self, token_storage, mock_auth_client):
        """authenticate() returns a dict with tokens and cookies keys."""
        token_storage.load.return_value = None

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            result = await authenticate("user", token_storage)

        assert "tokens" in result
        assert "cookies" in result
        assert result["tokens"]["access_token"] == "fresh-tok"

    @pytest.mark.asyncio
    async def test_fresh_auth_returns_full_token_data(self, token_storage, mock_auth_client):
        """Fresh auth returns full token data including expires_at and metadata."""
        token_storage.load.return_value = None
        mock_auth_client.tokens = {
            "access_token": "fresh-tok",
            "refresh_token": "fresh-refresh",
            "expires_at": 9999999999.0,
        }

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            result = await authenticate("user", token_storage)

        assert result["tokens"]["access_token"] == "fresh-tok"
        assert result["tokens"]["refresh_token"] == "fresh-refresh"
        assert result["tokens"]["expires_at"] == 9999999999.0
        assert result["username"] == "user"
        assert "timestamp" in result

    @pytest.mark.asyncio
    async def test_refresh_returns_full_token_data(self, token_storage, mock_auth_client):
        """Token refresh returns full token data including expires_at."""
        token_storage.load.return_value = {
            "tokens": {
                "access_token": "expired-tok",
                "refresh_token": "old-refresh",
                "expires_at": time.time() - 100,
            },
            "cookies": {CSRF_TOKEN_COOKIE: "csrf"},
        }
        new_tokens = {
            "access_token": "refreshed-tok",
            "refresh_token": "new-refresh",
            "expires_at": 9999999999.0,
        }
        mock_auth_client.refresh_access_token = AsyncMock(return_value=new_tokens)
        mock_auth_client.access_token = "refreshed-tok"

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            result = await authenticate("user", token_storage)

        assert result["tokens"]["access_token"] == "refreshed-tok"
        assert result["tokens"]["refresh_token"] == "new-refresh"
        assert result["tokens"]["expires_at"] == 9999999999.0
        assert result["username"] == "user"

    @pytest.mark.asyncio
    async def test_cached_returns_full_token_data(self, token_storage, mock_auth_client):
        """Cached valid tokens return full token data including expires_at."""
        cached = {
            "tokens": {
                "access_token": "cached-tok",
                "refresh_token": "cached-refresh",
                "expires_at": time.time() + 3600,
            },
            "cookies": {CSRF_TOKEN_COOKIE: "csrf"},
            "username": "user",
            "timestamp": 1234567890.0,
        }
        token_storage.load.return_value = cached
        mock_auth_client.access_token = "cached-tok"

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            result = await authenticate("user", token_storage)

        assert result["tokens"]["refresh_token"] == "cached-refresh"
        assert result["tokens"]["expires_at"] == cached["tokens"]["expires_at"]
        assert result["username"] == "user"
        assert result["timestamp"] == 1234567890.0

    # -- No token_storage → always runs full auth --

    @pytest.mark.asyncio
    async def test_no_storage_runs_full_auth(self, mock_auth_client):
        """When token_storage is None, always runs full MitID auth."""
        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            result = await authenticate("user", token_storage=None)

        mock_auth_client.authenticate.assert_awaited_once()
        assert result["tokens"]["access_token"] == "fresh-tok"

    # -- No cached tokens → full MitID flow --

    @pytest.mark.asyncio
    async def test_no_cached_tokens_runs_full_auth(self, token_storage, mock_auth_client):
        """When storage returns None, runs full MitID authentication."""
        token_storage.load.return_value = None

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            await authenticate("user", token_storage)

        mock_auth_client.authenticate.assert_awaited_once()
        token_storage.save.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_on_login_required_callback_called(self, token_storage, mock_auth_client):
        """on_login_required callback is invoked before MitID auth."""
        token_storage.load.return_value = None
        callback = MagicMock()

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            await authenticate("user", token_storage, on_login_required=callback)

        callback.assert_called_once()

    # -- allow_login=False → AulaLoginRequiredError --

    @pytest.mark.asyncio
    async def test_no_login_without_stored_tokens_sends_no_request(self, token_storage):
        requests: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(500)

        callback = MagicMock()
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
            with pytest.raises(AulaLoginRequiredError):
                await authenticate(
                    "user",
                    token_storage,
                    on_login_required=callback,
                    httpx_client=http,
                    allow_login=False,
                )

        assert requests == []
        callback.assert_not_called()
        token_storage.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_login_with_rejected_refresh_contacts_only_token_server(self, token_storage):
        token_storage.load.return_value = {
            "tokens": {
                "access_token": "expired-tok",
                "refresh_token": "bad-refresh",
                "expires_at": time.time() - 100,
            },
            "cookies": {},
        }
        requests: list[httpx.Request] = []

        def token_server(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == OAUTH_TOKEN_PATH:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(500)

        async with httpx.AsyncClient(transport=httpx.MockTransport(token_server)) as http:
            with pytest.raises(AulaLoginRequiredError) as raised:
                await authenticate("user", token_storage, httpx_client=http, allow_login=False)

        assert [request.url.path for request in requests] == [OAUTH_TOKEN_PATH]
        assert isinstance(raised.value.__cause__, OAuthError)
        token_storage.save.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("allow_login", [True, False])
    @pytest.mark.parametrize(
        ("token_server_answer", "raised"),
        [
            (lambda request: httpx.Response(429), AulaRateLimitError),
            (lambda request: httpx.Response(503), AulaServerError),
            (lambda request: httpx.Response(408), AulaServerError),
            (_maintenance_redirect, AulaServerError),
            (_unreachable, AulaConnectionError),
        ],
    )
    async def test_unavailable_token_server_starts_no_login(
        self, token_storage, allow_login, token_server_answer, raised
    ):
        token_storage.load.return_value = {
            "tokens": {
                "access_token": "expired-tok",
                "refresh_token": "refresh-1",
                "expires_at": time.time() - 100,
            },
            "cookies": {},
        }
        requests: list[httpx.Request] = []
        login_required = MagicMock()

        def token_server(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == OAUTH_TOKEN_PATH:
                return token_server_answer(request)
            return httpx.Response(500)

        async with httpx.AsyncClient(transport=httpx.MockTransport(token_server)) as http:
            with pytest.raises(raised):
                await authenticate(
                    "user",
                    token_storage,
                    on_login_required=login_required,
                    httpx_client=http,
                    allow_login=allow_login,
                )

        assert [request.url.path for request in requests] == [OAUTH_TOKEN_PATH]
        login_required.assert_not_called()
        token_storage.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_login_keeps_valid_cached_tokens(self, token_storage, mock_auth_client):
        token_storage.load.return_value = {
            "tokens": {"access_token": "cached-tok", "expires_at": time.time() + 3600},
            "cookies": {},
        }

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            result = await authenticate("user", token_storage, allow_login=False)

        assert result["tokens"]["access_token"] == "cached-tok"
        mock_auth_client.authenticate.assert_not_awaited()

    # -- Valid cached tokens → skip auth --

    @pytest.mark.asyncio
    async def test_valid_cached_tokens_skip_auth(self, token_storage, mock_auth_client):
        """When valid non-expired tokens are cached, skips MitID flow."""
        token_storage.load.return_value = {
            "tokens": {
                "access_token": "cached-tok",
                "expires_at": time.time() + 3600,
            },
            "cookies": {CSRF_TOKEN_COOKIE: "csrf-cached"},
        }
        mock_auth_client.access_token = "cached-tok"

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            result = await authenticate("user", token_storage)

        mock_auth_client.authenticate.assert_not_awaited()
        mock_auth_client.refresh_access_token.assert_not_awaited()
        assert result["tokens"]["access_token"] == "cached-tok"

    @pytest.mark.asyncio
    async def test_force_login_skips_cached_tokens(self, token_storage, mock_auth_client):
        """force_login bypasses cached credentials and runs full MitID auth."""
        token_storage.load.return_value = {
            "tokens": {"access_token": "cached-tok", "expires_at": time.time() + 3600},
            "cookies": {"PHPSESSID": "stale"},
        }
        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            result = await authenticate("user", token_storage, force_login=True)

        token_storage.load.assert_not_awaited()
        mock_auth_client.refresh_access_token.assert_not_awaited()
        mock_auth_client.authenticate.assert_awaited_once()
        assert result["tokens"]["access_token"] == "fresh-tok"

    @pytest.mark.asyncio
    async def test_cached_tokens_no_expiry_treated_as_valid(self, token_storage, mock_auth_client):
        """Tokens without expires_at are treated as valid."""
        token_storage.load.return_value = {
            "tokens": {"access_token": "no-expiry-tok"},
            "cookies": {},
        }
        mock_auth_client.access_token = "no-expiry-tok"

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            await authenticate("user", token_storage)

        mock_auth_client.authenticate.assert_not_awaited()

    # -- Expired tokens with refresh_token → refresh --

    @pytest.mark.asyncio
    async def test_expired_tokens_refresh_succeeds(self, token_storage, mock_auth_client):
        """Expired tokens with refresh_token triggers refresh flow."""
        token_storage.load.return_value = {
            "tokens": {
                "access_token": "expired-tok",
                "refresh_token": "refresh-tok",
                "expires_at": time.time() - 100,
            },
            "cookies": {CSRF_TOKEN_COOKIE: "csrf-old"},
        }
        new_tokens = {"access_token": "refreshed-tok", "refresh_token": "new-refresh"}
        mock_auth_client.refresh_access_token = AsyncMock(return_value=new_tokens)
        mock_auth_client.access_token = "refreshed-tok"

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            await authenticate("user", token_storage)

        mock_auth_client.refresh_access_token.assert_awaited_once_with("refresh-tok")
        mock_auth_client.authenticate.assert_not_awaited()
        token_storage.save.assert_awaited_once()

    # -- Refresh fails → falls back to full auth --

    @pytest.mark.asyncio
    async def test_refresh_failure_falls_back_to_full_auth(self, token_storage, mock_auth_client):
        """When refresh fails, falls back to full MitID authentication."""
        token_storage.load.return_value = {
            "tokens": {
                "access_token": "expired-tok",
                "refresh_token": "bad-refresh",
                "expires_at": time.time() - 100,
            },
            "cookies": {},
        }
        mock_auth_client.refresh_access_token = AsyncMock(side_effect=OAuthError("refresh failed"))

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            await authenticate("user", token_storage)

        mock_auth_client.authenticate.assert_awaited_once()

    # -- Expired tokens, no refresh_token → full auth --

    @pytest.mark.asyncio
    async def test_expired_no_refresh_token_runs_full_auth(self, token_storage, mock_auth_client):
        """Expired tokens without refresh_token triggers full MitID auth."""
        token_storage.load.return_value = {
            "tokens": {
                "access_token": "expired-tok",
                "expires_at": time.time() - 100,
            },
            "cookies": {},
        }

        with patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client):
            await authenticate("user", token_storage)

        mock_auth_client.authenticate.assert_awaited_once()

    # -- Auth fails → RuntimeError --

    @pytest.mark.asyncio
    async def test_auth_failure_raises_runtime_error(self, token_storage, mock_auth_client):
        """MitID authentication failure raises RuntimeError."""
        from aula.auth.exceptions import MitIDAuthError as AuthExc

        token_storage.load.return_value = None
        mock_auth_client.authenticate = AsyncMock(side_effect=AuthExc("MitID timeout"))

        with (
            patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client),
            pytest.raises(RuntimeError, match="MitID authentication failed"),
        ):
            await authenticate("user", token_storage)

    @pytest.mark.asyncio
    async def test_private_organisation_refusal_is_the_runtime_errors_cause(
        self, token_storage, mock_auth_client
    ):
        refusal = PrivateOrganisationError("tied to a private organisation")
        token_storage.load.return_value = None
        mock_auth_client.authenticate = AsyncMock(side_effect=refusal)

        with (
            patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client),
            pytest.raises(RuntimeError) as raised,
        ):
            await authenticate("user", token_storage)

        assert raised.value.__cause__ is refusal

    # -- No access_token after auth → RuntimeError --

    @pytest.mark.asyncio
    async def test_no_access_token_after_auth_raises(self, token_storage, mock_auth_client):
        """Raises RuntimeError if no access_token is available after auth."""
        token_storage.load.return_value = None
        mock_auth_client.access_token = None

        with (
            patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client),
            pytest.raises(RuntimeError, match="No access token available"),
        ):
            await authenticate("user", token_storage)


# ---------------------------------------------------------------------------
# authenticate_and_create_client (convenience wrapper)
# ---------------------------------------------------------------------------


class TestAuthenticateAndCreateClient:
    """Tests for the convenience wrapper that returns an AulaApiClient."""

    @pytest.fixture
    def token_storage(self):
        storage = AsyncMock()
        storage.load = AsyncMock(return_value=None)
        storage.save = AsyncMock()
        return storage

    @pytest.fixture
    def mock_auth_client(self):
        return _mock_auth_client_factory()

    @pytest.mark.asyncio
    async def test_calls_authenticate_then_create_client(self, token_storage, mock_auth_client):
        """authenticate_and_create_client delegates to authenticate + create_client."""
        with (
            patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client),
            patch("aula.auth_flow.create_client", new_callable=AsyncMock) as mock_create,
        ):
            mock_create.return_value = MagicMock()
            result = await authenticate_and_create_client("user", token_storage)

        mock_create.assert_awaited_once()
        # Verify create_client received the token_data from authenticate
        call_args = mock_create.call_args[0][0]
        assert call_args["tokens"]["access_token"] == "fresh-tok"
        assert mock_create.call_args.kwargs == {"token_storage": token_storage}
        assert result is mock_create.return_value

    @pytest.mark.asyncio
    async def test_retries_with_force_login_on_authentication_error(self, token_storage):
        """create_client auth failure triggers forced re-auth and second create attempt."""
        cached_token_data = {
            "tokens": {"access_token": "cached-tok"},
            "cookies": {"PHPSESSID": "stale"},
        }
        fresh_token_data = {
            "tokens": {"access_token": "fresh-tok"},
            "cookies": {"PHPSESSID": "fresh"},
        }
        recovered_client = MagicMock()

        with (
            patch("aula.auth_flow.authenticate", new_callable=AsyncMock) as mock_authenticate,
            patch("aula.auth_flow.create_client", new_callable=AsyncMock) as mock_create,
        ):
            mock_authenticate.side_effect = [cached_token_data, fresh_token_data]
            mock_create.side_effect = [
                AulaAuthenticationError("HTTP 403", status_code=403),
                recovered_client,
            ]
            result = await authenticate_and_create_client("user", token_storage)

        assert mock_authenticate.await_count == 2
        assert mock_authenticate.await_args_list[0].args == (
            "user",
            token_storage,
            None,
            None,
            None,
        )
        assert mock_authenticate.await_args_list[0].kwargs["force_login"] is False
        assert mock_authenticate.await_args_list[1].args == (
            "user",
            token_storage,
            None,
            None,
            None,
        )
        assert mock_authenticate.await_args_list[1].kwargs["force_login"] is True
        assert mock_create.await_count == 2
        assert mock_create.await_args_list[0].args[0] == cached_token_data
        assert mock_create.await_args_list[1].args[0] == fresh_token_data
        assert mock_create.await_args_list[0].kwargs == {"token_storage": token_storage}
        assert mock_create.await_args_list[1].kwargs == {"token_storage": token_storage}
        assert result is recovered_client

    @pytest.mark.asyncio
    async def test_retry_keeps_every_login_option(self, token_storage):
        with (
            patch("aula.auth_flow.authenticate", new_callable=AsyncMock) as mock_authenticate,
            patch("aula.auth_flow.create_client", new_callable=AsyncMock) as mock_create,
        ):
            mock_authenticate.return_value = {"tokens": {"access_token": "tok"}}
            mock_create.side_effect = [
                AulaAuthenticationError("HTTP 403", status_code=403),
                MagicMock(),
            ]
            await authenticate_and_create_client(
                "user",
                token_storage,
                on_qr_codes=MagicMock(),
                on_login_required=MagicMock(),
                httpx_client=MagicMock(),
                on_identity_selected=AsyncMock(),
                auth_method="token",
                on_token_digits=AsyncMock(),
                on_password=AsyncMock(),
                on_otp_code=MagicMock(),
                on_qr_done=MagicMock(),
                private_organisation=True,
            )

        first, retry = mock_authenticate.await_args_list
        assert retry.args == first.args
        assert retry.kwargs == {**first.kwargs, "force_login": True}

    @pytest.mark.asyncio
    async def test_no_login_raises_when_stored_session_is_rejected(self, token_storage):
        rejected = AulaAuthenticationError("HTTP 403", status_code=403)

        with (
            patch("aula.auth_flow.authenticate", new_callable=AsyncMock) as mock_authenticate,
            patch("aula.auth_flow.create_client", new_callable=AsyncMock) as mock_create,
            pytest.raises(AulaLoginRequiredError) as raised,
        ):
            mock_authenticate.return_value = {"tokens": {"access_token": "cached-tok"}}
            mock_create.side_effect = rejected
            await authenticate_and_create_client("user", token_storage, allow_login=False)

        assert raised.value.__cause__ is rejected
        mock_authenticate.assert_awaited_once()
        assert mock_authenticate.await_args.kwargs["allow_login"] is False

    @pytest.mark.asyncio
    async def test_no_login_passes_rejected_refresh_through(self, token_storage):
        login_required = AulaLoginRequiredError("Token server rejected the refresh token", 400)

        with (
            patch("aula.auth_flow.authenticate", new_callable=AsyncMock) as mock_authenticate,
            patch("aula.auth_flow.create_client", new_callable=AsyncMock) as mock_create,
            pytest.raises(AulaLoginRequiredError) as raised,
        ):
            mock_authenticate.return_value = {"tokens": {"access_token": "cached-tok"}}
            mock_create.side_effect = login_required
            await authenticate_and_create_client("user", token_storage, allow_login=False)

        assert raised.value is login_required
        mock_authenticate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_token_server_outage_does_not_force_mitid_login(self, token_storage):
        cached_token_data = {
            "tokens": {"access_token": "expired-on-server", "refresh_token": "refresh-1"},
            "cookies": {},
        }
        http = _mock_http_client()
        http.request = AsyncMock(return_value=HttpResponse(status_code=401))

        with (
            patch("aula.auth_flow.authenticate", new_callable=AsyncMock) as mock_authenticate,
            patch("aula.auth_flow.HttpxHttpClient", return_value=http),
            _token_server(lambda request: httpx.Response(503)),
            pytest.raises(AulaServerError),
        ):
            mock_authenticate.return_value = cached_token_data
            await authenticate_and_create_client("user", token_storage)

        mock_authenticate.assert_awaited_once()
        assert mock_authenticate.await_args.kwargs["force_login"] is False
        token_storage.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_passes_callbacks_through(self, token_storage, mock_auth_client):
        """Callbacks are forwarded to authenticate."""
        token_storage.load.return_value = None
        qr_cb = MagicMock()
        qr_done_cb = MagicMock()
        login_cb = MagicMock()

        with (
            patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client) as MockMitID,
            patch("aula.auth_flow.create_client", new_callable=AsyncMock) as mock_create,
        ):
            mock_create.return_value = MagicMock()
            await authenticate_and_create_client(
                "user",
                token_storage,
                on_qr_codes=qr_cb,
                on_qr_done=qr_done_cb,
                on_login_required=login_cb,
            )

        login_cb.assert_called_once()
        assert MockMitID.call_args.kwargs["on_qr_codes"] is qr_cb
        assert MockMitID.call_args.kwargs["on_qr_done"] is qr_done_cb

    @pytest.mark.asyncio
    async def test_httpx_client_passed_to_mitid_auth(self, token_storage, mock_auth_client):
        """httpx_client is forwarded to MitIDAuthClient constructor."""
        fake_httpx = MagicMock()

        with (
            patch("aula.auth_flow.MitIDAuthClient", return_value=mock_auth_client) as MockMitID,
            patch("aula.auth_flow.create_client", new_callable=AsyncMock) as mock_create,
        ):
            mock_create.return_value = MagicMock()
            await authenticate_and_create_client("user", token_storage, httpx_client=fake_httpx)

        MockMitID.assert_called_once_with(
            mitid_username="user",
            on_qr_codes=None,
            on_qr_done=None,
            httpx_client=fake_httpx,
            on_identity_selected=None,
            auth_method="app",
            on_token_digits=None,
            on_password=None,
            on_otp_code=None,
            private_organisation=False,
        )


# ---------------------------------------------------------------------------
# Client ownership (close behavior)
# ---------------------------------------------------------------------------


class TestClientOwnership:
    """Tests for ownership semantics when injecting httpx clients."""

    @pytest.mark.asyncio
    async def test_mitid_client_closes_own_client(self):
        """MitIDAuthClient closes its own httpx client."""
        from aula.auth.mitid_client import MitIDAuthClient

        with patch("aula.auth.mitid_client.httpx.AsyncClient") as MockClient:
            mock_instance = AsyncMock()
            MockClient.return_value = mock_instance
            client = MitIDAuthClient(mitid_username="user")
            await client.close()

        mock_instance.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mitid_client_does_not_close_injected_client(self):
        """MitIDAuthClient does NOT close an injected httpx client."""
        from aula.auth.mitid_client import MitIDAuthClient

        injected = AsyncMock()
        client = MitIDAuthClient(mitid_username="user", httpx_client=injected)
        await client.close()

        injected.aclose.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_httpx_http_client_closes_own_client(self):
        """HttpxHttpClient closes its own httpx client."""
        from aula.http_httpx import HttpxHttpClient

        with patch("aula.http_httpx.httpx.AsyncClient") as MockClient:
            mock_instance = AsyncMock()
            MockClient.return_value = mock_instance
            client = HttpxHttpClient()
            await client.close()

        mock_instance.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_httpx_http_client_does_not_close_injected_client(self):
        """HttpxHttpClient does NOT close an injected httpx client."""
        from aula.http_httpx import HttpxHttpClient

        injected = AsyncMock()
        client = HttpxHttpClient(httpx_client=injected)
        await client.close()

        injected.aclose.assert_not_awaited()
