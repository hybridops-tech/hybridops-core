"""
purpose: Resolve module spec and operator-provided inputs into a single request payload.
maintainer: HybridOps.Tech
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import yaml

from hyops.runtime.addressing_contract import validate_addressing_contract
from hyops.runtime.module_dependencies import (
    resolve_dependencies as _resolve_dependencies,
    resolve_execution_hooks as _resolve_execution_hooks,
    resolve_outputs_publish as _resolve_outputs_publish,
    resolve_required_credentials as _resolve_required_credentials,
)
from hyops.runtime.module_inputs import apply_env_overrides as _apply_env_overrides
from hyops.runtime.module_input_schema import ModuleInputSchema, module_input_schema
from hyops.runtime.module_spec import load_module_spec
from hyops.runtime.module_state_contracts import (
    resolve_gke_cluster_contract_from_state as _resolve_gke_cluster_contract_from_state,
    resolve_gcp_project_factory_contract_from_init as _resolve_gcp_project_factory_contract_from_init,
    resolve_cloudsql_external_replica_contract_from_state as _resolve_cloudsql_external_replica_contract_from_state,
    resolve_postgresql_backup_contract_from_state as _resolve_postgresql_backup_contract_from_state,
    resolve_cloudsql_target_contract_from_state as _resolve_cloudsql_target_contract_from_state,
    resolve_db_contract_from_state as _resolve_db_contract_from_state,
    resolve_inventory_groups_from_state as _resolve_inventory_groups_from_state,
    resolve_kubeconfig_contract_from_state as _resolve_kubeconfig_contract_from_state,
    resolve_dns_endpoint_contract_from_state as _resolve_dns_endpoint_contract_from_state,
    resolve_hetzner_image_contract_from_state as _resolve_hetzner_image_contract_from_state,
    resolve_hetzner_foundation_contract_from_state as _resolve_hetzner_foundation_contract_from_state,
    resolve_powerdns_contract_from_state as _resolve_powerdns_contract_from_state,
    resolve_network_contract_from_state as _resolve_network_contract_from_state,
    resolve_prefixed_db_contract_from_state as _resolve_prefixed_db_contract_from_state,
    resolve_prefixed_repo_contract_from_state as _resolve_prefixed_repo_contract_from_state,
    resolve_postgresql_dr_source_contract_from_state as _resolve_postgresql_dr_source_contract_from_state,
    resolve_project_contract_from_state as _resolve_project_contract_from_state,
    resolve_repo_contract_from_state as _resolve_repo_contract_from_state,
    resolve_reverse_ssh_contract_from_state as _resolve_reverse_ssh_contract_from_state,
    resolve_router_contract_from_state as _resolve_router_contract_from_state,
    resolve_ssh_keys_from_init as _resolve_ssh_keys_from_init,
    resolve_gcp_vm_zone_from_init as _resolve_gcp_vm_zone_from_init,
    resolve_target_host_from_state as _resolve_target_host_from_state,
    resolve_vyos_artifact_contract_from_state as _resolve_vyos_artifact_contract_from_state,
)
from hyops.runtime.presets import resolve_preset_overlay
from hyops.validators.registry import ModuleValidationError, validate_module_inputs


@dataclass(frozen=True)
class ModuleResolved:
    module_ref: str
    module_dir: Path
    spec: dict[str, Any]
    inputs: dict[str, Any]
    execution: dict[str, Any]
    required_credentials: list[str]
    dependencies: list[dict[str, Any]]
    dependency_warnings: list[str]
    outputs_publish: list[str]


def _invocation_context(
    lifecycle_command: str | None, invocation_command: str | None
) -> dict[str, str]:
    lifecycle = str(lifecycle_command or "").strip().lower()
    invocation = str(invocation_command or lifecycle_command or "").strip().lower()
    return {
        key: value
        for key, value in (
            ("_hyops_lifecycle_command", lifecycle),
            ("_hyops_invocation_command", invocation),
        )
        if value
    }


def validate_resolved_module_inputs(
    resolved: ModuleResolved,
    *,
    lifecycle_command: str | None = None,
    invocation_command: str | None = None,
) -> None:
    inputs = {**resolved.inputs, **_invocation_context(lifecycle_command, invocation_command)}
    try:
        validate_module_inputs(resolved.module_ref, inputs)
    except ModuleValidationError as exc:
        raise ValueError(f"input validation failed for {resolved.module_ref}: {exc}") from exc


def load_module_inputs(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"malformed inputs YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"invalid YAML object: {path}")
    return data


def _merge_operator_inputs(target: dict[str, Any], operator: dict[str, Any]) -> None:
    """Apply operator inputs without letting blank strings erase imported state."""
    for key, value in operator.items():
        if isinstance(value, dict):
            current = target.get(key)
            if isinstance(current, dict):
                _merge_operator_inputs(current, value)
                continue
        if isinstance(value, str) and not value.strip():
            current = target.get(key)
            if isinstance(current, str) and current.strip():
                continue
        target[key] = value


def _prepare_inputs(
    spec: dict[str, Any],
    module_ref: str,
    operator_inputs: dict[str, Any],
    *,
    include_env: bool,
) -> tuple[dict[str, Any], ModuleInputSchema]:
    spec_inputs = spec.get("inputs", {})
    if not isinstance(spec_inputs, dict):
        raise ValueError("spec.inputs must be a mapping")
    defaults = spec_inputs.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ValueError("spec.inputs.defaults must be a mapping")
    schema = module_input_schema(spec_inputs)
    inputs = resolve_preset_overlay(
        module_ref=module_ref,
        defaults=defaults,
        spec_inputs=spec_inputs,
        operator_inputs=operator_inputs,
    )
    static_inputs = deepcopy(inputs)
    _merge_operator_inputs(static_inputs, deepcopy(operator_inputs))
    schema.validate(
        _apply_env_overrides(static_inputs) if include_env else static_inputs,
        partial=True,
    )
    return inputs, schema


def validate_static_module_inputs(
    spec: dict[str, Any], operator_inputs: dict[str, Any], *, include_env: bool = False
) -> None:
    _prepare_inputs(spec, spec["module_ref"], operator_inputs, include_env=include_env)


def _resolve_execution(spec: dict[str, Any]) -> dict[str, Any]:
    raw_exec = spec.get("execution") or {}
    if not isinstance(raw_exec, dict):
        raise ValueError("spec.execution must be a mapping")

    driver = str(raw_exec.get("driver") or "").strip()
    profile = str(raw_exec.get("profile") or "").strip()
    pack_ref = raw_exec.get("pack_ref") or {}
    if not isinstance(pack_ref, dict):
        raise ValueError("spec.execution.pack_ref must be a mapping")
    pack_id = str(pack_ref.get("id") or "").strip()
    if not driver or not profile or not pack_id:
        raise ValueError("spec.execution requires driver, profile, and pack_ref.id")

    prerequisites: dict[str, list[str]] = {}
    for key in ("required_collections", "required_roles"):
        raw_values = raw_exec.get(key, [])
        if not isinstance(raw_values, list) or any(
            not isinstance(value, str) or not value.strip() for value in raw_values
        ):
            raise ValueError(f"spec.execution.{key} must be a list of non-empty strings")
        prerequisites[key] = list(dict.fromkeys(value.strip() for value in raw_values))

    return {
        "driver": driver,
        "profile": profile,
        "pack_id": pack_id,
        "hooks": _resolve_execution_hooks(raw_exec),
        **prerequisites,
    }


def resolve_module_execution(module_ref: str, module_root: Path) -> dict[str, Any]:
    _, _, spec = load_module_spec(module_ref, module_root)
    module_input_schema(spec["inputs"])
    return _resolve_execution(spec)


def resolve_module(
    module_ref: str,
    module_root: Path,
    inputs_file: Path | None,
    state_dir: Path | None = None,
    runtime_root: Path | None = None,
    lifecycle_command: str | None = None,
    invocation_command: str | None = None,
    assumed_state_ok: set[str] | None = None,
    *,
    validate_semantics: bool = True,
) -> ModuleResolved:
    module_ref, module_dir, spec = load_module_spec(module_ref, module_root)
    execution = _resolve_execution(spec)
    pack_id = str(execution["pack_id"])

    required_credentials = _resolve_required_credentials(spec, module_ref, pack_id)
    outputs_publish = _resolve_outputs_publish(spec)

    operator_inputs: dict[str, Any] = {}
    if inputs_file:
        operator_inputs = load_module_inputs(inputs_file)

    inputs, schema = _prepare_inputs(spec, module_ref, operator_inputs, include_env=True)

    state_root = Path(state_dir).expanduser().resolve() if state_dir else None
    dependency_inputs, dependencies, dependency_warnings = _resolve_dependencies(
        spec,
        module_ref,
        state_root,
        assumed_state_ok=assumed_state_ok,
    )
    if dependency_inputs:
        inputs.update(dependency_inputs)

    if operator_inputs:
        _merge_operator_inputs(inputs, operator_inputs)

    inputs = _apply_env_overrides(inputs)
    if dependency_inputs:
        schema.validate(inputs, partial=True)
    inputs.update(_invocation_context(lifecycle_command, invocation_command))

    try:
        if module_ref == "org/gcp/project-factory":
            _resolve_gcp_project_factory_contract_from_init(
                inputs,
                runtime_root=Path(runtime_root).expanduser().resolve() if runtime_root else None,
            )
        if module_ref == "platform/gcp/platform-vm":
            _resolve_gcp_vm_zone_from_init(inputs, state_root=state_root)
        _resolve_target_host_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_inventory_groups_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_kubeconfig_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_dns_endpoint_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_vyos_artifact_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_hetzner_image_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_hetzner_foundation_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_powerdns_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_db_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_prefixed_db_contract_from_state(inputs, prefix="source", state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_prefixed_db_contract_from_state(inputs, prefix="target", state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_network_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_project_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_gke_cluster_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_reverse_ssh_contract_from_state(
            inputs, state_root=state_root, assumed_state_ok=assumed_state_ok
        )
        _resolve_router_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_repo_contract_from_state(inputs, state_root=state_root, assumed_state_ok=assumed_state_ok)
        _resolve_postgresql_backup_contract_from_state(
            inputs, state_root=state_root, assumed_state_ok=assumed_state_ok
        )
        _resolve_postgresql_dr_source_contract_from_state(
            inputs, state_root=state_root, assumed_state_ok=assumed_state_ok
        )
        _resolve_cloudsql_external_replica_contract_from_state(
            inputs, state_root=state_root, assumed_state_ok=assumed_state_ok
        )
        _resolve_cloudsql_target_contract_from_state(
            inputs, state_root=state_root, assumed_state_ok=assumed_state_ok
        )
        _resolve_prefixed_repo_contract_from_state(
            inputs, prefix="secondary", state_root=state_root, assumed_state_ok=assumed_state_ok
        )
        validate_addressing_contract(inputs)
    finally:
        inputs.pop("_hyops_lifecycle_command", None)
        inputs.pop("_hyops_invocation_command", None)

    _resolve_ssh_keys_from_init(inputs, state_root=state_root)
    schema.validate(inputs)

    resolved = ModuleResolved(
        module_ref=module_ref,
        module_dir=module_dir,
        spec=spec,
        inputs=inputs,
        execution=execution,
        required_credentials=required_credentials,
        dependencies=dependencies,
        dependency_warnings=dependency_warnings,
        outputs_publish=outputs_publish,
    )
    if validate_semantics:
        validate_resolved_module_inputs(
            resolved, lifecycle_command=lifecycle_command, invocation_command=invocation_command
        )
    return resolved
