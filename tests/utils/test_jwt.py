"""Tests for aula.utils.jwt."""

import time

import pytest

from aula.utils.jwt import jwt_claims, jwt_expired
from tests.fakes import make_jwt


def test_jwt_claims_reads_the_payload():
    assert jwt_claims(make_jwt({"sub": "barn0001"})) == {"sub": "barn0001"}


@pytest.mark.parametrize("token", ["", "opaque", "a.b.c", "a.%%%.c", make_jwt(["not", "claims"])])
def test_jwt_claims_is_empty_for_an_unreadable_token(token):
    assert jwt_claims(token) == {}


@pytest.mark.parametrize(
    ("claims", "expired"),
    [
        pytest.param({"exp": time.time() - 60}, True, id="past"),
        pytest.param({"exp": time.time() + 3600}, False, id="future"),
        pytest.param({}, False, id="no-exp"),
        pytest.param({"exp": "yesterday"}, False, id="exp-not-a-number"),
    ],
)
def test_jwt_expired(claims, expired):
    assert jwt_expired(make_jwt(claims)) is expired
