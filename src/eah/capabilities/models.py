"""Trusted capability and device binding manifest models."""

from __future__ import annotations

import re
from typing import Any, Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from eah.domain import (
    AdapterType,
    ConfirmationPolicy,
    RiskLevel,
    ToolDefinition,
    VerificationType,
    canonical_json,
)

CAPABILITY_ID_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)+$")
SEMVER_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
TOOL_NAME_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")

KNOWN_PRECONDITIONS = frozenset(
    {
        "device.online",
        "device.estop_released",
        "device.controller_ready",
        "device.obstacle_clear",
        "device.servo_healthy",
        "device.distance_sensor_healthy",
        "device.localization_valid",
    }
)


class ManifestModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        allow_inf_nan=False,
    )


class CapabilityMetadata(ManifestModel):
    id: str
    version: str
    display_name: str = Field(alias="displayName", min_length=1, max_length=128)

    @field_validator("id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if CAPABILITY_ID_PATTERN.fullmatch(value) is None:
            raise ValueError("invalid capability ID")
        return value

    @field_validator("version")
    @classmethod
    def valid_version(cls, value: str) -> str:
        if SEMVER_PATTERN.fullmatch(value) is None:
            raise ValueError("version must be semantic versioning")
        return value


class CapabilityTool(ManifestModel):
    name: str
    parameters: dict[str, Any]

    @field_validator("name")
    @classmethod
    def valid_tool_name(cls, value: str) -> str:
        if TOOL_NAME_PATTERN.fullmatch(value) is None:
            raise ValueError("invalid function tool name")
        return value


class CapabilityPolicy(ManifestModel):
    confirmation: ConfirmationPolicy
    preconditions: list[str] = Field(default_factory=list)


class ExecutionRules(ManifestModel):
    timeout_ms: int = Field(alias="timeoutMs", gt=0, le=3_600_000)
    cancellable: bool
    idempotent: bool
    retries: int = Field(default=0, ge=0, le=5)

    @model_validator(mode="after")
    def retries_require_idempotency(self) -> ExecutionRules:
        if self.retries and not self.idempotent:
            raise ValueError("retries are forbidden for non-idempotent capabilities")
        return self


class VerificationSpec(ManifestModel):
    type: VerificationType
    state_path: str | None = Field(
        default=None,
        alias="statePath",
        pattern=r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$",
    )
    expected_from_argument: str | None = Field(
        default=None,
        alias="expectedFromArgument",
        pattern=r"^[a-z][a-z0-9_]*$",
    )
    expected_value: Any | None = Field(default=None, alias="expectedValue")
    tolerance: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_fields_for_type(self) -> VerificationSpec:
        if self.type is VerificationType.STATE_TOLERANCE:
            if not self.state_path or not self.expected_from_argument or self.tolerance is None:
                raise ValueError(
                    "STATE_TOLERANCE requires statePath, expectedFromArgument, and tolerance"
                )
        elif self.type is VerificationType.STATE_EQUALS:
            if not self.state_path:
                raise ValueError("STATE_EQUALS requires statePath")
            has_argument = self.expected_from_argument is not None
            has_value = self.expected_value is not None
            if has_argument == has_value:
                raise ValueError(
                    "STATE_EQUALS requires exactly one of expectedFromArgument or expectedValue"
                )
        elif self.type in {VerificationType.NONE, VerificationType.ADAPTER}:
            if any(
                value is not None
                for value in (
                    self.state_path,
                    self.expected_from_argument,
                    self.expected_value,
                    self.tolerance,
                )
            ):
                raise ValueError(
                    f"{self.type.value} verification cannot contain state comparison fields"
                )
        return self


class CapabilitySpec(ManifestModel):
    description: str = Field(min_length=1, max_length=1_024)
    risk_level: RiskLevel = Field(alias="riskLevel")
    enabled: bool = True
    tool: CapabilityTool
    policy: CapabilityPolicy
    execution: ExecutionRules
    verification: VerificationSpec


class CapabilityManifest(ManifestModel):
    api_version: Literal["eah/v1"] = Field(alias="apiVersion")
    kind: Literal["Capability"]
    metadata: CapabilityMetadata
    spec: CapabilitySpec

    @property
    def capability_id(self) -> str:
        return self.metadata.id

    @property
    def tool_name(self) -> str:
        return self.spec.tool.name

    def tool_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.tool_name,
            description=self.spec.description,
            parameters=self.spec.tool.parameters,
            strict=True,
        )


class DeviceMetadata(ManifestModel):
    id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
    display_name: str = Field(alias="displayName", min_length=1, max_length=128)


class DeviceAdapterSpec(ManifestModel):
    type: AdapterType
    enabled: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)


class DeviceCapabilityBinding(ManifestModel):
    capability_id: str = Field(alias="capabilityId")
    binding: dict[str, Any]


class DeviceSpec(ManifestModel):
    enabled: bool = True
    adapter: DeviceAdapterSpec
    capabilities: list[DeviceCapabilityBinding]


class DeviceManifest(ManifestModel):
    api_version: Literal["eah/v1"] = Field(alias="apiVersion")
    kind: Literal["Device"]
    metadata: DeviceMetadata
    spec: DeviceSpec

    @property
    def device_id(self) -> str:
        return self.metadata.id


class RegistryValidationReport(ManifestModel):
    valid: bool
    capability_count: int = Field(ge=0)
    device_count: int = Field(ge=0)
    errors: list[str] = Field(default_factory=list)


def normalize_tool_name(name: str) -> str:
    """Normalize names defensively so visually equivalent tools cannot collide."""

    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", name.lower())).strip("_")


def _check_strict_object_schema(schema: object, path: str = "parameters") -> list[str]:
    errors: list[str] = []
    if not isinstance(schema, dict):
        return [f"{path}: schema must be an object"]
    if "$ref" in schema or "$dynamicRef" in schema:
        errors.append(f"{path}: references are not allowed in capability tool schemas")
    schema_type = schema.get("type")
    possible_types: set[object]
    if isinstance(schema_type, list):
        possible_types = set(schema_type)
    else:
        possible_types = {schema_type}
    if "object" in possible_types:
        if schema.get("additionalProperties") is not False:
            errors.append(f"{path}: object schemas must set additionalProperties: false")
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            errors.append(f"{path}: object schemas must define properties")
        else:
            required = schema.get("required")
            if not isinstance(required, list):
                errors.append(f"{path}: strict object schemas must define required")
            elif set(required) != set(properties):
                errors.append(
                    f"{path}: strict schemas require every property; "
                    "optional values must include null"
                )
            for key, child in properties.items():
                errors.extend(_check_strict_object_schema(child, f"{path}.properties.{key}"))
    if "array" in possible_types and "items" in schema:
        errors.extend(_check_strict_object_schema(schema["items"], f"{path}.items"))
    for union_keyword in ("anyOf", "oneOf", "allOf"):
        union = schema.get(union_keyword)
        if isinstance(union, list):
            for index, child in enumerate(union):
                errors.extend(
                    _check_strict_object_schema(child, f"{path}.{union_keyword}[{index}]")
                )
    if "number" in possible_types or "integer" in possible_types:
        if "minimum" not in schema or "maximum" not in schema:
            errors.append(f"{path}: numeric arguments require minimum and maximum")
    return errors


def validate_tool_schema(schema: dict[str, Any]) -> list[str]:
    """Validate JSON Schema syntax and the stricter OpenAI/function boundary rules."""

    errors: list[str] = []
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        errors.append(f"invalid JSON Schema: {error}")
        return errors
    try:
        canonical_json(schema)
    except (TypeError, ValueError) as error:
        errors.append(f"JSON Schema is not canonical JSON: {error}")
        return errors
    if schema.get("type") != "object":
        errors.append("parameters: root type must be object")
    errors.extend(_check_strict_object_schema(schema))
    return errors
