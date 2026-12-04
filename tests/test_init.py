"""Tests for the names the aula package exports."""

import aula
import aula.auth
from aula import (
    AulaAuthenticationError,
    AulaLoginRequiredError,
    AulaRefreshTokenConflictError,
    authenticate_and_create_client,
)
from aula.auth.mitid_client import refresh_tokens
from aula.auth_flow import authenticate_and_create_client as auth_flow_entry_point


def test_exports_refresh_tokens_from_aula_and_aula_auth():
    assert aula.refresh_tokens is aula.auth.refresh_tokens is refresh_tokens
    assert "refresh_tokens" in aula.__all__
    assert "refresh_tokens" in aula.auth.__all__


def test_exports_login_required_error_and_entry_point():
    assert issubclass(AulaLoginRequiredError, AulaAuthenticationError)
    assert authenticate_and_create_client is auth_flow_entry_point


def test_exports_refresh_token_conflict_error():
    assert issubclass(AulaRefreshTokenConflictError, AulaAuthenticationError)
    assert not issubclass(AulaRefreshTokenConflictError, AulaLoginRequiredError)
