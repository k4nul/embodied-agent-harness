from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path

import pytest

from eah.config import Settings, load_settings
from eah.logging import configure_logging, get_logger, redact_sensitive
from eah.runtime.events import EventBus


def test_public_binding_requires_token() -> None:
    settings = Settings(host="0.0.0.0")  # noqa: S104 - verifies public-bind protection
    with pytest.raises(ValueError, match="EAH_API_TOKEN"):
        settings.assert_safe_public_binding()


def test_loopback_binding_does_not_require_token() -> None:
    Settings(host="127.0.0.1").assert_safe_public_binding()
    Settings(host="::1").assert_safe_public_binding()
    Settings(host="localhost").assert_safe_public_binding()


def test_config_rejects_retry_count_unsupported_by_providers() -> None:
    with pytest.raises(ValueError):
        Settings(openai_max_retries=3)


def test_cli_overrides_yaml_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text("port: 7000\nai_provider: mock\n", encoding="utf-8")
    monkeypatch.setenv("EAH_PORT", "7001")
    settings = load_settings(path, {"port": 7002})
    assert settings.port == 7002


def test_environment_overrides_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text(
        "database_url: sqlite+aiosqlite:///./yaml.db\nport: 7000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EAH_DATABASE_URL", "sqlite+aiosqlite:///./environment.db")
    monkeypatch.setenv("EAH_PORT", "7001")

    settings = load_settings(path)

    assert settings.database_url == "sqlite+aiosqlite:///./environment.db"
    assert settings.port == 7001


def test_secret_redaction_is_recursive() -> None:
    result = redact_sensitive(
        None,
        "info",
        {"authorization": "secret", "nested": {"confirmation_token": "raw", "safe": 3}},
    )
    assert result == {
        "authorization": "[REDACTED]",
        "nested": {"confirmation_token": "[REDACTED]", "safe": 3},
    }


def test_structured_logging_redacts_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json_logging=True)
    get_logger("test").info(
        "security.event",
        request_id="request-1",
        authorization="Bearer secret",
        nested={"api_key": "secret", "safe": True},
    )
    payload = json.loads(capsys.readouterr().err)
    assert payload["event"] == "security.event"
    assert payload["authorization"] == "[REDACTED]"
    assert payload["nested"] == {"api_key": "[REDACTED]", "safe": True}


def test_asgi_import_target_builds_application() -> None:
    module = importlib.import_module("eah.main")
    assert module.app.title == "Embodied Agent Harness"


@pytest.mark.asyncio
async def test_event_bus_broadcast_and_unsubscribe() -> None:
    bus = EventBus(queue_size=2)
    async with bus.subscribe() as first, bus.subscribe() as second:
        event = await bus.publish("action.progress", {"percent": 25}, device_id="sim-01")
        assert await asyncio.wait_for(first.get(), timeout=0.1) == event
        assert await asyncio.wait_for(second.get(), timeout=0.1) == event
    await bus.publish("no.observers")


@pytest.mark.asyncio
async def test_event_bus_drops_oldest_for_slow_subscriber() -> None:
    bus = EventBus(queue_size=1)
    async with bus.subscribe() as queue:
        await bus.publish("first")
        latest = await bus.publish("second")
        assert await queue.get() == latest
