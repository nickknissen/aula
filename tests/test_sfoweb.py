"""SFOweb status: one lock, a kept session, and every page checked for the right child."""

import asyncio
import logging
from datetime import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from aula.api_client import AulaApiClient
from aula.const import SFOWEB_SSO_URL
from aula.http import HttpResponse
from aula.models import Child, SfoWebState
from aula.widgets import SfoWebNotSignedIn, SfoWebWrongChildSession, WidgetContext
from tests.fakes import FakeHttpClient

SFOWEB = "https://www.sfoweb.dk/"
WIDGET_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzZXNzaW9uLTEifQ.c2lnbmF0dXJlLTE"
AULA_OK = HttpResponse(200, {"status": {"code": 0}, "data": {}})
TOKEN_OK = HttpResponse(200, {"status": {"code": 0}, "data": WIDGET_TOKEN})
CONTEXT = WidgetContext(
    child_filter=["barn0001", "barn0002"], institution_filter=["inst-1"], session_uuid="session-1"
)
ANNA = ("11111111", "Barn Et", "11111111|1234567|1")
BO = ("22222222", "Barn To", "22222222|1234567|2")
SWITCH = "tx_tmsfo_pi1[formdata][topmenu]"


def _child(child_id: int, name: str) -> Child:
    return Child(
        id=child_id,
        profile_id=child_id + 1000,
        name=name,
        institution_name="Testskolen",
        profile_picture="",
    )


AULA_CHILDREN = [_child(1001, "Barn Et"), _child(1002, "Barn To")]


def _page(
    active: tuple[str, str, str] | None,
    status: str | None,
    *,
    picker: tuple[tuple[str, str, str], ...] = (ANNA, BO),
    signed_in: bool = True,
) -> HttpResponse:
    """A signed-in SFOweb page cut down to what the client reads, like the live one."""
    if not signed_in:
        return HttpResponse(
            200,
            None,
            text="<html><form action='/login'><input type='password'/></form></html>",
            url=SFOWEB,
        )
    forms = (
        '<form id="form_topmenu" action="/" method="post">'
        '<input name="tx_tmsfo_pi1[requestedpage]" value=""/>'
        '<input name="tx_tmsfo_pi1[formdata][uid]" value="1234567"/>'
        '<input name="tx_tmsfo_pi1[formdata][action]" value=""/>'
        '<input name="tx_tmsfo_pi1[formdata][topmenu]" value=""/>'
        '<input name="tx_tmsfo_pi1[formdata][submenu]" value=""/></form>'
        '<form id="form_submenu" action="/" method="post">'
        '<input name="tx_tmsfo_pi1[requestedpage]" value=""/>'
        '<input name="tx_tmsfo_pi1[formdata][uid]" value="1234567"/>'
        '<input name="tx_tmsfo_pi1[formdata][action]" value=""/>'
        '<input name="tx_tmsfo_pi1[formdata][submenu]" value=""/></form>'
    )
    links = "".join(
        f'<a href="#" onclick="submitTopMenuForm(&quot;F_News&quot;, &quot;&quot;, '
        f'&quot;{selector}&quot;, false);">{name}</a>'
        for _, name, selector in picker
    )
    picker_html = f'<div id="change_child_content">{links}</div>' if picker else ""
    sick = ""
    if active:
        child_id, first_name = active[0], active[1].split()[0]
        sick = f"<button onclick=\"sickAjax('{child_id}', '{first_name}', '1');\">Syg</button>"
    panel = (
        '<div class="panel"><div class="panel-heading"><h4 class="panel-title">Status</h4></div>'
        f'<div class="panel-body"><h4>{status}</h4></div></div>'
        if status is not None
        else ""
    )
    return HttpResponse(
        200, None, text=f"<html><body>{forms}{picker_html}{sick}{panel}</body></html>", url=SFOWEB
    )


class _YieldingHttpClient(FakeHttpClient):
    """Gives up control on every request, as a real network call does."""

    async def request(self, *args: Any, **kwargs: Any) -> HttpResponse:
        await asyncio.sleep(0)
        return await super().request(*args, **kwargs)


def _client(
    *sfoweb_pages: HttpResponse,
    sign_on: tuple[HttpResponse, ...] = (),
    http: FakeHttpClient | None = None,
) -> tuple[AulaApiClient, FakeHttpClient]:
    http = http or FakeHttpClient()
    client = AulaApiClient(http, on_token_refresh=AsyncMock(return_value="new-access-token"))
    http.route(client.api_url, AULA_OK)
    http.route(f"{client.api_url}?method=aulaToken.getAulaToken", TOKEN_OK)
    http.route(SFOWEB_SSO_URL, *(sign_on or (_page(ANNA, "Ikke Kommet"),)))
    if sfoweb_pages:
        http.route(SFOWEB, *sfoweb_pages)
    return client, http


def _switches(http: FakeHttpClient) -> list[str]:
    return [r.data[SWITCH] for r in http.requests_to(SFOWEB) if r.data and r.data.get(SWITCH)]


async def _read(client: AulaApiClient, children: list[Child] = AULA_CHILDREN):
    return await client.widgets.get_sfoweb_children_status(CONTEXT, children)


@pytest.mark.asyncio
async def test_every_child_gets_its_own_status_keyed_by_sfoweb_id():
    client, http = _client(_page(ANNA, "Gået hjem kl. 15:12"), _page(BO, "Ikke Kommet"))

    statuses = await _read(client)

    assert set(statuses) == {"11111111", "22222222"}
    anna, bo = statuses["11111111"], statuses["22222222"]
    assert (anna.state, anna.check_out_time) == (SfoWebState.CHECKED_OUT, time(15, 12))
    assert (anna.sfoweb_child_id, anna.name, anna.aula_child_id) == (
        "11111111",
        "Barn Et",
        1001,
    )
    assert (bo.state, bo.aula_child_id) == (SfoWebState.NOT_PRESENT, 1002)
    assert _switches(http) == [ANNA[2], BO[2]]
    first = http.requests_to(SFOWEB)[0].data
    assert first["tx_tmsfo_pi1[requestedpage]"] == "F_News"
    assert first["tx_tmsfo_pi1[formdata][uid]"] == "1234567"


@pytest.mark.asyncio
async def test_a_page_showing_another_child_than_asked_for_is_refused():
    client, _ = _client(_page(ANNA, "Ikke Kommet"), _page(ANNA, "Gået hjem kl. 15:12"))

    with pytest.raises(SfoWebWrongChildSession):
        await _read(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "aula_children",
    [
        [_child(1001, "Barn Et")],
        [_child(1001, "Barn Et"), _child(1002, "Barn To"), _child(1003, "Barn  To")],
    ],
    ids=["no-match", "two-matches"],
)
async def test_a_child_without_exactly_one_name_match_is_left_unbound(aula_children, caplog):
    client, _ = _client(_page(ANNA, "Ikke Kommet"), _page(BO, "Ikke Kommet"))

    with caplog.at_level(logging.WARNING, logger="aula.widgets.client"):
        statuses = await _read(client, aula_children)

    assert statuses["11111111"].aula_child_id == 1001
    assert statuses["22222222"].aula_child_id is None
    assert statuses["22222222"].state is SfoWebState.NOT_PRESENT
    assert "22222222" in caplog.text
    assert "Barn To" not in caplog.text


@pytest.mark.asyncio
async def test_the_session_is_kept_between_reads():
    client, http = _client(
        _page(ANNA, "Ikke Kommet"),
        _page(BO, "Ikke Kommet"),
        _page(ANNA, "Kommet kl. 07:40"),
        _page(BO, "Ikke Kommet"),
    )

    await _read(client)
    statuses = await _read(client)

    assert len(http.requests_to(SFOWEB_SSO_URL)) == 1
    assert statuses["11111111"].check_in_time == time(7, 40)


@pytest.mark.asyncio
async def test_an_ended_session_signs_on_once_more():
    start = _page(ANNA, "Ikke Kommet")
    client, http = _client(
        _page(ANNA, "Ikke Kommet"),
        _page(BO, "Ikke Kommet"),
        _page(None, None, signed_in=False),
        _page(ANNA, "Gået hjem kl. 15:12"),
        _page(BO, "Ikke Kommet"),
        sign_on=(start, start),
    )

    await _read(client)
    statuses = await _read(client)

    assert len(http.requests_to(SFOWEB_SSO_URL)) == 2
    assert statuses["11111111"].state is SfoWebState.CHECKED_OUT


@pytest.mark.asyncio
async def test_a_sign_on_that_does_not_reach_a_signed_in_page_raises():
    client, _ = _client(sign_on=(_page(None, None, signed_in=False),))

    with pytest.raises(SfoWebNotSignedIn):
        await _read(client)


@pytest.mark.asyncio
async def test_one_child_without_a_picker_reads_the_page_and_reopens_it_next_time():
    client, http = _client(
        _page(ANNA, "Gået hjem kl. 15:12", picker=()),
        sign_on=(_page(ANNA, "Kommet kl. 07:40", picker=()),),
    )

    one_child = [_child(1001, "Barn Et")]
    first = await _read(client, one_child)
    second = await _read(client, one_child)

    assert first["11111111"].state is SfoWebState.PRESENT
    assert second["11111111"].state is SfoWebState.CHECKED_OUT
    assert first["11111111"].aula_child_id == second["11111111"].aula_child_id == 1001
    assert _switches(http) == []
    [reopen] = http.requests_to(SFOWEB)
    assert reopen.data["tx_tmsfo_pi1[requestedpage]"] == "F_News"
    assert reopen.data["tx_tmsfo_pi1[formdata][action]"] == "/guardian/news"


@pytest.mark.asyncio
async def test_a_signed_in_page_without_a_status_panel_is_logged(caplog):
    client, _ = _client(_page(ANNA, None), _page(BO, "Ikke Kommet"))

    with caplog.at_level(logging.WARNING, logger="aula.widgets.client"):
        statuses = await _read(client)

    assert statuses["11111111"].state is None
    assert statuses["22222222"].state is SfoWebState.NOT_PRESENT
    assert "SFOweb returned no readable data" in caplog.text


@pytest.mark.asyncio
async def test_concurrent_reads_never_interleave_a_switch_and_its_read():
    client, http = _client(
        _page(ANNA, "Ikke Kommet"),
        _page(BO, "Gået hjem kl. 15:12"),
        _page(ANNA, "Ikke Kommet"),
        _page(BO, "Gået hjem kl. 15:12"),
        http=_YieldingHttpClient(),
    )

    first, second = await asyncio.gather(_read(client), _read(client))

    assert _switches(http) == [ANNA[2], BO[2], ANNA[2], BO[2]]
    for statuses in (first, second):
        assert statuses["11111111"].state is SfoWebState.NOT_PRESENT
        assert statuses["22222222"].state is SfoWebState.CHECKED_OUT


@pytest.mark.asyncio
async def test_one_child_whose_first_name_fits_several_aula_children_is_left_unbound(caplog):
    client, _ = _client(sign_on=(_page(ANNA, "Ikke Kommet", picker=()),))

    with caplog.at_level(logging.WARNING, logger="aula.widgets.client"):
        statuses = await _read(client)

    assert statuses["11111111"].aula_child_id is None
    assert statuses["11111111"].state is SfoWebState.NOT_PRESENT
    assert "11111111" in caplog.text
