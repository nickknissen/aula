"""Tests for aula.models.unconfirmed."""

import asyncio

import pytest

from aula.models.unconfirmed import (
    UnconfirmedKind,
    UnconfirmedShape,
    collect_unconfirmed,
    payload_shape,
    report_unconfirmed,
    shareable_code,
)


class TestPayloadShape:
    def test_keeps_keys_and_replaces_values_with_their_type(self):
        payload = {
            "name": "Barn Et",
            "id": 1000001,
            "ratio": 0.5,
            "active": True,
            "note": None,
            "group": {"title": "Skole Et"},
        }

        assert payload_shape(payload) == {
            "name": "str",
            "id": "int",
            "ratio": "float",
            "active": "bool",
            "note": "null",
            "group": {"title": "str"},
        }

    def test_a_list_is_shown_by_its_first_item(self):
        assert payload_shape([{"name": "Barn Et"}, {"name": "Barn To"}]) == [{"name": "str"}]
        assert payload_shape([]) == []

    def test_a_key_that_is_not_a_field_name_is_hidden(self):
        """Some answers key an object by id, date or name."""
        shape = payload_shape({"1000001": 1, "2026-12-21": 2, "Barn Et": 3})

        assert shape == {"<key>": "int"}

    def test_depth_is_capped(self):
        deep = {"a": {"b": {"c": {"d": {"e": 1}}}}}

        assert payload_shape(deep) == {"a": {"b": {"c": {"d": "object"}}}}

    def test_a_bare_value_becomes_its_type(self):
        assert payload_shape("<html>Barn Et</html>") == "str"


class TestShareableCode:
    @pytest.mark.parametrize("value", [11, -1, "AutoReply", "system_message"])
    def test_a_code_is_kept(self, value):
        assert shareable_code(value) == value

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("Barn Et", "str"),
            ("barn0001@example.dk", "str"),
            (1000001, "int"),
            (True, "bool"),
            ({"x": 1}, {"x": "int"}),
        ],
    )
    def test_anything_else_is_replaced_by_its_shape(self, value, expected):
        assert shareable_code(value) == expected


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
