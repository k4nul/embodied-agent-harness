"""Load and validate trusted capability and device manifests."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from eah.domain import AdapterType, ToolDefinition

from .models import (
    KNOWN_PRECONDITIONS,
    CapabilityManifest,
    DeviceCapabilityBinding,
    DeviceManifest,
    RegistryValidationReport,
    normalize_tool_name,
    validate_tool_schema,
)

ADAPTER_OPERATIONS: dict[AdapterType, frozenset[str]] = {
    AdapterType.SIMULATOR: frozenset(
        {"get_state", "read_distance", "set_led", "set_servo_angle", "stop_all"}
    ),
    AdapterType.SERIAL: frozenset(
        {"get_state", "read_distance", "set_led", "set_servo_angle", "stop_all"}
    ),
    AdapterType.PROCESS: frozenset({"run_task"}),
    AdapterType.ROS2: frozenset({"ros2_service", "ros2_action", "ros2_topic_publish"}),
}

_DANGEROUS_PROCESS_KEYS = frozenset(
    {
        "executable",
        "fixedargs",
        "workingdirectory",
        "environment",
        "allowedenvironment",
        "shell",
        "path",
        "argv",
        "cwd",
        "env",
    }
)
_FORBIDDEN_BINDING_KEYS = frozenset(
    {
        "condition",
        "expression",
        "python",
        "command",
        "commandline",
        "script",
        "eval",
        "exec",
        "shell",
    }
)


class RegistryValidationError(ValueError):
    def __init__(self, errors: Iterable[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("capability registry validation failed:\n- " + "\n- ".join(self.errors))


def _read_yaml(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise RegistryValidationError([f"{path}: cannot read manifest: {error}"]) from error
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise RegistryValidationError([f"{path}: invalid YAML: {error}"]) from error


def _contains_dangerous_process_configuration(value: object) -> bool:
    if isinstance(value, dict):
        if any(str(key).lower() in _DANGEROUS_PROCESS_KEYS for key in value):
            return True
        return any(_contains_dangerous_process_configuration(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_dangerous_process_configuration(item) for item in value)
    return False


def _contains_forbidden_binding_key(value: object) -> bool:
    if isinstance(value, dict):
        if any(str(key).lower() in _FORBIDDEN_BINDING_KEYS for key in value):
            return True
        return any(_contains_forbidden_binding_key(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_forbidden_binding_key(item) for item in value)
    return False


class CapabilityRegistry:
    """Immutable-in-practice registry built only from local trusted YAML files."""

    def __init__(
        self,
        capabilities: dict[str, CapabilityManifest],
        devices: dict[str, DeviceManifest],
        *,
        source_errors: Iterable[str] = (),
    ) -> None:
        self._capabilities = dict(capabilities)
        self._devices = dict(devices)
        self._source_errors = tuple(source_errors)

    @classmethod
    def load(
        cls,
        capability_directory: str | Path,
        device_directory: str | Path,
        *,
        validate: bool = True,
    ) -> CapabilityRegistry:
        capability_path = Path(capability_directory)
        device_path = Path(device_directory)
        source_errors: list[str] = []
        capabilities: dict[str, CapabilityManifest] = {}
        devices: dict[str, DeviceManifest] = {}

        if not capability_path.is_dir():
            source_errors.append(f"{capability_path}: capability directory does not exist")
        else:
            for path in sorted(capability_path.glob("*.yaml")):
                try:
                    raw = _read_yaml(path)
                    capability_manifest = CapabilityManifest.model_validate(raw)
                except (RegistryValidationError, ValidationError) as error:
                    source_errors.append(f"{path}: {error}")
                    continue
                if capability_manifest.capability_id in capabilities:
                    source_errors.append(
                        f"{path}: duplicate capability ID {capability_manifest.capability_id!r}"
                    )
                else:
                    capabilities[capability_manifest.capability_id] = capability_manifest

        if not device_path.is_dir():
            source_errors.append(f"{device_path}: device directory does not exist")
        else:
            for path in sorted(device_path.glob("*.yaml")):
                try:
                    raw = _read_yaml(path)
                    device_manifest = DeviceManifest.model_validate(raw)
                except (RegistryValidationError, ValidationError) as error:
                    source_errors.append(f"{path}: {error}")
                    continue
                if device_manifest.device_id in devices:
                    source_errors.append(
                        f"{path}: duplicate device ID {device_manifest.device_id!r}"
                    )
                else:
                    devices[device_manifest.device_id] = device_manifest

        registry = cls(capabilities, devices, source_errors=source_errors)
        if validate:
            registry.validate_or_raise()
        return registry

    @property
    def capabilities(self) -> tuple[CapabilityManifest, ...]:
        return tuple(self._capabilities[key] for key in sorted(self._capabilities))

    @property
    def devices(self) -> tuple[DeviceManifest, ...]:
        return tuple(self._devices[key] for key in sorted(self._devices))

    def get(self, capability_id: str) -> CapabilityManifest:
        try:
            return self._capabilities[capability_id]
        except KeyError as error:
            raise KeyError(f"unknown capability: {capability_id}") from error

    def get_by_tool_name(self, tool_name: str) -> CapabilityManifest:
        matches = [item for item in self._capabilities.values() if item.tool_name == tool_name]
        if len(matches) != 1:
            raise KeyError(f"unknown function tool: {tool_name}")
        return matches[0]

    def get_device(self, device_id: str) -> DeviceManifest:
        try:
            return self._devices[device_id]
        except KeyError as error:
            raise KeyError(f"unknown device: {device_id}") from error

    def binding_for(self, device_id: str, capability_id: str) -> DeviceCapabilityBinding:
        device = self.get_device(device_id)
        matches = [item for item in device.spec.capabilities if item.capability_id == capability_id]
        if len(matches) != 1:
            raise KeyError(f"device {device_id!r} has no binding for {capability_id!r}")
        return matches[0]

    def tool_definitions(self, *, device_id: str | None = None) -> list[ToolDefinition]:
        enabled_ids: set[str] | None = None
        if device_id is not None:
            device = self.get_device(device_id)
            if not device.spec.enabled:
                return []
            enabled_ids = {binding.capability_id for binding in device.spec.capabilities}
        return [
            capability.tool_definition()
            for capability in self.capabilities
            if capability.spec.enabled
            and (enabled_ids is None or capability.capability_id in enabled_ids)
        ]

    def validate_arguments(self, capability_id: str, arguments: object) -> dict[str, Any]:
        capability = self.get(capability_id)
        validator = Draft202012Validator(capability.spec.tool.parameters)
        errors = sorted(validator.iter_errors(arguments), key=lambda item: list(item.path))
        if errors:
            rendered = "; ".join(error.message for error in errors)
            raise RegistryValidationError([f"{capability_id}: invalid tool arguments: {rendered}"])
        if not isinstance(arguments, dict):
            raise RegistryValidationError([f"{capability_id}: arguments must be an object"])
        return dict(arguments)

    def validate(self) -> RegistryValidationReport:
        errors = list(self._source_errors)
        exact_tool_names: dict[str, str] = {}
        normalized_tool_names: dict[str, str] = {}
        for capability in self.capabilities:
            capability_id = capability.capability_id
            schema_errors = validate_tool_schema(capability.spec.tool.parameters)
            errors.extend(f"{capability_id}: {error}" for error in schema_errors)
            expected_argument = capability.spec.verification.expected_from_argument
            properties = capability.spec.tool.parameters.get("properties", {})
            if expected_argument is not None and (
                not isinstance(properties, dict) or expected_argument not in properties
            ):
                errors.append(
                    f"{capability_id}: verification references unknown argument "
                    f"{expected_argument!r}"
                )
            unknown = sorted(set(capability.spec.policy.preconditions) - KNOWN_PRECONDITIONS)
            if unknown:
                errors.append(f"{capability_id}: unknown preconditions: {', '.join(unknown)}")
            previous = exact_tool_names.get(capability.tool_name)
            if previous is not None:
                errors.append(
                    f"duplicate tool name {capability.tool_name!r}: {previous}, {capability_id}"
                )
            exact_tool_names[capability.tool_name] = capability_id
            normalized = normalize_tool_name(capability.tool_name)
            previous_normalized = normalized_tool_names.get(normalized)
            if previous_normalized is not None and previous_normalized != capability_id:
                errors.append(
                    "normalized tool name collision "
                    f"{normalized!r}: {previous_normalized}, {capability_id}"
                )
            normalized_tool_names[normalized] = capability_id

        for device in self.devices:
            if (
                device.spec.adapter.type is AdapterType.PROCESS
                and _contains_dangerous_process_configuration(device.spec.adapter.settings)
            ):
                errors.append(
                    f"{device.device_id}: process runtime settings must come from the "
                    "trusted process task registry"
                )
            seen_bindings: set[str] = set()
            for binding in device.spec.capabilities:
                if binding.capability_id in seen_bindings:
                    errors.append(
                        f"{device.device_id}: duplicate binding for {binding.capability_id}"
                    )
                    continue
                seen_bindings.add(binding.capability_id)
                if _contains_forbidden_binding_key(binding.binding):
                    errors.append(
                        f"{device.device_id}/{binding.capability_id}: expression and command "
                        "fields are forbidden in device bindings"
                    )
                if binding.capability_id not in self._capabilities:
                    errors.append(
                        f"{device.device_id}: binding references unknown capability "
                        f"{binding.capability_id}"
                    )
                adapter_name = binding.binding.get("adapterType", device.spec.adapter.type.value)
                try:
                    adapter_type = AdapterType(adapter_name)
                except ValueError:
                    errors.append(
                        f"{device.device_id}/{binding.capability_id}: unknown adapter type "
                        f"{adapter_name!r}"
                    )
                    continue
                operation = binding.binding.get("operation", binding.binding.get("type"))
                if not isinstance(operation, str):
                    errors.append(
                        f"{device.device_id}/{binding.capability_id}: binding operation is required"
                    )
                elif operation not in ADAPTER_OPERATIONS[adapter_type]:
                    errors.append(
                        f"{device.device_id}/{binding.capability_id}: adapter "
                        f"{adapter_type.value} does not support operation {operation!r}"
                    )
                if adapter_type is AdapterType.PROCESS:
                    if _contains_dangerous_process_configuration(binding.binding):
                        errors.append(
                            f"{device.device_id}/{binding.capability_id}: process executable and "
                            "runtime settings must come from the trusted process task registry"
                        )
                    task_id = binding.binding.get("taskId")
                    if not isinstance(task_id, str) or task_id != binding.capability_id:
                        errors.append(
                            f"{device.device_id}/{binding.capability_id}: process binding requires "
                            "a matching trusted taskId"
                        )

        unique_errors = sorted(dict.fromkeys(errors))
        return RegistryValidationReport(
            valid=not unique_errors,
            capability_count=len(self._capabilities),
            device_count=len(self._devices),
            errors=unique_errors,
        )

    def validate_or_raise(self) -> RegistryValidationReport:
        report = self.validate()
        if not report.valid:
            raise RegistryValidationError(report.errors)
        return report
