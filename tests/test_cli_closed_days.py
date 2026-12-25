"""The summaries show a closed day as closed, though Aula still sends planned times for it."""

import datetime
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from aula.cli.daily_summary import daily_summary
from aula.cli.weekly_summary import weekly_summary
from aula.http import HttpRequestError
from aula.models import (
    Child,
    ClosedDay,
    DailyOverview,
    DayTemplate,
    PresenceWeekTemplate,
    Profile,
)
from tests.cli_support import patch_get_client

FRIDAY = ["--date", "2026-12-25"]
WEEK = ["--week", "2026-W52"]


def _child(child_id, name, institution_code):
    return Child(
        id=child_id,
        profile_id=child_id + 1000,
        name=name,
        institution_name="Skole Et",
        profile_picture="",
        user_id=f"barn000{child_id}",
        institution_code=institution_code,
    )


def _template(child):
    day = DayTemplate(by_date="2026-12-25", entry_time="08:00:00", exit_time="15:00:00")
    return PresenceWeekTemplate(institution_profile=child, day_templates=[day])


@pytest.fixture
def client(monkeypatch):
    children = [_child(1, "Barn Et", "G90001"), _child(2, "Barn To", "G90002")]
    client = MagicMock()
    client.get_profile = AsyncMock(
        return_value=Profile(profile_id=1, display_name="Værge Et", children=children)
    )
    client.get_profile_context = AsyncMock(return_value={"data": {"userId": "guardian"}})
    client.get_presence_templates = AsyncMock(return_value=[_template(c) for c in children])
    client.get_daily_overview = AsyncMock(return_value=DailyOverview())
    client.get_calendar_events = AsyncMock(return_value=[])
    client.get_message_threads = AsyncMock(return_value=[])
    client.get_widgets = AsyncMock(return_value=[])
    client.get_closed_days = AsyncMock(return_value=[_christmas("G90001")])
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    patch_get_client(monkeypatch, AsyncMock(return_value=client))
    return client


def _christmas(institution_code):
    return ClosedDay(
        institution_code=institution_code,
        start_date=datetime.date(2026, 12, 23),
        end_date=datetime.date(2027, 1, 3),
        name="Juleferie",
    )


def _run(command, args, output_format="text"):
    result = CliRunner().invoke(command, args, obj={"OUTPUT_FORMAT": output_format})
    assert result.exit_code == 0, result.output
    return result.output


def test_daily_summary_shows_closed_instead_of_the_plan(client):
    first, second = _run(daily_summary, FRIDAY).split("Barn Et")[1].split("Barn To")

    assert "- Closed: Juleferie" in first
    assert "Planned entry" not in first
    assert "Closed" not in second
    assert "- Planned entry: 08:00:00" in second


def test_daily_summary_json_keeps_the_plan_and_adds_the_closure(client):
    first, second = json.loads(_run(daily_summary, FRIDAY, "json"))["status"]

    assert first["closed"]["name"] == "Juleferie"
    assert first["presence_template"]["entry_time"] == "08:00:00"
    assert "closed" not in second


def test_daily_summary_ignores_a_closure_on_other_days(client):
    output = _run(daily_summary, ["--date", "2026-12-22"])

    assert "Closed" not in output


@pytest.mark.parametrize(("command", "args"), [(daily_summary, FRIDAY), (weekly_summary, WEEK)])
def test_summaries_survive_a_failed_read(client, command, args):
    client.get_closed_days.side_effect = HttpRequestError("Forbidden", 403)

    assert "Closed" not in _run(command, args)


def test_weekly_summary_names_the_child_whose_institution_is_closed(client):
    output = _run(weekly_summary, WEEK)

    assert output.count("- Closed for Barn Et: Juleferie") == 3
    assert output.count("- (no events)") == 2


def test_weekly_summary_leaves_out_names_when_every_child_is_affected(client):
    client.get_closed_days.return_value = [_christmas("G90001")]

    output = _run(weekly_summary, [*WEEK, "--child", "Barn Et"])

    assert output.count("- Closed: Juleferie") == 3


def test_weekly_summary_json_lists_only_closures_that_week(client):
    assert len(json.loads(_run(weekly_summary, WEEK, "json"))["closed_days"]) == 1
    assert json.loads(_run(weekly_summary, ["--week", "2026-W50"], "json"))["closed_days"] == []
