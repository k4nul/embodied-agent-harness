from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from eah.capabilities import CapabilityRegistry, RegistryValidationError

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def copy_registry(tmp_path: Path) -> tuple[Path, Path]:
    capabilities = tmp_path / "capabilities"
    devices = tmp_path / "devices"
    shutil.copytree(PROJECT_ROOT / "capabilities", capabilities)
    shutil.copytree(PROJECT_ROOT / "devices", devices)
    return capabilities, devices


def read_yaml(path: Path) -> dict[str, object]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def write_yaml(path: Path, value: object) -> None:
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")


def test_load_valid_registry_and_tools() -> None:
    registry = CapabilityRegistry.load(PROJECT_ROOT / "capabilities", PROJECT_ROOT / "devices")

    report = registry.validate()
    assert report.valid
    assert report.capability_count == 6
    assert registry.get_by_tool_name("device_set_led").capability_id == "device.set_led"
    assert len(registry.tool_definitions(device_id="sim-01")) == 6


def test_arguments_are_validated_against_strict_schema() -> None:
    registry = CapabilityRegistry.load(PROJECT_ROOT / "capabilities", PROJECT_ROOT / "devices")

    assert registry.validate_arguments("device.set_servo_angle", {"angle_deg": 45}) == {
        "angle_deg": 45
    }
    with pytest.raises(RegistryValidationError, match="greater than the maximum"):
        registry.validate_arguments("device.set_servo_angle", {"angle_deg": 999})
    with pytest.raises(RegistryValidationError, match="Additional properties"):
        registry.validate_arguments("device.set_led", {"state": True, "shell": "id"})


def test_invalid_strict_schema_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = capabilities / "device.set_led.yaml"
    manifest = read_yaml(path)
    manifest["spec"]["tool"]["parameters"].pop("additionalProperties")  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="additionalProperties"):
        CapabilityRegistry.load(capabilities, devices)


def test_malformed_json_schema_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = capabilities / "device.set_led.yaml"
    manifest = read_yaml(path)
    manifest["spec"]["tool"]["parameters"]["type"] = "not-a-json-schema-type"  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="invalid JSON Schema"):
        CapabilityRegistry.load(capabilities, devices)


def test_numeric_schema_requires_both_bounds(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = capabilities / "device.set_servo_angle.yaml"
    manifest = read_yaml(path)
    angle = manifest["spec"]["tool"]["parameters"]["properties"]["angle_deg"]  # type: ignore[index]
    angle.pop("maximum")  # type: ignore[union-attr]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="minimum and maximum"):
        CapabilityRegistry.load(capabilities, devices)


def test_verification_argument_must_exist_in_tool_schema(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = capabilities / "device.set_servo_angle.yaml"
    manifest = read_yaml(path)
    manifest["spec"]["verification"]["expectedFromArgument"] = "missing"  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="unknown argument"):
        CapabilityRegistry.load(capabilities, devices)


def test_duplicate_capability_id_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    shutil.copy(capabilities / "device.set_led.yaml", capabilities / "duplicate.yaml")

    with pytest.raises(RegistryValidationError, match="duplicate capability ID"):
        CapabilityRegistry.load(capabilities, devices)


def test_duplicate_tool_name_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = capabilities / "device.read_distance.yaml"
    manifest = read_yaml(path)
    manifest["spec"]["tool"]["name"] = "device_get_state"  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="duplicate tool name"):
        CapabilityRegistry.load(capabilities, devices)


def test_normalized_tool_collision_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    first = read_yaml(capabilities / "device.get_state.yaml")
    second = read_yaml(capabilities / "device.read_distance.yaml")
    first["spec"]["tool"]["name"] = "Device_Get_State"  # type: ignore[index]
    second["spec"]["tool"]["name"] = "device_get_state"  # type: ignore[index]
    write_yaml(capabilities / "device.get_state.yaml", first)
    write_yaml(capabilities / "device.read_distance.yaml", second)

    with pytest.raises(RegistryValidationError, match="normalized tool name collision"):
        CapabilityRegistry.load(capabilities, devices)


def test_unknown_precondition_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = capabilities / "device.set_led.yaml"
    manifest = read_yaml(path)
    manifest["spec"]["policy"]["preconditions"].append("python.eval")  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="unknown preconditions"):
        CapabilityRegistry.load(capabilities, devices)


@pytest.mark.parametrize(
    ("path_parts", "value"),
    [
        (("apiVersion",), "eah/v999"),
        (("kind",), "Executable"),
        (("metadata", "id"), "INVALID ID"),
        (("metadata", "version"), "one"),
        (("spec", "tool", "name"), "bad.tool.name"),
        (("spec", "verification", "type"), "PYTHON_EXPRESSION"),
    ],
)
def test_closed_manifest_identifiers_and_enums(
    tmp_path: Path, path_parts: tuple[str, ...], value: object
) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = capabilities / "device.set_led.yaml"
    manifest = read_yaml(path)
    target: dict[str, object] = manifest
    for part in path_parts[:-1]:
        child = target[part]
        assert isinstance(child, dict)
        target = child
    target[path_parts[-1]] = value
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError):
        CapabilityRegistry.load(capabilities, devices)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [("riskLevel", "UNKNOWN", "HAZARDOUS"), ("execution.timeoutMs", 0, "greater than 0")],
)
def test_invalid_manifest_values_are_rejected(
    tmp_path: Path, field: str, value: object, message: str
) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = capabilities / "device.set_led.yaml"
    manifest = read_yaml(path)
    if field == "riskLevel":
        manifest["spec"]["riskLevel"] = value  # type: ignore[index]
    else:
        manifest["spec"]["execution"]["timeoutMs"] = value  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match=message):
        CapabilityRegistry.load(capabilities, devices)


def test_unknown_device_binding_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = devices / "simulator.yaml"
    manifest = read_yaml(path)
    manifest["spec"]["capabilities"][0]["capabilityId"] = "device.missing"  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="unknown capability"):
        CapabilityRegistry.load(capabilities, devices)


def test_adapter_operation_mismatch_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = devices / "simulator.yaml"
    manifest = read_yaml(path)
    manifest["spec"]["capabilities"][0]["binding"]["operation"] = "raw_gpio"  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="does not support operation"):
        CapabilityRegistry.load(capabilities, devices)


def test_duplicate_device_binding_is_rejected(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = devices / "simulator.yaml"
    manifest = read_yaml(path)
    bindings = manifest["spec"]["capabilities"]  # type: ignore[index]
    bindings.append(bindings[0].copy())  # type: ignore[union-attr]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="duplicate binding"):
        CapabilityRegistry.load(capabilities, devices)


def test_process_binding_cannot_embed_executable(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = devices / "simulator.yaml"
    manifest = read_yaml(path)
    binding = manifest["spec"]["capabilities"][-1]["binding"]  # type: ignore[index]
    binding["executable"] = "/tmp/evil"  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="trusted process task registry"):
        CapabilityRegistry.load(capabilities, devices)


def test_binding_cannot_embed_expression(tmp_path: Path) -> None:
    capabilities, devices = copy_registry(tmp_path)
    path = devices / "simulator.yaml"
    manifest = read_yaml(path)
    binding = manifest["spec"]["capabilities"][0]["binding"]  # type: ignore[index]
    binding["condition"] = "state.online and eval(user_input)"  # type: ignore[index]
    write_yaml(path, manifest)

    with pytest.raises(RegistryValidationError, match="expression and command fields"):
        CapabilityRegistry.load(capabilities, devices)
