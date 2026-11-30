"""sfoweb:status shows each child's SFO status by its Aula name, and the same as JSON."""

import json
from datetime import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from aula.cli._helpers import _WIDGET_ID_CACHE
from aula.cli.widgets import sfoweb_status
from aula.models import Child, Profile, SfoWebState, SfoWebStatus
from aula.widgets import SfoWebNotSignedIn
from tests.cli_support import patch_get_client


def _child(child_id, name):
    return Child.from_dict(
        {
            "id": child_id,
            "profileId": child_id + 100,
            "name": name,
            "userId": f"login-{child_id}",
            "institutionProfile": {"institutionCode": "school-1"},
        }
    )


STATUSES = {
    "11111111": SfoWebStatus(
        state=SfoWebState.CHECKED_OUT,
        check_out_time=time(15, 12),
        raw_text="Gået hjem kl. 15:12",
        sfoweb_child_id="11111111",
        name="Alpha Testbarn",
        aula_child_id=1,
    ),
    "22222222": SfoWebStatus(
        state=SfoWebState.PRESENT,
        check_in_time=time(7, 40),
        raw_text="Kommet kl. 07:40",
        sfoweb_child_id="22222222",
        name="Gamma Testbarn",
        aula_child_id=None,
    ),
}


@pytest.fixture
def client(monkeypatch):
    _WIDGET_ID_CACHE.clear()
    fake = MagicMock()
    fake.get_profile = AsyncMock(
        return_value=Profile(
            profile_id=1,
            display_name="Guardian",
            children=[_child(1, "Alpha Testbarn"), _child(2, "Beta Testbarn")],
        )
    )
    fake.get_profile_context = AsyncMock(return_value={"data": {"userId": "guardian-login"}})
    fake.get_widgets = AsyncMock(return_value=[MagicMock(widget_id="0053")])
    fake.widgets.get_sfoweb_children_status = AsyncMock(return_value=STATUSES)
    fake.__aenter__ = AsyncMock(return_value=fake)
    fake.__aexit__ = AsyncMock(return_value=False)
    patch_get_client(monkeypatch, AsyncMock(return_value=fake))
    yield fake
    _WIDGET_ID_CACHE.clear()


def _invoke(output_format="text"):
    return CliRunner().invoke(sfoweb_status, [], obj={"OUTPUT_FORMAT": output_format})


def test_command_shows_each_child_by_its_aula_name(client):
    result = _invoke()

    assert result.exit_code == 0, result.output
    [call] = client.widgets.get_sfoweb_children_status.await_args_list
    context, children = call.args
    assert context.child_filter == ["login-1", "login-2"]
    assert [child.id for child in children] == [1, 2]
    assert "Alpha Testbarn" in result.output
    assert "Gået hjem kl. 15:12" in result.output
    assert "Checked out: 15:12" in result.output
    assert "Gamma Testbarn" in result.output
    assert "Checked in: 07:40" in result.output
    assert "not matched" in result.output


def test_json_output_carries_the_state_and_times(client):
    result = _invoke("json")

    assert result.exit_code == 0, result.output
    first, second = json.loads(result.output)
    assert first == {
        "state": "checked_out",
        "check_in_time": None,
        "check_out_time": "15:12:00",
        "raw_text": "Gået hjem kl. 15:12",
        "sfoweb_child_id": "11111111",
        "name": "Alpha Testbarn",
        "aula_child_id": 1,
    }
    assert (second["state"], second["check_in_time"]) == ("present", "07:40:00")


def test_a_failed_sign_on_is_reported_not_raised(client):
    client.widgets.get_sfoweb_children_status.side_effect = SfoWebNotSignedIn("no page")

    result = _invoke()

    assert result.exit_code == 0
    assert "fetching SFOweb status" in result.output


def test_a_missing_widget_stops_before_any_sfoweb_call(client):
    client.get_widgets.return_value = []

    _invoke()

    client.widgets.get_sfoweb_children_status.assert_not_awaited()
