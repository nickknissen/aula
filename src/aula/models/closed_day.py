import datetime
from dataclasses import dataclass, field
from typing import Any

from .base import AulaDataClass


@dataclass
class ClosedDay(AulaDataClass):
    """A period an institution is closed, such as a holiday. Both dates are included."""

    institution_code: str
    start_date: datetime.date
    end_date: datetime.date
    name: str = ""
    id: int | None = None
    _raw: dict[str, Any] | None = field(default=None, repr=False)

    def overlaps(self, first: datetime.date, last: datetime.date) -> bool:
        """Whether any day from ``first`` to ``last``, both included, is closed."""
        return self.start_date <= last and first <= self.end_date

    @classmethod
    def from_dict(cls, data: dict[str, Any], institution_code: str) -> ClosedDay:
        return cls(
            _raw=data,
            institution_code=institution_code,
            start_date=datetime.date.fromisoformat(data["startDate"]),
            end_date=datetime.date.fromisoformat(data["endDate"]),
            name=data.get("name") or "",
            id=data.get("id"),
        )
