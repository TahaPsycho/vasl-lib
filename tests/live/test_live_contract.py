"""Opt-in live contract smoke tests.

Skipped by default so the public CI never touches the network. Run with real
credentials in the environment:

    VASL_LIVE_TESTS=1 VASL_LIVE_TOKEN=eyJ... pytest -m live
    VASL_LIVE_TESTS=1 VASL_LIVE_API_KEY=vsk_live_... pytest -m live

Every call here is read-only. Secrets are read from the environment only and
are never printed or stored in the repository.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from vasl import AsyncRealtime, AsyncSessionClient, DevClient, SessionClient

LIVE = os.environ.get("VASL_LIVE_TESTS", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not LIVE,
        reason="live contract tests are opt-in; set VASL_LIVE_TESTS=1",
    ),
]


def _env(*names):
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    pytest.skip(f"missing credentials: set {' or '.join(names)}")


def _assert_profile(profile):
    assert isinstance(profile, dict), "profile must answer a JSON object"
    assert any(
        key in profile for key in ("displayName", "username", "userId", "_id", "id")
    ), "profile lost its identity fields"


@pytest.fixture(scope="module")
def dev_client():
    key = _env("VASL_LIVE_API_KEY", "VASL_API_KEY")
    with DevClient(key, retries=1) as client:
        yield client


@pytest.fixture(scope="module")
def session_client():
    token = _env("VASL_LIVE_TOKEN", "VASL_TOKEN")
    client = SessionClient(token, retries=1, min_interval=0.5)
    try:
        yield client
    finally:
        client.close()


def test_devapi_health_contract(dev_client):
    payload = dev_client.health()
    assert isinstance(payload, dict), "health must answer a JSON object"


def test_devapi_me_contract(dev_client):
    payload = dev_client.me()
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    assert isinstance(data, dict), "me must answer a JSON object"
    assert "level" in data or "scopes" in data, "me lost its identity fields"


def test_session_token_is_accepted(session_client):
    payload = session_client.auth_session()
    assert isinstance(payload, dict), "auth/session must answer a JSON object"


def test_session_profile_contract(session_client):
    _assert_profile(session_client.me())


def test_async_session_live_contract():
    """Real ``httpx.AsyncClient`` path: read-only auth check and profile."""

    pytest.importorskip("httpx")
    token = _env("VASL_LIVE_TOKEN", "VASL_TOKEN")

    async def run():
        async with AsyncSessionClient(token, retries=1, min_interval=0.5) as client:
            payload = await client.auth_session()
            assert isinstance(payload, dict), "auth/session must answer a JSON object"
            _assert_profile(await client.me())

    asyncio.run(run())


def test_async_realtime_live_connect():
    """Real ``socketio.AsyncClient`` path: connect, wait for ready, close."""

    pytest.importorskip("socketio")
    token = _env("VASL_LIVE_TOKEN", "VASL_TOKEN")

    async def run():
        async with AsyncRealtime(token, connect_timeout=20.0, send_gap=0.5) as rt:
            assert rt.connected, "socket must report connected"
            assert rt.sid, "connect must assign a socket id"

    asyncio.run(run())
