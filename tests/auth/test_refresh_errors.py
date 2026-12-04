"""How refresh_tokens and refresh_access_token answer each kind of token server reply."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from aula.auth.exceptions import (
    MitIDAuthError,
    NetworkError,
    OAuthError,
    RateLimitedError,
    TokenServerUnavailableError,
)
from aula.auth.mitid_client import MitIDAuthClient, refresh_tokens
from aula.const import USER_AGENT

ORIGINAL = {"access_token": "old-access", "refresh_token": "old-refresh"}


@asynccontextmanager
async def recording_client(handler) -> AsyncIterator[tuple[MitIDAuthClient, list[httpx.Request]]]:
    sent: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
        client = MitIDAuthClient("", httpx_client=http)
        client.tokens = dict(ORIGINAL)
        yield client, sent


async def refresh(handler) -> tuple[MitIDAuthClient, list[httpx.Request]]:
    async with recording_client(handler) as (client, sent):
        await client.refresh_access_token("old-refresh")
        return client, sent


@pytest.mark.asyncio
async def test_rotated_refresh_token_replaces_the_tokens():
    reply = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 60}
    client, sent = await refresh(lambda request: httpx.Response(200, json=reply))
    assert client.tokens is not None
    assert client.refresh_token == "new-refresh"
    assert client.access_token == "new-access"
    assert "expires_at" in client.tokens
    (request,) = sent
    assert request.headers["Accept"] == "application/json"
    assert request.content.decode() == (
        "grant_type=refresh_token&client_id=_99949a54b8b65423862aac1bf629599ed64231607a"
        "&refresh_token=old-refresh"
    )


@pytest.mark.asyncio
async def test_empty_username_is_accepted_for_refresh():
    client, _ = await refresh(lambda request: httpx.Response(200, json={"access_token": "new"}))
    assert client.access_token == "new"
    assert client.refresh_token == "old-refresh"


def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


FAILURES = pytest.mark.parametrize(
    ("handler", "error", "message"),
    [
        (lambda r: httpx.Response(200, json={"token_type": "Bearer"}), OAuthError, "refresh"),
        (lambda r: httpx.Response(200, text="<html>"), OAuthError, "Token refresh failed"),
        (lambda r: httpx.Response(408), TokenServerUnavailableError, "408"),
        (lambda r: httpx.Response(500), TokenServerUnavailableError, "500"),
        (lambda r: httpx.Response(503), TokenServerUnavailableError, "503"),
        (
            lambda r: httpx.Response(302, headers={"location": "https://www.aula.dk/"}),
            TokenServerUnavailableError,
            "302",
        ),
        (lambda r: httpx.Response(429), RateLimitedError, "rate limiting"),
        (lambda r: httpx.Response(400, json={}), OAuthError, "Token refresh failed: HTTP 400"),
        (lambda r: httpx.Response(401), OAuthError, "Token refresh failed: HTTP 401"),
        (timeout, NetworkError, "Could not reach the token server: ReadTimeout"),
        (refused, NetworkError, "Could not reach the token server: ConnectError"),
    ],
    ids=[
        "no-access-token",
        "not-json",
        "408",
        "500",
        "503",
        "redirect",
        "429",
        "400",
        "401",
        "timeout",
        "connect-error",
    ],
)


@pytest.mark.asyncio
@FAILURES
async def test_refresh_failures_raise_and_leave_tokens_unchanged(handler, error, message):
    async with recording_client(handler) as (client, sent):
        with pytest.raises(error, match=message) as caught:
            await client.refresh_access_token("old-refresh")
    assert isinstance(caught.value, MitIDAuthError)
    assert client.tokens == ORIGINAL
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_server_unavailable_carries_the_status_code():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(502))
    ) as http:
        client = MitIDAuthClient("", httpx_client=http)
        with pytest.raises(TokenServerUnavailableError) as caught:
            await client.refresh_access_token("old-refresh")
    assert caught.value.status_code == 502


@contextmanager
def own_clients(handler) -> Iterator[list[httpx.AsyncClient]]:
    """Route the clients refresh_tokens makes for itself to ``handler``."""
    made: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient

    def make(**kwargs: Any) -> httpx.AsyncClient:
        client = real_async_client(transport=httpx.MockTransport(handler), **kwargs)
        made.append(client)
        return client

    with patch("aula.auth.mitid_client.httpx.AsyncClient", make):
        yield made


async def refresh_with(mode: str, handler, sent: list[httpx.Request]) -> dict[str, Any]:
    def record(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    if mode == "caller-client":
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
            return await refresh_tokens("old-refresh", http)
    with own_clients(record):
        return await refresh_tokens("old-refresh")


MODES = pytest.mark.parametrize("mode", ["caller-client", "own-client"])


@pytest.mark.asyncio
@MODES
@FAILURES
async def test_refresh_tokens_failures(mode, handler, error, message):
    sent: list[httpx.Request] = []
    with pytest.raises(error, match=message) as caught:
        await refresh_with(mode, handler, sent)
    assert isinstance(caught.value, MitIDAuthError)
    assert len(sent) == 1


@pytest.mark.asyncio
@MODES
@pytest.mark.parametrize("rotated", [None, "new-refresh"])
async def test_refresh_tokens_returns_the_new_tokens(mode, rotated):
    reply = {"access_token": "new-access", "expires_in": 60}
    if rotated:
        reply["refresh_token"] = rotated
    sent: list[httpx.Request] = []
    tokens = await refresh_with(mode, lambda request: httpx.Response(200, json=reply), sent)
    assert tokens["access_token"] == "new-access"
    assert tokens["refresh_token"] == (rotated or "old-refresh")
    assert "expires_at" in tokens
    (request,) = sent
    assert request.headers["Accept"] == "application/json"
    assert request.headers["User-Agent"] == USER_AGENT
    assert request.content.decode() == (
        "grant_type=refresh_token&client_id=_99949a54b8b65423862aac1bf629599ed64231607a"
        "&refresh_token=old-refresh"
    )


@pytest.mark.asyncio
async def test_refresh_tokens_leaves_the_callers_client_open_and_its_redirects_unfollowed():
    sent: list[httpx.Request] = []

    def maintenance(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(302, headers={"location": "https://www.aula.dk/"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(maintenance), follow_redirects=True
    ) as http:
        with pytest.raises(TokenServerUnavailableError):
            await refresh_tokens("old-refresh", http)
        assert not http.is_closed
    assert len(sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply", [httpx.Response(200, json={"access_token": "new"}), httpx.Response(400)]
)
async def test_refresh_tokens_closes_the_client_it_makes(reply):
    with own_clients(lambda request: reply) as made, suppress(OAuthError):
        await refresh_tokens("old-refresh")
    (client,) = made
    assert client.is_closed
    assert client.follow_redirects is False
    assert client.timeout == httpx.Timeout(30)
    assert client.headers["User-Agent"] == USER_AGENT


@pytest.mark.asyncio
async def test_refresh_access_token_takes_its_tokens_from_refresh_tokens():
    new_tokens = {"access_token": "new-access", "refresh_token": "new-refresh"}
    async with httpx.AsyncClient() as http:
        client = MitIDAuthClient("", httpx_client=http)
        with patch(
            "aula.auth.mitid_client.refresh_tokens", AsyncMock(return_value=new_tokens)
        ) as refresh:
            tokens = await client.refresh_access_token("old-refresh")
    refresh.assert_awaited_once_with("old-refresh", http)
    assert tokens is new_tokens
    assert client.tokens is new_tokens
