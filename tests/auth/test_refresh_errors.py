"""How refresh_access_token answers each kind of token server reply."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest

from aula.auth.exceptions import (
    MitIDAuthError,
    NetworkError,
    OAuthError,
    RateLimitedError,
    TokenServerUnavailableError,
)
from aula.auth.mitid_client import MitIDAuthClient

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


@pytest.mark.asyncio
@pytest.mark.parametrize(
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
