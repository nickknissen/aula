"""Tests for aula.models.closed_day."""

from datetime import date

import pytest

from aula.models import ClosedDay
from aula.utils.json import to_json

CHRISTMAS = {"id": 1, "startDate": "2026-12-23", "endDate": "2027-01-03", "name": "Juleferie"}


@pytest.mark.parametrize(
    ("first", "last", "closed"),
    [
        (date(2026, 12, 22), date(2026, 12, 22), False),
        (date(2026, 12, 23), date(2026, 12, 23), True),
        (date(2027, 1, 3), date(2027, 1, 3), True),
        (date(2027, 1, 4), date(2027, 1, 4), False),
        (date(2026, 12, 21), date(2026, 12, 25), True),
        (date(2026, 12, 1), date(2027, 1, 31), True),
    ],
)
def test_overlaps_includes_the_first_and_last_day(first, last, closed):
    assert ClosedDay.from_dict(CHRISTMAS, "G90001").overlaps(first, last) is closed


def test_json_has_plain_dates():
    assert to_json(dict(ClosedDay.from_dict(CHRISTMAS, "G90001"))) == (
        '{"institution_code": "G90001", "start_date": "2026-12-23", '
        '"end_date": "2027-01-03", "name": "Juleferie", "id": 1}'
    )
