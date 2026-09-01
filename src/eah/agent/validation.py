"""Local validation for untrusted model-selected tool arguments."""

from __future__ import annotations

from collections.abc import Mapping

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from eah.domain import ToolDefinition


def strict_schema_error(tool: ToolDefinition) -> str | None:
    """Return why a registry tool is not compatible with strict function calling."""

    if not tool.strict:
        return "strict must be true"
    try:
        Draft202012Validator.check_schema(tool.parameters)
    except SchemaError as exc:
        return f"invalid JSON Schema: {exc.message}"
    return _strict_object_error(tool.parameters, path="$", is_root=True)


def _strict_object_error(value: object, *, path: str, is_root: bool = False) -> str | None:
    if not isinstance(value, Mapping):
        return "tool parameters must be an object schema" if is_root else None

    schema_type = value.get("type")
    is_object = schema_type == "object" or (
        isinstance(schema_type, list) and "object" in schema_type
    )
    if is_root and not is_object:
        return "tool parameters root type must be object"

    if is_object:
        if value.get("additionalProperties") is not False:
            return f"{path}: additionalProperties must be false"
        properties = value.get("properties")
        if not isinstance(properties, Mapping):
            return f"{path}: properties must be an object"
        required = value.get("required")
        if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
            return f"{path}: required must list every property"
        if set(required) != set(properties):
            return f"{path}: strict schemas require every property"
        for name, child in properties.items():
            error = _strict_object_error(child, path=f"{path}.properties.{name}")
            if error is not None:
                return error

    for keyword in ("items", "anyOf", "oneOf", "allOf", "$defs"):
        nested = value.get(keyword)
        if isinstance(nested, list):
            for index, child in enumerate(nested):
                error = _strict_object_error(child, path=f"{path}.{keyword}[{index}]")
                if error is not None:
                    return error
        elif isinstance(nested, Mapping):
            children = nested.items() if keyword == "$defs" else ((keyword, nested),)
            for name, child in children:
                error = _strict_object_error(child, path=f"{path}.{keyword}.{name}")
                if error is not None:
                    return error
    return None


def argument_validation_error(
    tool: ToolDefinition,
    arguments: dict[str, object],
) -> str | None:
    """Validate parsed JSON arguments again, independently of the model."""

    schema_error = strict_schema_error(tool)
    if schema_error is not None:
        return schema_error
    errors = sorted(
        Draft202012Validator(tool.parameters).iter_errors(arguments),
        key=lambda error: tuple(str(item) for item in error.absolute_path),
    )
    if not errors:
        return None
    first = errors[0]
    path = ".".join(str(item) for item in first.absolute_path) or "$"
    return f"{path}: {first.message}"
