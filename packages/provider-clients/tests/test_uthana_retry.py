"""Uthana error classification and retries, with no network.

Uthana's guidance: the client never retries on its own; a 429 or a server
outage may be resubmitted after waiting; a transport failure may already have
been accepted, so a PAID generation must not be blindly resubmitted. Free,
idempotent calls are retried here; ``create_locomotion`` never is (its caller
checks the organisation for the motion first).
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from ptv_providers import UthanaClient, UthanaClientError, backoff_seconds, classify_error


class _ApiError(Exception):
    """Shape of ``uthana.UthanaError``: status, api message, kind."""

    def __init__(self, status_code: int, message: str, kind: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.api_message = message
        self.kind = kind


def test_transport_failures_are_transient_and_uncertain():
    req = httpx.Request("POST", "https://uthana.com/graphql")
    assert classify_error(httpx.ConnectError("refused", request=req)) == (True, True)
    assert classify_error(httpx.ReadTimeout("slow", request=req)) == (True, True)
    assert classify_error(_ApiError(200, "receipt unreadable", kind="uncertain")) == (True, True)


def test_rate_limit_and_server_errors_are_transient():
    assert classify_error(_ApiError(429, "job_limit_exceeded")) == (True, False)
    assert classify_error(_ApiError(503, "Service Unavailable")) == (True, False)


def test_the_connection_error_from_the_rescue_mission_run_is_transient():
    text = ("Uthana API error 400: GraphQL errors: [{'message': \"('connection aborted.', "
            "connectionreseterror(104, 'connection reset by peer'))\", 'type': 'ConnectionError'}]")
    transient, _ = classify_error(_ApiError(400, text, kind="graphql"))
    assert transient


def test_validation_errors_are_permanent():
    assert classify_error(_ApiError(400, "Unknown style_id 'flying_kick'", kind="graphql")) == (False, False)
    assert classify_error(_ApiError(401, "Unauthorized", kind="http")) == (False, False)


def test_backoff_grows_and_is_capped():
    assert 5.0 <= backoff_seconds(1, 5.0) <= 6.0
    assert 15.0 <= backoff_seconds(2, 5.0) <= 18.0
    assert backoff_seconds(6, 5.0) <= 72.0


def _client(sdk, sleeps):
    return UthanaClient("test-key", sdk=sdk, max_attempts=3, retry_base_s=5.0,
                        sleep=sleeps.append)


def _sdk(**motions):
    return SimpleNamespace(motions=SimpleNamespace(**motions))


def test_free_calls_are_retried_after_a_transient_failure():
    req = httpx.Request("POST", "https://uthana.com/graphql")
    attempts = {"n": 0}

    def list_sync():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise httpx.ConnectError("reset", request=req)
        return [{"id": "m1", "name": "walk"}]

    sleeps: list[float] = []
    out = _client(_sdk(list_sync=list_sync), sleeps).list_motions()
    assert [m.motion_id for m in out] == ["m1"]
    assert attempts["n"] == 3 and len(sleeps) == 2


def test_free_calls_stop_after_max_attempts():
    def list_sync():
        raise _ApiError(503, "Service Unavailable")

    sleeps: list[float] = []
    with pytest.raises(UthanaClientError) as excinfo:
        _client(_sdk(list_sync=list_sync), sleeps).list_motions()
    assert excinfo.value.transient
    assert len(sleeps) == 2


def test_permanent_errors_are_not_retried():
    calls = {"n": 0}

    def get_sync(motion_id):
        calls["n"] += 1
        raise _ApiError(404, "Motion not found")

    sleeps: list[float] = []
    with pytest.raises(UthanaClientError):
        _client(_sdk(get_sync=get_sync), sleeps).get_motion("m1")
    assert calls["n"] == 1 and sleeps == []


def test_paid_generation_is_never_retried_by_the_client():
    req = httpx.Request("POST", "https://uthana.com/graphql")
    calls = {"n": 0}

    def create_locomotion_sync(*a, **k):
        calls["n"] += 1
        raise httpx.ReadTimeout("no reply", request=req)

    sleeps: list[float] = []
    client = _client(_sdk(create_locomotion_sync=create_locomotion_sync), sleeps)
    with pytest.raises(UthanaClientError) as excinfo:
        client.create_locomotion("cA", strides=5, move_speed=1.4,
                                 style_id="neutral_male_a", travel_angle=0.0)
    assert calls["n"] == 1 and sleeps == []
    assert excinfo.value.transient and excinfo.value.uncertain
