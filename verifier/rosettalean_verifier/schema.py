"""A closed-subset JSON Schema validator.

RosettaLean ships its schemas with the protocol and validates them in CI. Pulling
`jsonschema` in as a dependency would drag a large dependency tree into a tool
that must also run inside a network-denied worker; instead this module implements
the exact subset the protocol uses and **rejects unknown keywords**, so a schema
cannot grow semantics the verifier would silently ignore.

Supported keywords:
    type, const, enum, required, properties, additionalProperties, items,
    minItems, maxItems, minLength, maxLength, pattern, minimum, maximum,
    exclusiveMinimum, exclusiveMaximum, oneOf, anyOf, allOf,
    format (date-time, uri), title, description, default, $schema, $id
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

SUPPORTED_KEYWORDS = {
    "$schema",
    "$id",
    "title",
    "description",
    "default",
    "type",
    "const",
    "enum",
    "required",
    "properties",
    "additionalProperties",
    "items",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "pattern",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "oneOf",
    "anyOf",
    "allOf",
    "format",
}

ANNOTATION_KEYWORDS = {"$schema", "$id", "title", "description", "default"}

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


class SchemaError(ValueError):
    """Raised when a schema itself is malformed or outside the supported subset."""


def _is_type(value: Any, type_name: str) -> bool:
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_name == "boolean":
        return isinstance(value, bool)
    pytype = _TYPES.get(type_name)
    if pytype is None:
        return False
    return isinstance(value, pytype)


def _check_schema_node(schema: Any, where: str) -> None:
    if not isinstance(schema, dict):
        raise SchemaError(f"schema node at {where} must be an object")
    for key, value in schema.items():
        if key not in SUPPORTED_KEYWORDS:
            raise SchemaError(f"unsupported JSON Schema keyword {key!r} at {where}")
        if key == "properties":
            if not isinstance(value, dict):
                raise SchemaError(f"'properties' at {where} must be an object")
            for prop, sub in value.items():
                _check_schema_node(sub, f"{where}.properties.{prop}")
        elif key in ("additionalProperties",):
            if isinstance(value, dict):
                _check_schema_node(value, f"{where}.additionalProperties")
            elif not isinstance(value, bool):
                raise SchemaError(f"'additionalProperties' at {where} must be boolean or schema")
        elif key in ("items",):
            _check_schema_node(value, f"{where}.items")
        elif key in ("oneOf", "anyOf", "allOf"):
            if not isinstance(value, list) or not value:
                raise SchemaError(f"{key!r} at {where} must be a non-empty array of schemas")
            for idx, sub in enumerate(value):
                _check_schema_node(sub, f"{where}.{key}[{idx}]")
        elif key == "required":
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise SchemaError(f"'required' at {where} must be an array of strings")
        elif key == "pattern":
            if not isinstance(value, str):
                raise SchemaError(f"'pattern' at {where} must be a string")
            try:
                re.compile(value)
            except re.error as exc:
                raise SchemaError(f"invalid pattern at {where}: {exc}") from exc
        elif key in ("type",):
            types = value if isinstance(value, list) else [value]
            allowed = {"object", "array", "string", "integer", "number", "boolean", "null"}
            if not all(t in allowed for t in types):
                raise SchemaError(f"unsupported type at {where}: {value!r}")
        elif key == "format":
            if value not in ("date-time", "uri"):
                raise SchemaError(f"unsupported format at {where}: {value!r}")


def check_schema(schema: dict[str, Any]) -> None:
    """Validate the schema document itself against the supported subset."""
    _check_schema_node(schema, "$")


def validate(instance: Any, schema: dict[str, Any], *, path: str = "$") -> list[str]:
    """Validate *instance* against *schema*; returns a list of human-readable errors."""
    errors: list[str] = []
    _validate(instance, schema, path, errors)
    return errors


def _validate(instance: Any, schema: dict[str, Any], path: str, errors: list[str]) -> None:
    if not isinstance(schema, dict):
        errors.append(f"{path}: schema node is not an object")
        return

    if "type" in schema:
        allowed = schema["type"]
        allowed_types = allowed if isinstance(allowed, list) else [allowed]
        if not any(_is_type(instance, t) for t in allowed_types):
            errors.append(f"{path}: expected type {allowed!r}, got {type(instance).__name__}")
            return

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: value {instance!r} is not one of {schema['enum']!r}")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: string longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: {instance!r} does not match pattern {schema['pattern']!r}")
        fmt = schema.get("format")
        if fmt == "date-time" and not _is_datetime(instance):
            errors.append(f"{path}: {instance!r} is not an RFC 3339 date-time")
        elif fmt == "uri" and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", instance):
            errors.append(f"{path}: {instance!r} is not an absolute URI")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: {instance} is below minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: {instance} is above maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: {instance} must be greater than {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
            errors.append(f"{path}: {instance} must be less than {schema['exclusiveMaximum']}")

    if isinstance(instance, dict):
        required = schema.get("required", [])
        for key in required:
            if key not in instance:
                errors.append(f"{path}: missing required property {key!r}")
        props = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                _validate(value, props[key], f"{path}.{key}", errors)
            elif additional is False:
                errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(additional, dict):
                _validate(value, additional, f"{path}.{key}", errors)

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: more than maxItems {schema['maxItems']}")
        items = schema.get("items")
        if isinstance(items, dict):
            for idx, item in enumerate(instance):
                _validate(item, items, f"{path}[{idx}]", errors)

    if "oneOf" in schema:
        matches = [sub for sub in schema["oneOf"] if not validate(instance, sub)]
        if len(matches) != 1:
            errors.append(f"{path}: value matches {len(matches)} of the oneOf alternatives (expected exactly 1)")
    if "anyOf" in schema:
        if not any(not validate(instance, sub) for sub in schema["anyOf"]):
            errors.append(f"{path}: value matches none of the anyOf alternatives")
    if "allOf" in schema:
        for sub in schema["allOf"]:
            errors.extend(validate(instance, sub))


def _is_datetime(value: str) -> bool:
    text = value.replace("Z", "+00:00")
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
