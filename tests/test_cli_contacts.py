"""Aula sends contact details for alias profiles that its own contacts page hides."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from aula.cli.school import contacts
from tests.cli_support import patch_get_client

ALIAS_PHONE = "10000009"
ALIAS_EMAIL = "alias@example.com"


def _alias(role, **extra):
    return {
        "id": 9,
        "fullName": "Alias-fornavn Alias-efternavn",
        "firstName": "Alias-fornavn",
        "role": role,
        "alias": False,
        "mobilePhoneNumber": ALIAS_PHONE,
        "email": ALIAS_EMAIL,
        "address": {"street": "Ukendt", "postalCode": 1000, "postalDistrict": "Testby"},
        **extra,
    }


CHILD_WITH_ALIAS_GUARDIAN = {
    "id": 1,
    "fullName": "Barn Et",
    "role": "child",
    "metadata": "3.1",
    "relations": [
        _alias("guardian", relation="Mor"),
        {
            "id": 2,
            "fullName": "Værge Far",
            "role": "guardian",
            "relation": "Far",
            "mobilePhoneNumber": "10000001",
        },
    ],
}


@pytest.fixture
def client(monkeypatch):
    fake = MagicMock()
    fake.get_contact_list = AsyncMock(return_value=[CHILD_WITH_ALIAS_GUARDIAN])
    fake.get_contact_parents = AsyncMock(return_value=[_alias("guardian")])
    fake.__aenter__ = AsyncMock(return_value=fake)
    fake.__aexit__ = AsyncMock(return_value=False)
    patch_get_client(monkeypatch, AsyncMock(return_value=fake))
    return fake


def _invoke(args, output_format):
    return CliRunner().invoke(contacts, args, obj={"OUTPUT_FORMAT": output_format})


@pytest.mark.parametrize("output_format", ["text", "json"])
@pytest.mark.parametrize(
    "args",
    [["--group-id", "5", "--profile-type", "child"], ["--parents"]],
    ids=["group", "parents"],
)
def test_alias_contact_details_are_not_shown(client, args, output_format):
    result = _invoke(args, output_format)

    assert result.exit_code == 0, result.output
    assert ALIAS_PHONE not in result.output
    assert ALIAS_EMAIL not in result.output
    assert "Ukendt" not in result.output


def test_other_guardians_keep_their_details(client):
    result = _invoke(["--group-id", "5", "--profile-type", "child"], "json")

    rows = json.loads(result.output)
    far = next(r for r in rows[0]["relations"] if r["fullName"] == "Værge Far")
    assert far["mobilePhoneNumber"] == "10000001"
