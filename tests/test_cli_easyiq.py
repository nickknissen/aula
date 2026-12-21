from unittest.mock import AsyncMock, MagicMock

import pytest

from aula.cli._easyiq import EasyIQFamily, easyiq_per_child
from aula.http import HttpRequestError
from aula.models import Child
from aula.widgets import EasyIQChildNotInPortal

FAMILY = EasyIQFamily("2026-W09", "session-1", ["G90001", "G90002"], ["barn0001", "barn0002"])


def _child(child_id: int, user_id: str | None, institution_code: str | None = None) -> Child:
    return Child(
        id=child_id,
        profile_id=child_id + 1000,
        name=f"Barn {child_id}",
        institution_name="Skole Et",
        profile_picture="",
        user_id=user_id,
        institution_code=institution_code,
    )


async def _collect(children, read, **callbacks):
    callbacks = {"on_not_in_portal": MagicMock(), "on_error": MagicMock(), **callbacks}
    return [
        (child.id, items)
        async for child, items in easyiq_per_child(children, read, FAMILY, **callbacks)
    ]


@pytest.mark.asyncio
async def test_reads_each_child_at_its_own_institution():
    read = AsyncMock(side_effect=[["a"], ["b"]])

    result = await _collect([_child(1, "barn0001", "G90002"), _child(2, "barn0002")], read)

    assert result == [(1, ["a"]), (2, ["b"])]
    first, second = read.await_args_list
    assert first.args == ("2026-W09", "session-1", ["G90002"], "barn0001")
    assert first.kwargs == {
        "child_profile_id": "1",
        "all_child_user_ids": ["barn0001", "barn0002"],
        "all_institution_filter": ["G90001", "G90002"],
    }
    assert second.args[2] == ["G90001", "G90002"]


@pytest.mark.asyncio
async def test_skips_a_child_without_a_unilogin():
    read = AsyncMock(return_value=["a"])

    result = await _collect([_child(1, None), _child(2, "barn0002")], read)

    assert result == [(2, ["a"])]
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_reports_a_missing_identity_and_an_error_and_carries_on():
    failure = HttpRequestError("down", 503)
    read = AsyncMock(side_effect=[EasyIQChildNotInPortal("no"), failure, ["c"]])
    not_in_portal, on_error = MagicMock(), MagicMock()
    children = [_child(1, "barn0001"), _child(2, "barn0002"), _child(3, "barn0003")]

    result = await _collect(children, read, on_not_in_portal=not_in_portal, on_error=on_error)

    assert result == [(3, ["c"])]
    not_in_portal.assert_called_once_with(children[0])
    on_error.assert_called_once_with(children[1], failure)
