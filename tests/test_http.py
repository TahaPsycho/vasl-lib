import pytest
from conftest import FakeResponse, FakeSession

from vasl.errors import AuthenticationError, ServerError
from vasl.http import BearerAuth, Transport


def test_get_retries_rate_limit_then_succeeds():
    session = FakeSession(
        [
            FakeResponse(
                429,
                {"error": {"code": "rate_limit_exceeded", "message": "slow"}},
                headers={"Retry-After": "0"},
            ),
            FakeResponse(200, {"ok": True}),
        ]
    )
    transport = Transport("https://api.example/api", session=session, retries=1)

    assert transport.get("/ping") == {"ok": True}
    assert len(session.calls) == 2


def test_post_is_not_retried_on_server_error():
    session = FakeSession([FakeResponse(500, {"error": {"message": "boom"}})])
    transport = Transport("https://api.example/api", session=session, retries=3)

    with pytest.raises(ServerError):
        transport.post("/messages", json_body={"content": "hi"})

    assert len(session.calls) == 1, "POST must never be replayed automatically"


def test_auth_preflight_fails_before_any_request():
    session = FakeSession([])

    def require_auth():
        raise AuthenticationError("missing token")

    transport = Transport(
        "https://api.example/api", session=session, require_auth=require_auth
    )

    with pytest.raises(AuthenticationError):
        transport.get("/profile")

    assert session.calls == []


def test_public_request_skips_the_auth_preflight():
    session = FakeSession([FakeResponse(200, {"ok": True})])

    def require_auth():  # pragma: no cover - must not run
        raise AssertionError("preflight must be skipped for auth=False")

    transport = Transport(
        "https://api.example/api", session=session, require_auth=require_auth
    )

    assert transport.post("/auth/login", json_body={}, auth=False) == {"ok": True}
    assert len(session.calls) == 1


# -- idempotent PUT/DELETE, absolute URLs, upload session cleanup ----------


def test_put_is_retried_on_rate_limit():
    session = FakeSession(
        [
            FakeResponse(
                429,
                {"error": {"code": "rate_limit_exceeded", "message": "slow"}},
                headers={"Retry-After": "0"},
            ),
            FakeResponse(200, {"ok": True}),
        ]
    )
    transport = Transport(
        "https://api.example/api", session=session, retries=1, backoff=0
    )

    assert transport.request_json("PUT", "/chat/messages", json_body={"x": 1}) == {
        "ok": True
    }
    assert len(session.calls) == 2
    assert session.calls[0]["method"] == "PUT"


def test_delete_is_retried_on_server_error():
    session = FakeSession(
        [FakeResponse(500, {"error": {"message": "boom"}}), FakeResponse(204, None)]
    )
    transport = Transport(
        "https://api.example/api", session=session, retries=1, backoff=0
    )

    assert transport.delete("/chat/messages/m1") is None
    assert len(session.calls) == 2


def test_absolute_url_is_not_prefixed_and_signs_its_own_path():
    session = FakeSession([FakeResponse(200, {"ok": True})])
    transport = Transport(
        "https://api.example/api/v1",
        auth=None,
        session=session,
    )

    assert transport._url("https://cdn.example/x?a=1") == "https://cdn.example/x?a=1"
    assert transport._wire_path("https://cdn.example/x?a=1") == "/x?a=1"
    assert transport._wire_path("/me?b=2") == "/api/v1/me?b=2"


def test_put_object_closes_a_temporary_session(monkeypatch):
    closed = []

    class RecordingSession:
        def put(self, url, **kwargs):
            return FakeResponse(200, {})

        def close(self):
            closed.append(True)

    monkeypatch.setattr("vasl.http.requests.Session", RecordingSession)
    from vasl.http import put_object

    assert put_object("https://storage.example/x", b"data", "audio/mpeg") == 200
    assert closed == [True]


def test_put_object_leaves_an_injected_session_open():
    closed = []

    class RecordingSession:
        def put(self, url, **kwargs):
            return FakeResponse(200, {})

        def close(self):
            closed.append(True)

    from vasl.http import put_object

    put_object(
        "https://storage.example/x",
        b"data",
        "audio/mpeg",
        session=RecordingSession(),
    )
    assert closed == []


def test_signed_absolute_url_signature_covers_its_own_path():
    import hashlib
    import hmac
    from urllib.parse import urlsplit

    from vasl.http import SignedAuth
    from vasl.signing import canonical_string

    session = FakeSession([FakeResponse(200, {"ok": True})])
    transport = Transport(
        "https://api.example/api/v1",
        auth=SignedAuth("vsk_live_abc_secret"),
        session=session,
    )
    transport.get("https://cdn.example/x?a=1")

    call = session.calls[0]
    assert call["url"] == "https://cdn.example/x?a=1"
    headers = call["headers"]
    base = canonical_string(
        "GET",
        urlsplit(call["url"]).path + "?a=1",
        b"",
        headers["X-Vasl-Timestamp"],
        headers["X-Vasl-Nonce"],
    )
    expected = "v1=" + hmac.new(b"secret", base.encode(), hashlib.sha256).hexdigest()
    assert headers["X-Vasl-Signature"] == expected


# -- network resilience: 429 replay, jitter, pacing, logs and auth refresh ---


def test_post_is_retried_once_on_rate_limit():
    session = FakeSession(
        [
            FakeResponse(
                429,
                {"error": {"code": "rate_limit_exceeded", "message": "slow"}},
                headers={"Retry-After": "0"},
            ),
            FakeResponse(200, {"ok": True}),
        ]
    )
    transport = Transport(
        "https://api.example/api", session=session, retries=1, backoff=0
    )

    assert transport.post("/messages", json_body={"content": "hi"}) == {"ok": True}
    assert len(session.calls) == 2
    assert session.calls[0]["method"] == "POST"


def test_post_is_not_retried_on_service_unavailable():
    session = FakeSession(
        [FakeResponse(503, {"error": {"code": "unavailable", "message": "later"}})]
    )
    transport = Transport(
        "https://api.example/api", session=session, retries=3, backoff=0
    )

    with pytest.raises(ServerError):
        transport.post("/messages", json_body={"content": "hi"})

    assert len(session.calls) == 1


def test_backoff_adds_jitter_and_retry_after_does_not(monkeypatch):
    delays = []
    monkeypatch.setattr("vasl.http.time.sleep", lambda seconds: delays.append(seconds))
    monkeypatch.setattr("vasl.http.random.uniform", lambda low, high: high / 2)
    session = FakeSession(
        [
            FakeResponse(500, {"error": {"message": "boom"}}),
            FakeResponse(500, {"error": {"message": "boom"}}),
            FakeResponse(200, {"ok": True}),
        ]
    )
    transport = Transport(
        "https://api.example/api",
        session=session,
        retries=2,
        backoff=1.0,
        jitter=0.5,
    )

    assert transport.get("/ping") == {"ok": True}
    # 1 + 25% and 2 + 25% of the exponential delay (uniform returns high/2).
    assert delays == [1.25, 2.5]

    calls = []
    monkeypatch.setattr(
        "vasl.http.random.uniform", lambda low, high: calls.append(1) or 0
    )
    session = FakeSession(
        [
            FakeResponse(429, {}, headers={"Retry-After": "1"}),
            FakeResponse(200, {"ok": True}),
        ]
    )
    transport = Transport(
        "https://api.example/api", session=session, retries=1, backoff=1.0
    )

    assert transport.get("/ping") == {"ok": True}
    assert calls == [], "Retry-After must be honoured without jitter"


def test_min_interval_paces_requests_and_skips_the_first_wait(monkeypatch):
    clock = {"now": 100.0}
    sleeps = []

    def monotonic():
        return clock["now"]

    def sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr("vasl.http.time.monotonic", monotonic)
    monkeypatch.setattr("vasl.http.time.sleep", sleep)
    session = FakeSession([FakeResponse(200, {"ok": 1}), FakeResponse(200, {"ok": 2})])
    transport = Transport("https://api.example/api", session=session, min_interval=0.5)

    assert transport.get("/one") == {"ok": 1}
    assert sleeps == [], "the first request should not wait"
    assert transport.get("/two") == {"ok": 2}
    assert sleeps == [0.5]


def test_structured_log_includes_request_id_and_no_token():
    events = []
    session = FakeSession(
        [FakeResponse(200, {"ok": True}, headers={"X-Request-Id": "req-abc-123"})]
    )
    transport = Transport(
        "https://api.example/api",
        auth=BearerAuth("very-secret-token"),
        session=session,
        log=events.append,
    )

    assert transport.get("/ping") == {"ok": True}
    event = events[-1]
    assert event["event"] == "http_response"
    assert event["method"] == "GET"
    assert event["path"] == "/ping"
    assert event["status"] == 200
    assert event["attempt"] == 1
    assert event["request_id"] == "req-abc-123"
    assert isinstance(event["duration_ms"], int)
    assert "very-secret-token" not in repr(events)


def test_auth_error_hook_refreshes_and_replays_once():
    auth = BearerAuth("old-token")
    refreshes = []

    def refresh(stale_token):
        refreshes.append(stale_token)
        auth.token = "new-token"
        return True

    session = FakeSession(
        [
            FakeResponse(
                401, {"error": {"code": "INVALID_TOKEN", "message": "expired"}}
            ),
            FakeResponse(200, {"ok": True}),
        ]
    )
    transport = Transport(
        "https://api.example/api",
        auth=auth,
        session=session,
        retries=0,
        on_auth_error=refresh,
    )

    assert transport.get("/me") == {"ok": True}
    assert refreshes == ["old-token"]
    assert session.calls[0]["headers"]["Authorization"] == "Bearer old-token"
    assert session.calls[1]["headers"]["Authorization"] == "Bearer new-token"
