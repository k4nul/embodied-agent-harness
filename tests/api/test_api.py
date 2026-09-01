from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import SecretStr

from eah.api import create_app
from eah.application import build_context
from eah.config import Settings
from eah.voice import MockTranscriptionProvider


@dataclass
class APIHarness:
    client: httpx.AsyncClient
    settings: Settings
    app: FastAPI


@pytest_asyncio.fixture
async def api_harness(tmp_path: Path) -> APIHarness:
    settings = Settings(
        environment="test",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'api.db'}",
        audio_max_bytes=128,
    )
    context = await build_context(
        settings, transcription=MockTranscriptionProvider("LED 켜줘", max_bytes=128)
    )
    app = create_app(settings, context=context)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield APIHarness(client, settings, app)


@pytest.mark.asyncio
async def test_health_readiness_registry_and_no_estop_reset(api_harness: APIHarness) -> None:
    client = api_harness.client
    assert (await client.get("/health")).json() == {"status": "healthy"}
    ready = await client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    capabilities = (await client.get("/api/v1/capabilities")).json()["items"]
    assert {item["id"] for item in capabilities} >= {
        "device.get_state",
        "device.set_servo_angle",
        "system.run_diagnostics",
    }
    devices = (await client.get("/api/v1/devices")).json()["items"]
    assert any(item["device_id"] == "sim-01" for item in devices)
    schema = (await client.get("/openapi.json")).json()
    assert not any("reset-estop" in path for path in schema["paths"])


@pytest.mark.asyncio
async def test_text_idempotency_and_problem_details(api_harness: APIHarness) -> None:
    client = api_harness.client
    key = str(uuid4())
    request = {
        "device_id": "sim-01",
        "text": "LED 켜줘",
        "locale": "ko-KR",
        "idempotency_key": key,
    }
    first = await client.post("/api/v1/commands/text", json=request)
    assert first.status_code == 200
    assert first.json()["status"] == "SUCCEEDED"
    duplicate = await client.post("/api/v1/commands/text", json=request)
    assert duplicate.json()["action_id"] == first.json()["action_id"]
    assert duplicate.json()["idempotent_replay"] is True
    conflicting_body = {**request, "text": "LED 꺼줘"}
    conflict = await client.post("/api/v1/commands/text", json=conflicting_body)
    assert conflict.status_code == 409
    assert conflict.json()["error_code"] == "IDEMPOTENCY_KEY_CONFLICT"
    mismatch = await client.post(
        "/api/v1/commands/text",
        json=request,
        headers={"Idempotency-Key": "different"},
    )
    assert mismatch.status_code == 400
    assert mismatch.headers["content-type"].startswith("application/problem+json")
    assert mismatch.json()["error_code"] == "IDEMPOTENCY_KEY_MISMATCH"


@pytest.mark.asyncio
async def test_motion_confirmation_and_replay_rejection(api_harness: APIHarness) -> None:
    client = api_harness.client
    requested = await client.post(
        "/api/v1/commands/text",
        json={
            "device_id": "sim-01",
            "text": "서보를 45도로 움직여",
            "idempotency_key": str(uuid4()),
        },
    )
    body = requested.json()
    assert body["status"] == "AWAITING_CONFIRMATION"
    token = body["confirmation"]["token"]
    action_id = body["action_id"]
    before = (await client.get("/api/v1/devices/sim-01/state")).json()
    assert before["servo"]["angle_deg"] == 90
    confirmed = await client.post(f"/api/v1/actions/{action_id}/confirm", json={"token": token})
    assert confirmed.json()["status"] == "SUCCEEDED"
    state = (await client.get("/api/v1/devices/sim-01/state")).json()
    assert state["servo"]["angle_deg"] == 45
    replay = await client.post(f"/api/v1/actions/{action_id}/confirm", json={"token": token})
    assert replay.status_code == 409
    assert replay.json()["error_code"] == "CONFIRMATION_REPLAYED"


@pytest.mark.asyncio
async def test_voice_pipeline_mime_size_and_duration_limits(api_harness: APIHarness) -> None:
    client = api_harness.client
    success = await client.post(
        "/api/v1/commands/voice",
        data={"device_id": "sim-01", "idempotency_key": str(uuid4())},
        files={"audio": ("sample.webm", b"voice", "audio/webm")},
    )
    assert success.status_code == 200
    assert success.json()["transcript"] == "LED 켜줘"
    unsupported = await client.post(
        "/api/v1/commands/voice",
        data={"device_id": "sim-01"},
        files={"audio": ("sample.flac", b"voice", "audio/flac")},
    )
    assert unsupported.status_code == 400
    assert unsupported.json()["error_code"] == "UNSUPPORTED_AUDIO_MIME"
    too_large = await client.post(
        "/api/v1/commands/voice",
        data={"device_id": "sim-01"},
        files={"audio": ("sample.webm", b"x" * 129, "audio/webm")},
    )
    assert too_large.status_code == 413
    assert too_large.json()["error_code"] == "AUDIO_TOO_LARGE"
    too_long = await client.post(
        "/api/v1/commands/voice",
        data={"device_id": "sim-01", "duration_seconds": "16"},
        files={"audio": ("sample.webm", b"voice", "audio/webm")},
    )
    assert too_long.status_code == 413
    assert too_long.json()["error_code"] == "AUDIO_TOO_LONG"
    non_finite = await client.post(
        "/api/v1/commands/voice",
        data={"device_id": "sim-01", "duration_seconds": "nan"},
        files={"audio": ("sample.webm", b"voice", "audio/webm")},
    )
    assert non_finite.status_code == 422
    assert non_finite.json()["error_code"] == "REQUEST_VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_stop_and_emergency_stop_endpoints(api_harness: APIHarness) -> None:
    client = api_harness.client
    stopped = await client.post("/api/v1/devices/sim-01/stop")
    assert stopped.json()["status"] == "SUCCEEDED"
    emergency = await client.post("/api/v1/devices/sim-01/emergency-stop")
    assert emergency.json()["status"] == "SUCCEEDED"
    state = (await client.get("/api/v1/devices/sim-01/state")).json()
    assert state["estop_latched"] is True


@pytest.mark.asyncio
async def test_public_bind_requires_bearer_for_docs_and_api(tmp_path: Path) -> None:
    settings = Settings(
        environment="test",
        host="0.0.0.0",  # noqa: S104 - verifies public binding authentication
        api_token=SecretStr("test-bearer-token"),
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}",
    )
    context = await build_context(settings)
    app = create_app(settings, context=context)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/docs")).status_code == 401
            authorized = await client.get(
                "/health", headers={"Authorization": "Bearer test-bearer-token"}
            )
            assert authorized.status_code == 200


@pytest.mark.asyncio
async def test_readiness_fails_for_unversioned_non_test_database(tmp_path: Path) -> None:
    settings = Settings(
        environment="development",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'unversioned.db'}",
    )
    context = await build_context(settings)
    app = create_app(settings, context=context)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/ready")
            assert response.status_code == 503
            assert response.json()["migrations"] == {
                "status": "mismatch",
                "current": False,
                "revision": None,
                "head": "0001_initial",
            }


@pytest.mark.asyncio
async def test_action_cancel_capability_errors_and_audit_export(
    api_harness: APIHarness,
) -> None:
    client = api_harness.client
    requested = await client.post(
        "/api/v1/commands/text",
        json={
            "device_id": "sim-01",
            "text": "서보를 120도로 움직여",
            "idempotency_key": str(uuid4()),
        },
    )
    action_id = requested.json()["action_id"]
    fetched = await client.get(f"/api/v1/actions/{action_id}")
    assert fetched.json()["status"] == "AWAITING_CONFIRMATION"
    cancelled = await client.post(f"/api/v1/actions/{action_id}/cancel")
    assert cancelled.json()["status"] == "CANCELLED"

    missing_action = await client.get(f"/api/v1/actions/{uuid4()}")
    assert missing_action.status_code == 404
    assert missing_action.json()["error_code"] == "ACTION_NOT_FOUND"
    missing_capability = await client.get("/api/v1/capabilities/missing.capability")
    assert missing_capability.status_code == 404
    missing_device = await client.get("/api/v1/devices/missing-device/state")
    assert missing_device.status_code == 404

    events = await client.get("/api/v1/audit/events", params={"action_id": action_id})
    assert events.status_code == 200
    assert events.json()["items"]
    assert all(item["action_id"] == action_id for item in events.json()["items"])
    exported = await client.get("/api/v1/audit/export", params={"action_id": action_id})
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("application/x-ndjson")
    assert "eah-audit.jsonl" in exported.headers["content-disposition"]
    assert action_id in exported.text


@pytest.mark.asyncio
async def test_static_ui_validation_and_request_body_limits(api_harness: APIHarness) -> None:
    client = api_harness.client
    index = await client.get("/")
    assert index.status_code == 200
    assert "Emergency Stop" in index.text
    styles = await client.get("/static/styles.css")
    assert styles.status_code == 200

    request_id = str(uuid4())
    invalid = await client.post(
        "/api/v1/commands/text",
        headers={"X-Request-ID": request_id},
        json={"device_id": "sim-01", "text": "", "unexpected": True},
    )
    assert invalid.status_code == 422
    assert invalid.json()["request_id"] == request_id
    assert invalid.json()["error_code"] == "REQUEST_VALIDATION_FAILED"
    assert invalid.json()["errors"]

    invalid_length = await client.post(
        "/api/v1/commands/text",
        content=b"{}",
        headers={"Content-Length": "not-a-number", "Content-Type": "application/json"},
    )
    assert invalid_length.status_code == 400
    assert invalid_length.json()["error_code"] == "INVALID_CONTENT_LENGTH"

    too_large = await client.post(
        "/api/v1/commands/text",
        content=b"x" * 1_100_000,
        headers={"Content-Type": "application/json"},
    )
    assert too_large.status_code == 413
    assert too_large.json()["error_code"] == "REQUEST_TOO_LARGE"


@pytest.mark.asyncio
async def test_sse_stream_emits_published_event(api_harness: APIHarness) -> None:
    route = next(
        route
        for route in api_harness.app.routes
        if getattr(route, "path", None) == "/api/v1/events"
    )

    class ConnectedRequest:
        def __init__(self, application: Any) -> None:
            self.app = application

        async def is_disconnected(self) -> bool:
            return False

    application = api_harness.app
    response = await route.endpoint(ConnectedRequest(application))
    iterator = response.body_iterator
    assert await anext(iterator) == ": connected\n\n"
    await application.state.context.event_bus.publish(
        "action.progress",
        {"percent": 50},
        device_id="sim-01",
    )
    encoded = await anext(iterator)
    assert '"event_type":"action.progress"' in encoded
    assert '"percent":50' in encoded
    await iterator.aclose()
