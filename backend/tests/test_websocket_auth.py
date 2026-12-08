"""The /ws endpoint must refuse every connection that lacks a valid ACCESS token.

The server closes the socket with code 4001 (our own "unauthorised" code) before any
data is sent. These tests also guard against framework upgrades changing how a
WebSocket that is closed before being accepted behaves.
"""

from datetime import timedelta

import pytest
from starlette.websockets import WebSocketDisconnect

from app.core.security import create_access_token, create_refresh_token


def _assert_rejected(client, token: str) -> None:
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"/ws?token={token}"):
            pass
    assert excinfo.value.code == 4001


def test_garbage_token_is_rejected(client):
    _assert_rejected(client, "not.a.token")


def test_refresh_token_is_rejected(client):
    # Refresh tokens are for /auth/refresh only, never for opening a live connection.
    _assert_rejected(client, create_refresh_token({"sub": "1"}))


def test_expired_token_is_rejected(client):
    _assert_rejected(client, create_access_token({"sub": "1"}, timedelta(seconds=-5)))


def test_token_for_unknown_user_is_rejected(client):
    _assert_rejected(client, create_access_token({"sub": "999999"}))
