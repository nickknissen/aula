"""SfoWebStatus reads the status SFOweb shows for the active child."""

from datetime import time

import pytest

from aula.models import SfoWebState, SfoWebStatus


def _page(status_body: str) -> str:
    """An SFOweb start page cut down to what the parser looks at.

    Like the live page it shows the Status panel twice (small and large
    screens), its heading is an ``<h4>`` too, and another panel has ``<h4>``s
    and a time of its own.
    """
    status = (
        '<div class="panel panel-secondary">'
        '<div class="panel-heading"><h4 class="panel-title">Status</h4></div>'
        f'<div class="panel-body">{status_body}</div>'
        "</div>"
    )
    agenda = (
        '<div class="panel panel-secondary" id="agenda_panel">'
        '<div class="panel-heading"><h4 class="panel-title">Uge 48</h4></div>'
        '<div class="panel-body"><h4>Mandag</h4><p>Svømning kl. 14:00</p></div>'
        "</div>"
    )
    return f"<html><body>{status}{agenda}{status}</body></html>"


@pytest.mark.parametrize(
    ("body", "state", "check_in", "check_out", "raw_text"),
    [
        ("<h4>Ikke Kommet</h4>", SfoWebState.NOT_PRESENT, None, None, "Ikke Kommet"),
        (
            "<h4>Kommet\n                 kl. 07:40</h4>",
            SfoWebState.PRESENT,
            time(7, 40),
            None,
            "Kommet kl. 07:40",
        ),
        (
            "<h4>Gået hjem\n                 kl. 15:12</h4>",
            SfoWebState.CHECKED_OUT,
            None,
            time(15, 12),
            "Gået hjem kl. 15:12",
        ),
    ],
)
def test_from_html_reads_the_state_and_its_time(body, state, check_in, check_out, raw_text):
    status = SfoWebStatus.from_html(_page(body))

    assert status == SfoWebStatus(
        state=state, check_in_time=check_in, check_out_time=check_out, raw_text=raw_text
    )


def test_only_the_h4_in_the_panel_body_is_read():
    status = SfoWebStatus.from_html(_page("<h4>Gået hjem kl. 15:12</h4><p>Husk madpakke</p>"))

    assert status is not None
    assert status.raw_text == "Gået hjem kl. 15:12"
    assert status.check_out_time == time(15, 12)


def test_text_sfoweb_uses_for_something_else_keeps_its_raw_text():
    status = SfoWebStatus.from_html(_page("<h4>Syg</h4>"))

    assert status == SfoWebStatus(state=None, raw_text="Syg")


def test_an_empty_status_panel_is_a_status_without_a_state():
    assert SfoWebStatus.from_html(_page("")) == SfoWebStatus(state=None)


def test_a_page_without_a_status_panel_gives_none():
    assert SfoWebStatus.from_html("<html><body><p>Log ind</p></body></html>") is None


def test_an_impossible_time_is_left_out():
    assert SfoWebStatus.from_text("Kommet kl. 27:90") == SfoWebStatus(
        state=SfoWebState.PRESENT, raw_text="Kommet kl. 27:90"
    )


def test_the_state_reads_as_the_value_home_assistant_uses():
    assert SfoWebState.CHECKED_OUT == "checked_out"
    assert dict(SfoWebStatus.from_text("Gået hjem kl. 15:12")) == {
        "state": "checked_out",
        "check_in_time": None,
        "check_out_time": time(15, 12),
        "raw_text": "Gået hjem kl. 15:12",
        "sfoweb_child_id": None,
        "name": None,
        "aula_child_id": None,
    }
