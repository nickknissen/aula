"""Aula fills in 05:00 and 23:59 for a day without a plan. The commands leave them out."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from aula.cli.daily_summary import ChildDay, _print_child_day
from aula.cli.presence import overview, presence_templates
from aula.models import Child, DailyOverview, DayTemplate, PresenceWeekTemplate, Profile
from tests.cli_support import patch_get_client

PLACEHOLDER = {
    "entry_time": "05:00:00",
    "exit_time": "23:59:00",
    "is_default_entry_time": True,
    "is_default_exit_time": True,
}
CHILD = Child(
    id=1, profile_id=1001, name="Barn Et", institution_name="Skole Et", profile_picture=""
)


@pytest.fixture
def client(monkeypatch):
    client = MagicMock()
    client.get_profile = AsyncMock(
        return_value=Profile(profile_id=1, display_name="Værge Et", children=[CHILD])
    )
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    patch_get_client(monkeypatch, AsyncMock(return_value=client))
    return client


def _run(command):
    result = CliRunner().invoke(command, [], obj={"OUTPUT_FORMAT": "text"})
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize("model", [DailyOverview, DayTemplate])
def test_planned_times_leave_out_placeholders(model):
    unplanned = model(**PLACEHOLDER)
    half_planned = model(**{**PLACEHOLDER, "is_default_exit_time": False})

    assert (unplanned.planned_entry_time, unplanned.planned_exit_time) == (None, None)
    assert (half_planned.planned_entry_time, half_planned.planned_exit_time) == (None, "23:59:00")


def test_overview_leaves_out_placeholders(client):
    client.get_daily_overview = AsyncMock(return_value=DailyOverview(**PLACEHOLDER))

    output = _run(overview)

    assert "No additional details." in output
    assert "05:00" not in output


def test_overview_shows_planned_times(client):
    client.get_daily_overview = AsyncMock(
        return_value=DailyOverview(entry_time="08:00:00", exit_time="15:00:00")
    )

    output = _run(overview)

    assert "Entry: 08:00:00" in output
    assert "Exit: 15:00:00" in output


def test_presence_templates_keep_the_pickup_person_without_times(client):
    day = DayTemplate(by_date="2026-11-23", exit_with="Værge Et", **PLACEHOLDER)
    client.get_presence_templates = AsyncMock(
        return_value=[PresenceWeekTemplate(day_templates=[day])]
    )

    output = _run(presence_templates)

    assert "Picked up by: Værge Et" in output
    assert "05:00" not in output


def test_daily_summary_uses_the_plan_when_the_overview_has_placeholders(capsys):
    _print_child_day(
        ChildDay(
            CHILD,
            DailyOverview(**PLACEHOLDER),
            DayTemplate(entry_time="08:00:00", exit_time="23:59:00", is_default_exit_time=True),
        )
    )

    output = capsys.readouterr().out
    assert "- Planned entry: 08:00:00" in output
    assert "05:00" not in output
    assert "23:59" not in output
