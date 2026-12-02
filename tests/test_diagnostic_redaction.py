"""Synthetic credentials stay out of application diagnostic records."""

import copy
import importlib
import logging
import pkgutil
from datetime import datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import aula
from aula.api_client import AulaApiClient
from aula.auth import nemlogin
from aula.auth.exceptions import SAMLError
from aula.auth.mitid_client import MitIDAuthClient
from aula.auth_flow import authenticate
from aula.http import AulaResponseError, HttpRequestError, HttpResponse
from aula.utils.diagnostics import (
    _CredentialFilter,
    describe_payload,
    diagnostic_url,
    redact_credentials,
)
from tests.auth.login_fakes import (
    MITID_CODE,
    SAML_RESPONSE,
    VERIFICATION_FIELD,
    BrowserScript,
    FakeLogin,
    fake_browser_client,
)


@pytest.mark.asyncio
async def test_nested_api_credentials_are_redacted_without_mutating_response(caplog):
    payload = {
        "data": [],
        "Access_Token": "access-marker",
        "refresh_token": "refresh-marker",
        "nested": [
            {
                "CoOkIe": "cookie-marker",
                "Authorization": "bearer-marker",
                "redirect": "https://example.test/callback?code=oauth-marker",
            }
        ],
    }
    original = copy.deepcopy(payload)
    http = AsyncMock()
    http.request.return_value = HttpResponse(200, payload)
    client = AulaApiClient(http)
    with caplog.at_level(logging.DEBUG, logger="aula"):
        assert (
            await client.get_calendar_events([1], datetime(2026, 3, 1), datetime(2026, 3, 1)) == []
        )
    for marker in (
        "access-marker",
        "refresh-marker",
        "cookie-marker",
        "bearer-marker",
        "oauth-marker",
    ):
        assert marker not in caplog.text
    assert "calendar.getEvents" in caplog.text
    assert "200" in caplog.text
    assert payload == original


@pytest.mark.asyncio
async def test_response_log_shows_the_status_code_aula_refused_with(caplog):
    envelope = {"status": {"code": 10, "subCode": 23}, "data": None}
    http = AsyncMock()
    http.request.return_value = HttpResponse(403, envelope)
    client = AulaApiClient(http)
    with caplog.at_level(logging.DEBUG, logger="aula"), pytest.raises(HttpRequestError):
        await client.get_profile_context()
    assert '"status":{"code":10,"subCode":23}' in caplog.text


def test_only_integer_codes_survive_redaction():
    redacted = redact_credentials({"code": "oauth-marker", "token": 12345, "status": {"code": 10}})
    assert redacted == {"code": "[redacted]", "token": "[redacted]", "status": {"code": 10}}


@pytest.mark.asyncio
async def test_post_reader_diagnostics_sanitize_nested_credentials(caplog):
    payload = {
        "data": {
            "posts": [
                {
                    "id": 1,
                    "title": "Example",
                    "Authorization": "post-marker",
                    "nested": [{"Set-Cookie": "nested-marker"}],
                }
            ]
        }
    }
    original = copy.deepcopy(payload)
    http = AsyncMock()
    http.request.return_value = HttpResponse(200, payload)
    with caplog.at_level(logging.DEBUG, logger="aula"), pytest.raises(AulaResponseError):
        await AulaApiClient(http).get_posts([1])
    assert "post-marker" not in caplog.text
    assert "nested-marker" not in caplog.text
    assert "Processing post" in caplog.text
    assert payload == original


@pytest.mark.asyncio
async def test_authentication_failure_logs_do_not_repeat_url_credentials(caplog):
    redirect = "https://example.test/unexpected?code=failure-marker"

    def endpoint(request):
        if request.url.host == "example.test":
            return httpx.Response(200, text="Unexpected page")
        return httpx.Response(302, headers={"Location": redirect})

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
        with caplog.at_level(logging.DEBUG, logger="aula"), pytest.raises(RuntimeError):
            await authenticate("tester", httpx_client=http)
    assert "failure-marker" not in caplog.text
    assert "Authentication failed" in caplog.text


@pytest.mark.asyncio
async def test_model_parsing_warnings_redact_credentials_at_reader_entry_point(caplog):
    payload = {"data": [{"location": [{"Authorization": "model-marker"}]}]}
    original = copy.deepcopy(payload)
    http = AsyncMock()
    http.request.return_value = HttpResponse(200, payload)
    with caplog.at_level(logging.DEBUG, logger="aula"):
        await AulaApiClient(http).get_daily_overview(1)
    assert "model-marker" not in caplog.text
    assert "Unexpected location" in caplog.text
    assert payload == original


@pytest.mark.asyncio
async def test_oauth_start_logs_the_redirect_destination_but_no_secret_values(caplog):
    broker = "https://broker.unilogin.dk/auth/realms/broker/protocol/saml-stil"

    def endpoint(request):
        if request.url.host == "login.aula.dk":
            return httpx.Response(
                302, headers={"Location": f"{broker}?SAMLRequest=query-marker&SigAlg=x"}
            )
        return httpx.Response(500)

    with (
        patch("aula.auth.mitid_client.secrets.token_urlsafe", return_value="state-marker"),
        caplog.at_level(logging.DEBUG, logger="aula"),
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            with pytest.raises(SAMLError):
                await MitIDAuthClient("tester", httpx_client=http).authenticate()
    assert "state-marker" not in caplog.text
    assert "query-marker" not in caplog.text
    assert broker in caplog.text


@pytest.mark.asyncio
async def test_failed_mitid_completion_logs_status_but_no_secret_values(caplog):
    server = FakeLogin(mitid_error="Login mislykkedes.")
    with (
        patch.object(nemlogin, "BrowserClient", fake_browser_client(BrowserScript())),
        caplog.at_level(logging.DEBUG, logger="aula"),
    ):
        async with httpx.AsyncClient(transport=server.transport()) as http:
            with pytest.raises(RuntimeError):
                await authenticate("tester", httpx_client=http)
    for marker in (VERIFICATION_FIELD, MITID_CODE, SAML_RESPONSE):
        assert marker not in caplog.text
    assert "HTTP 200" in caplog.text
    assert "SAML" in caplog.text


def test_httpx_url_is_redacted_like_its_string_form():
    url = httpx.URL("https://www.aula.dk/api/v25/?method=x&access_token=SECRET")
    assert redact_credentials(url) == diagnostic_url(str(url))


def test_object_that_only_mentions_a_url_is_left_alone():
    class Note:
        def __str__(self) -> str:
            return "Note(link='https://www.aula.dk/?a=1')"

    note = Note()
    assert redact_credentials(note) is note


def test_describe_payload_names_keys_and_not_values():
    assert describe_payload({"name": "Barn Et", "id": 1}) == "dict with keys ['id', 'name']"
    assert describe_payload(["Barn Et"]) == "list of 1 items"
    assert describe_payload("Barn Et") == "str"


def test_every_aula_logger_redacts_credentials():
    # A __main__ module runs the CLI on import.
    for module in pkgutil.walk_packages(aula.__path__, "aula."):
        if not module.name.endswith(".__main__"):
            importlib.import_module(module.name)

    loggers = {
        name: logger
        for name, logger in logging.Logger.manager.loggerDict.items()
        if name.startswith("aula.") and isinstance(logger, logging.Logger)
    }
    unfiltered = [
        name
        for name, logger in loggers.items()
        if not any(isinstance(f, _CredentialFilter) for f in logger.filters)
    ]
    assert "aula.utils.download" in loggers, "the package walk imported no modules"
    assert unfiltered == []
