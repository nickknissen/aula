from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from ..models import Child
from ..widgets import EasyIQChildNotInPortal
from ._helpers import EASYIQ_ERRORS, _child_institution_filter


class _EasyIQRead[T](Protocol):
    def __call__(
        self,
        week: str,
        session_uuid: str,
        institution_filter: list[str],
        child_id: str,
        *,
        child_profile_id: str,
        all_child_user_ids: list[str],
        all_institution_filter: list[str],
    ) -> Awaitable[list[T]]: ...


@dataclass(frozen=True)
class EasyIQFamily:
    """What every child's EasyIQ read shares: the week, the widget session and the family."""

    week: str
    session_uuid: str
    institution_filter: list[str]
    all_child_user_ids: list[str]


async def easyiq_per_child[T](
    children: Iterable[Child],
    read: _EasyIQRead[T],
    family: EasyIQFamily,
    *,
    on_not_in_portal: Callable[[Child], None],
    on_error: Callable[[Child, Exception], None],
) -> AsyncIterator[tuple[Child, list[T]]]:
    """Read each child with a UniLogin at the child's own institution, one child at a time."""
    for child in children:
        if not child.user_id:
            continue
        try:
            items = await read(
                family.week,
                family.session_uuid,
                _child_institution_filter(child, family.institution_filter),
                child.user_id,
                child_profile_id=str(child.id),
                all_child_user_ids=family.all_child_user_ids,
                all_institution_filter=family.institution_filter,
            )
        except EasyIQChildNotInPortal:
            on_not_in_portal(child)
            continue
        except EASYIQ_ERRORS as e:
            on_error(child, e)
            continue
        yield child, items
