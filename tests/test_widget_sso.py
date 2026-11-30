"""Widget SSO follows a provider's SAML forms once each and gives up after five."""

import re
from unittest.mock import AsyncMock

import pytest

from aula.api_client import AulaApiClient
from aula.auth.exceptions import SAMLError
from aula.http import AulaServerError, HttpResponse
from aula.widgets import WidgetContext
from aula.widgets._sso import MAX_SAML_HOPS, find_saml_form
from tests.fakes import FakeHttpClient, Request

WIDGET_ID = "0053"
WIDGET_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzZXNzaW9uLTEifQ.c2lnbmF0dXJlLTE"
SSO_URL = "https://provider.example/sso/aula"
IDP_URL = "https://idp.example/saml/sso"
ACS_URL = "https://provider.example/saml/acs"
CONTEXT = WidgetContext(
    child_filter=["barn0001", "barn0002"],
    institution_filter=["inst-1"],
    session_uuid="session-1",
)
AULA_OK = HttpResponse(200, {"status": {"code": 0}, "data": {}})
TOKEN_OK = HttpResponse(200, {"status": {"code": 0}, "data": WIDGET_TOKEN})
HOME_PAGE = HttpResponse(
    200,
    None,
    text="<html><form method='post' action='/vaelg'><select name='barn'></select></form></html>",
)


def _saml_page(field: str, action: str, *, method: str = "post", url: str = "") -> HttpResponse:
    return HttpResponse(
        200,
        None,
        text=(
            "<html><body onload='document.forms[0].submit()'>"
            f"<form method='{method}' action='{action}'>"
            f"<input type='hidden' name='{field}' value='message'/>"
            "<input type='hidden' name='RelayState' value='relay'/>"
            "</form></body></html>"
        ),
        url=url,
    )


def _client(routes: dict[str, tuple[HttpResponse, ...]]) -> tuple[AulaApiClient, FakeHttpClient]:
    http = FakeHttpClient()
    client = AulaApiClient(http, on_token_refresh=AsyncMock(return_value="new-access-token"))
    http.route(client.api_url, AULA_OK)
    http.route(f"{client.api_url}?method=aulaToken.getAulaToken", TOKEN_OK)
    for prefix, answers in routes.items():
        http.route(prefix, *answers)
    return client, http


def _form_posts(http: FakeHttpClient) -> list[Request]:
    return [request for request in http.requests if request.data is not None]


@pytest.mark.parametrize("field", ["SAMLRequest", "SAMLResponse"])
def test_find_saml_form_reads_either_saml_message(field):
    form = find_saml_form(_saml_page(field, IDP_URL).text)

    assert form == (IDP_URL, {field: "message", "RelayState": "relay"})


def test_find_saml_form_ignores_a_page_without_saml_fields():
    assert find_saml_form(HOME_PAGE.text) is None


def test_a_saml_form_sent_with_get_is_refused():
    with pytest.raises(SAMLError):
        find_saml_form(_saml_page("SAMLRequest", IDP_URL, method="get").text)


@pytest.mark.asyncio
async def test_sign_on_posts_aulas_form_then_follows_request_and_response():
    client, http = _client(
        {
            SSO_URL: (_saml_page("SAMLRequest", IDP_URL),),
            IDP_URL: (_saml_page("SAMLResponse", ACS_URL),),
            ACS_URL: (HOME_PAGE,),
        }
    )

    resp = await client.widgets._open_widget_sso(WIDGET_ID, SSO_URL, CONTEXT)

    assert resp.text == HOME_PAGE.text
    sso, saml_request, saml_response = _form_posts(http)
    assert [sso.url, saml_request.url, saml_response.url] == [SSO_URL, IDP_URL, ACS_URL]
    assert sso.data["aulaToken"] == WIDGET_TOKEN
    assert sso.data["sessionUUID"] == "session-1"
    assert sso.data["childFilter"] == "barn0001,barn0002"
    assert sso.data["institutionFilter"] == "inst-1"
    assert sso.data["assuranceLevel"] == "3"
    assert re.fullmatch(r"\d{4}-W\d{1,2}", sso.data["currentWeekNumber"])
    assert "Csrfp-Token" not in sso.data
    assert saml_request.data == {"SAMLRequest": "message", "RelayState": "relay"}
    assert saml_response.data == {"SAMLResponse": "message", "RelayState": "relay"}


@pytest.mark.asyncio
async def test_a_relative_saml_action_is_resolved_against_the_page_url():
    client, http = _client(
        {
            SSO_URL: (_saml_page("SAMLResponse", "/saml/acs", url=SSO_URL),),
            ACS_URL: (HOME_PAGE,),
        }
    )

    await client.widgets._open_widget_sso(WIDGET_ID, SSO_URL, CONTEXT)

    assert [request.url for request in _form_posts(http)] == [SSO_URL, ACS_URL]


@pytest.mark.asyncio
async def test_sign_on_gives_up_after_max_saml_hops():
    client, http = _client(
        {
            SSO_URL: (_saml_page("SAMLResponse", ACS_URL),),
            ACS_URL: (_saml_page("SAMLResponse", ACS_URL),),
        }
    )

    with pytest.raises(SAMLError, match="SAML forms"):
        await client.widgets._open_widget_sso(WIDGET_ID, SSO_URL, CONTEXT)

    assert len(_form_posts(http)) == 1 + MAX_SAML_HOPS


@pytest.mark.asyncio
async def test_a_redirect_that_was_not_followed_is_an_error_not_a_page():
    client, _ = _client({SSO_URL: (HttpResponse(302, None, headers={"location": IDP_URL}),)})

    with pytest.raises(SAMLError, match="redirect"):
        await client.widgets._open_widget_sso(WIDGET_ID, SSO_URL, CONTEXT)


@pytest.mark.asyncio
async def test_a_failed_saml_hop_is_never_resent():
    client, http = _client(
        {
            SSO_URL: (_saml_page("SAMLRequest", IDP_URL),),
            IDP_URL: (HttpResponse(503, None), HOME_PAGE),
        }
    )

    with pytest.raises(AulaServerError):
        await client.widgets._open_widget_sso(WIDGET_ID, SSO_URL, CONTEXT)

    assert [request.url for request in _form_posts(http)] == [SSO_URL, IDP_URL]
