"""Tests for aula.models.unconfirmed."""

import asyncio

import pytest

from aula.models.unconfirmed import (
    UnconfirmedKind,
    UnconfirmedShape,
    collect_unconfirmed,
    report_unconfirmed,
    shareable,
)


class TestShareable:
    def test_keeps_what_cannot_identify_anyone(self):
        payload = {
            "itemType": 8,
            "count": 3,
            "ratio": 0.5,
            "active": True,
            "note": None,
            "messageType": "SystemForward",
            "ErrorDescription": "Not licensed",
        }

        assert shareable(payload) == payload

    def test_masks_text_ids_and_large_numbers(self):
        payload = {
            "name": "Barn Et",
            "id": 42,
            "institutionProfileId": 900001,
            "phone": 12345678,
            "group": {"title": "Skole Et"},
        }

        assert shareable(payload) == {
            "name": "<text, 7 characters>",
            "id": "<number>",
            "institutionProfileId": "<number>",
            "phone": "<number>",
            "group": {"title": "<text, 8 characters>"},
        }

    def test_a_date_or_time_keeps_its_format(self):
        payload = {"start": "2026-12-21T08:00:00+01:00", "time": "08:00"}

        assert shareable(payload) == {
            "start": "<text like 9999-99-99T99:99:99+99:99>",
            "time": "<text like 99:99>",
        }

    def test_safe_text_that_is_too_long_is_masked(self):
        assert shareable({"status": "x" * 81}) == {"status": "<text, 81 characters>"}

    def test_a_key_that_is_not_a_field_name_is_hidden(self):
        """Some answers key an object by id, date or name."""
        assert shareable({"1000001": True, "Barn Et": True}) == {"<key>": True}

    def test_lists_keep_their_first_items_and_say_how_many_more(self):
        sample = shareable([{"itemType": n} for n in range(12)])

        assert sample[:2] == [{"itemType": 0}, {"itemType": 1}]
        assert sample[10:] == ["<2 more items>"]

    def test_depth_is_capped(self):
        deep = {"a": {"b": {"c": {"d": {"e": {"f": {"g": 1}}}}}}}

        assert shareable(deep) == {"a": {"b": {"c": {"d": {"e": {"f": "<object, 1 keys>"}}}}}}

    def test_a_bare_value_is_masked_like_a_field(self):
        assert shareable("<html>Barn Et</html>") == "<text, 20 characters>"
        assert shareable(11, "status") == 11


class TestCollectUnconfirmed:
    def test_reports_inside_the_block_are_collected(self):
        with collect_unconfirmed() as found:
            report_unconfirmed(UnconfirmedKind.PRESENCE_STATUS, {"status": 11})

        assert found == [
            UnconfirmedShape(kind=UnconfirmedKind.PRESENCE_STATUS, sample={"status": 11})
        ]

    def test_a_report_outside_any_block_is_dropped(self):
        report_unconfirmed(UnconfirmedKind.PRESENCE_STATUS, {"status": 11})

        with collect_unconfirmed() as found:
            pass

        assert found == []

    def test_the_innermost_block_collects(self):
        with collect_unconfirmed() as outer:
            with collect_unconfirmed() as inner:
                report_unconfirmed(UnconfirmedKind.MESSAGE_TYPE, {"messageType": "X"})
            report_unconfirmed(UnconfirmedKind.WIDGET_BODY, {"source": "Y"})

        assert [shape.kind for shape in inner] == [UnconfirmedKind.MESSAGE_TYPE]
        assert [shape.kind for shape in outer] == [UnconfirmedKind.WIDGET_BODY]

    @pytest.mark.asyncio
    async def test_tasks_started_inside_the_block_report_to_it(self):
        """``asyncio.gather`` runs each call in a task with a copy of the context."""

        async def report(code: int) -> None:
            await asyncio.sleep(0)
            report_unconfirmed(UnconfirmedKind.PRESENCE_STATUS, {"status": code})

        with collect_unconfirmed() as found:
            await asyncio.gather(report(11), report(12))

        assert sorted(shape.sample["status"] for shape in found) == [11, 12]

    @pytest.mark.asyncio
    async def test_concurrent_blocks_keep_their_own_reports(self):
        async def poll(code: int) -> list[UnconfirmedShape]:
            with collect_unconfirmed() as found:
                await asyncio.sleep(0)
                report_unconfirmed(UnconfirmedKind.PRESENCE_STATUS, {"status": code})
                await asyncio.sleep(0)
            return found

        first, second = await asyncio.gather(poll(11), poll(12))

        assert [shape.sample for shape in first] == [{"status": 11}]
        assert [shape.sample for shape in second] == [{"status": 12}]
