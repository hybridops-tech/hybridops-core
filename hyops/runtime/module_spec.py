"""Load a versioned module specification by its catalogue reference."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from hyops.runtime.refs import normalize_module_ref


def load_module_spec(
    module_ref: str, module_root: Path
) -> tuple[str, Path, dict[str, Any]]:
    ref = normalize_module_ref(module_ref)
    if not ref:
        raise ValueError(f"invalid module_ref: {module_ref!r}")

    module_dir = (module_root / ref).resolve()
    path = module_dir / "spec.yml"
    if not path.is_file():
        raise FileNotFoundError(f"spec not found: {path}")
    try:
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"spec: malformed YAML: {exc}") from exc
    if not isinstance(spec, dict):
        raise ValueError("spec: must be a YAML mapping")

    for field, expected in (
        ("api_version", "hybridops/v1"),
        ("kind", "ModuleSpec"),
        ("module_ref", ref),
    ):
        actual = spec.get(field)
        if actual != expected:
            raise ValueError(f"{field}: expected {expected!r}, found {actual!r}")

    inputs = spec.get("inputs")
    if not isinstance(inputs, dict) or "schema" not in inputs:
        raise ValueError("spec.inputs.schema is required")

    return ref, module_dir, spec
