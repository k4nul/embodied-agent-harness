"""Typed application configuration with YAML, environment, and CLI precedence."""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, EnvSettingsSource, SettingsConfigDict


class PolicySettings(BaseModel):
    """Deployment policy overrides."""

    allow_motion_without_confirmation: bool = False
    force_confirmation: set[str] = Field(default_factory=set)
    confirmation_ttl_seconds: int = Field(default=60, ge=1, le=600)


class SimulatorSettings(BaseModel):
    """Simulator behavior controls."""

    default_delay_ms: int = Field(default=30, ge=0, le=60_000)
    production_fault_injection: bool = False


class SerialSettings(BaseModel):
    """Serial defaults shared by configured devices."""

    reconnect_max_seconds: float = Field(default=8.0, gt=0)
    read_timeout_seconds: float = Field(default=1.0, gt=0)
    command_timeout_seconds: float = Field(default=5.0, gt=0)
    max_frame_bytes: int = Field(default=65_536, ge=256)


class RosSettings(BaseModel):
    """ROS 2 optional integration settings."""

    enabled: bool = False


class Settings(BaseSettings):
    """Complete application settings.

    Environment variables override values supplied as constructor data (the YAML
    layer). Explicit CLI overrides are applied by :func:`load_settings` last.
    """

    model_config = SettingsConfigDict(
        env_prefix="EAH_",
        env_nested_delimiter="__",
        case_sensitive=False,
        populate_by_name=True,
        extra="ignore",
    )

    environment: Literal["development", "test", "production"] = "development"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65_535)
    database_url: str = "sqlite+aiosqlite:///./data/eah.db"
    ai_provider: Literal["mock", "openai"] = "mock"
    mock_transcript: str = "상태 알려줘"
    openai_api_key: SecretStr | None = Field(
        default=None,
        validation_alias="OPENAI_API_KEY",
    )
    openai_model: str = Field(
        default="gpt-5.6",
        validation_alias="OPENAI_MODEL",
    )
    openai_transcribe_model: str = Field(
        default="gpt-4o-transcribe",
        validation_alias="OPENAI_TRANSCRIBE_MODEL",
    )
    openai_tts_model: str = Field(
        default="gpt-4o-mini-tts",
        validation_alias="OPENAI_TTS_MODEL",
    )
    openai_store: bool = False
    openai_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    openai_max_retries: int = Field(default=1, ge=0, le=2)
    audio_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    audio_max_duration_seconds: int = Field(default=15, ge=1, le=60)
    capability_directory: Path = Path("capabilities")
    device_directory: Path = Path("devices")
    prompt_path: Path = Path("prompts/agent_v1.md")
    process_tasks_path: Path = Path("config/process-tasks.yaml")
    confirmation_ttl_seconds: int = Field(default=60, ge=1, le=600)
    action_timeout_seconds: float = Field(default=15.0, gt=0)
    shutdown_timeout_seconds: float = Field(default=5.0, gt=0)
    api_token: SecretStr | None = None
    log_level: str = "INFO"
    json_logging: bool = True
    raw_audio_persistence_disabled: bool = True
    tts_enabled: bool = False
    policy: PolicySettings = Field(default_factory=PolicySettings)
    simulator: SimulatorSettings = Field(default_factory=SimulatorSettings)
    serial: SerialSettings = Field(default_factory=SerialSettings)
    ros: RosSettings = Field(default_factory=RosSettings)

    @field_validator("log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        """Normalize and validate the configured log level."""

        normalized = value.upper()
        if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("unsupported log level")
        return normalized

    @property
    def is_public_bind(self) -> bool:
        """Return whether the configured host exposes a non-loopback socket."""

        if self.host.lower() == "localhost":
            return False
        try:
            return not ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return True

    def assert_safe_public_binding(self) -> None:
        """Reject public binding when bearer authentication is absent."""

        if self.is_public_bind and self.api_token is None:
            raise ValueError("EAH_API_TOKEN is required for non-loopback binding")


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"configuration file does not exist: {path}")
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError("configuration document must be a mapping")
    return {str(key): value for key, value in loaded.items()}


def load_settings(
    yaml_path: Path | None = None,
    cli_overrides: Mapping[str, object] | None = None,
) -> Settings:
    """Load defaults, then YAML, environment, and explicit CLI overrides."""

    yaml_values = _load_yaml(yaml_path) if yaml_path is not None else {}
    layered_values = dict(yaml_values)
    layered_values.update(EnvSettingsSource(Settings)())
    settings = Settings(**layered_values)
    if cli_overrides:
        supplied = {key: value for key, value in cli_overrides.items() if value is not None}
        validated_values = settings.model_dump()
        validated_values.update(supplied)
        settings = Settings(**validated_values)
    settings.assert_safe_public_binding()
    return settings
