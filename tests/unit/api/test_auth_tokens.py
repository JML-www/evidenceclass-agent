"""Signed bearer tokens must expire and reject tampering."""

from __future__ import annotations

import time
from uuid import uuid4

import pytest

from apps.api.auth import TokenService


def test_token_round_trip_and_workspace_carried():
    service = TokenService("unit-test-secret", ttl_seconds=3600)
    user_id = uuid4()
    workspace_id = uuid4()
    token = service.issue(user_id=user_id, workspace_id=workspace_id)

    claims = service.verify(token)
    assert claims["user_id"] == user_id
    assert claims["workspace_id"] == str(workspace_id)


def test_tampered_token_is_rejected():
    service = TokenService("unit-test-secret", ttl_seconds=3600)
    token = service.issue(user_id=uuid4(), workspace_id=uuid4())
    with pytest.raises(ValueError, match="invalid access token"):
        service.verify(token + "x")


def test_expired_token_is_rejected():
    service = TokenService("unit-test-secret", ttl_seconds=0)
    token = service.issue(user_id=uuid4(), workspace_id=uuid4())
    time.sleep(1.1)
    with pytest.raises(ValueError, match="invalid access token"):
        service.verify(token)
