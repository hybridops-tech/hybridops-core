"""Validate the input fields declared by a ModuleSpec."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any


_TYPES = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
    type(None): "null",
}


def _matches_type(value: Any, type_name: str) -> bool:
    if type_name == "number":
        return type(value) is int or (type(value) is float and isfinite(value))
    return _TYPES.get(type(value)) == type_name


def _mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) or not key for key in value):
        raise ValueError(f"{path} must be a mapping with non-empty string keys")
    return value


@dataclass(frozen=True)
class ModuleInputSchema:
    fields: dict[str, tuple[str, ...]]
    required: tuple[str, ...]

    def validate(self, inputs: dict[str, Any], *, partial: bool = False) -> None:
        _mapping(inputs, "inputs")
        unknown = inputs.keys() - self.fields.keys()
        if unknown:
            raise ValueError(f"unknown inputs: {', '.join(sorted(unknown))}")
        if not partial:
            missing = [key for key in self.required if key not in inputs]
            if missing:
                raise ValueError(f"missing required inputs: {', '.join(missing)}")
        for key, value in inputs.items():
            field_types = self.fields[key]
            if not any(_matches_type(value, token) for token in field_types):
                raise ValueError(f"inputs.{key} must be {' or '.join(field_types)}")


def module_input_schema(spec_inputs: dict[str, Any]) -> ModuleInputSchema:
    if "schema" not in spec_inputs:
        raise ValueError("spec.inputs.schema is required")

    path = "spec.inputs.schema"
    raw = _mapping(spec_inputs["schema"], path)
    unknown = raw.keys() - {"fields", "required"}
    if unknown:
        raise ValueError(f"{path} has unknown keys: {', '.join(sorted(unknown))}")

    defaults = _mapping(spec_inputs.get("defaults", {}), "spec.inputs.defaults")
    overrides = _mapping(raw.get("fields", {}), f"{path}.fields")
    presets = _mapping(spec_inputs.get("presets", {}), "spec.inputs.presets")
    fields: dict[str, tuple[str, ...]] = {}
    for key, value in defaults.items():
        if key in overrides:
            continue
        token = _TYPES.get(type(value))
        if token is None:
            raise ValueError(f"spec.inputs.defaults.{key} has an unsupported type")
        fields[key] = (token,)
    for key, types in overrides.items():
        names = [types] if isinstance(types, str) else types
        if not isinstance(names, list) or not names or any(
            not isinstance(token, str) or token not in _TYPES.values() for token in names
        ):
            raise ValueError(f"{path}.fields.{key} must declare supported input types")
        fields[key] = tuple(names)
    if presets and "preset_ref" not in overrides:
        fields["preset_ref"] = ("string", "null")

    required = raw.get("required", [])
    if not isinstance(required, list) or any(
        not isinstance(key, str) or key not in fields for key in required
    ):
        raise ValueError(f"{path}.required must list declared inputs")

    schema = ModuleInputSchema(fields, tuple(dict.fromkeys(required)))
    schema.validate(defaults, partial=True)
    for name, preset in presets.items():
        schema.validate(_mapping(preset, f"spec.inputs.presets.{name}"), partial=True)
    return schema
