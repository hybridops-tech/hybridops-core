"""Blueprint schema loading and validation helpers."""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from hyops.runtime.module_resolve import validate_static_module_inputs
from hyops.runtime.module_spec import load_module_spec
from hyops.runtime.refs import normalize_module_ref

from .common import as_mapping, as_non_empty_string, bool_field
from .constants import (
    ACTION_SET,
    ADDRESSING_MODE_SET,
    LEGACY_AUTHORITY_SET,
    BLUEPRINT_REF_RE,
    MODE_SET,
    PHASE_SET,
    STEP_ID_RE,
    SUPPORTED_BLUEPRINT_API_VERSIONS,
)
from .contracts import read_step_inputs


AUTHORITY_REF_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
AUTHORITY_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
AUTHORITY_EXPECTED_CHANGE_SET = frozenset({"none", "operation"})
AUTHORITY_UNVERIFIABLE_ACTION_SET = frozenset({"fail", "record"})
STEP_KEYS = {
    "id", "module_ref", "execution_profile", "action", "phase", "requires",
    "with_deps", "skip_if_state_ok", "verify_state_on_skip", "retain_on_destroy",
    "destroy_gate", "destroy_subsumed_by", "optional", "inputs", "inputs_file",
    "state_instance", "presentation", "contracts",
}


def resolve_blueprint_file(ref: str, file_path: str, blueprints_root: Path) -> Path:
    explicit = str(file_path or "").strip()
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"blueprint file not found: {path}")
        return path

    blueprint_ref = str(ref or "").strip()
    if not blueprint_ref:
        raise ValueError("either --ref or --file is required")

    if not BLUEPRINT_REF_RE.fullmatch(blueprint_ref):
        raise ValueError(
            "blueprint ref must match <scope>/<name>@<version>, e.g. onprem/eve-ng@v1"
        )

    base = (blueprints_root / blueprint_ref).resolve()
    for name in ("blueprint.yml", "blueprint.yaml"):
        candidate = base / name
        if candidate.exists():
            return candidate

    raise FileNotFoundError(
        f"blueprint file not found under: {base}. "
        "If the ref is valid in your source checkout, refresh the installed HybridOps payload "
        "(for example rerun install.sh) or use the repo-local CLI until the install is updated."
    )


def load_blueprint(path: Path) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"invalid YAML object: {path}")
    return payload


def validate_blueprint_module_specs(
    blueprint: dict[str, Any], module_root: Path, *, include_env: bool = False
) -> None:
    steps = [(f"step '{step['id']}'", step) for step in blueprint["steps"]]
    archive = blueprint.get("archive_before_destroy")
    if archive:
        steps.append(("archive_before_destroy", archive))

    specs: dict[str, dict[str, Any]] = {}
    for field, step in steps:
        ref = step["module_ref"]
        try:
            if ref not in specs:
                _, _, specs[ref] = load_module_spec(ref, module_root)
            spec = specs[ref]
            inputs = spec.get("inputs")
            if isinstance(inputs, dict) and "schema" in inputs:
                _, operator_inputs = read_step_inputs(step, blueprint)
                validate_static_module_inputs(spec, operator_inputs, include_env=include_env)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise ValueError(f"{field} module_ref {ref!r}: {exc}") from exc


def module_ref_field(value: Any, field: str) -> str:
    normalized = normalize_module_ref(as_non_empty_string(value, field))
    if not normalized:
        raise ValueError(f"{field} is invalid")
    return normalized


def module_ref_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    out: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(value, start=1):
        ref = module_ref_field(item, f"{field}[{idx}]")
        if ref in seen:
            continue
        seen.add(ref)
        out.append(ref)
    return out


def validate_policy(raw_policy: Any) -> dict[str, Any]:
    defaults = {
        "fail_fast": True,
        "evidence_required": True,
        "ipam_authority": "none",
        "netbox_live_api_check": False,
    }
    if raw_policy is None:
        return defaults

    policy = as_mapping(raw_policy, "policy")
    allowed = {"fail_fast", "evidence_required", "ipam_authority", "netbox_live_api_check"}
    unknown = sorted([str(k) for k in policy.keys() if str(k) not in allowed])
    if unknown:
        raise ValueError(f"policy has unknown keys: {', '.join(unknown)}")

    out = dict(defaults)
    if "fail_fast" in policy:
        out["fail_fast"] = bool_field(policy.get("fail_fast"), "policy.fail_fast")
    if "evidence_required" in policy:
        out["evidence_required"] = bool_field(
            policy.get("evidence_required"),
            "policy.evidence_required",
        )
    if "ipam_authority" in policy:
        authority = as_non_empty_string(policy.get("ipam_authority"), "policy.ipam_authority").lower()
        if authority not in LEGACY_AUTHORITY_SET:
            raise ValueError(
                "policy.ipam_authority must be one of: "
                f"{', '.join(sorted(LEGACY_AUTHORITY_SET))}"
            )
        out["ipam_authority"] = authority
    if "netbox_live_api_check" in policy:
        out["netbox_live_api_check"] = bool_field(
            policy.get("netbox_live_api_check"),
            "policy.netbox_live_api_check",
        )
    return out


def validate_authorities(raw_authorities: Any) -> dict[str, dict[str, Any]]:
    if raw_authorities is None:
        return {}
    authorities = as_mapping(raw_authorities, "authorities")
    out: dict[str, dict[str, Any]] = {}
    for raw_ref, raw_declaration in authorities.items():
        logical_ref = str(raw_ref or "").strip().lower()
        if not AUTHORITY_REF_RE.fullmatch(logical_ref):
            raise ValueError(
                "authorities keys must match ^[a-z][a-z0-9_]{0,63}$"
            )
        declaration = as_mapping(raw_declaration, f"authorities.{logical_ref}")
        allowed = {"capability", "provider", "config"}
        unknown = sorted(str(key) for key in declaration if str(key) not in allowed)
        if unknown:
            raise ValueError(
                f"authorities.{logical_ref} has unknown keys: {', '.join(unknown)}"
            )
        capability = as_non_empty_string(
            declaration.get("capability"),
            f"authorities.{logical_ref}.capability",
        ).lower()
        provider = as_non_empty_string(
            declaration.get("provider"),
            f"authorities.{logical_ref}.provider",
        ).lower()
        if not AUTHORITY_TOKEN_RE.fullmatch(capability):
            raise ValueError(f"authorities.{logical_ref}.capability has invalid format")
        if not AUTHORITY_TOKEN_RE.fullmatch(provider):
            raise ValueError(f"authorities.{logical_ref}.provider has invalid format")
        config = declaration.get("config")
        if config is not None:
            config = as_mapping(config, f"authorities.{logical_ref}.config")
        out[logical_ref] = {
            "capability": capability,
            "provider": provider,
            "config": dict(config or {}),
        }
    return out


def topological_order(steps: list[dict[str, Any]]) -> list[str]:
    by_id = {s["id"]: s for s in steps}
    visiting: list[str] = []
    visited: set[str] = set()
    order: list[str] = []

    def dfs(step_id: str) -> None:
        if step_id in visited:
            return
        if step_id in visiting:
            cycle = " -> ".join([*visiting, step_id])
            raise ValueError(f"blueprint dependency cycle detected: {cycle}")

        visiting.append(step_id)
        for dep_id in by_id[step_id]["requires"]:
            dfs(dep_id)
        visiting.pop()

        visited.add(step_id)
        order.append(step_id)

    for step in steps:
        dfs(step["id"])

    return order


def validate_blueprint(spec: dict[str, Any], path: Path) -> dict[str, Any]:
    kind = as_non_empty_string(spec.get("kind"), "kind")
    if kind != "BlueprintSpec":
        raise ValueError("kind must be BlueprintSpec")

    api_version = as_non_empty_string(spec.get("api_version"), "api_version")
    if api_version not in SUPPORTED_BLUEPRINT_API_VERSIONS:
        raise ValueError(
            "api_version must be one of: "
            f"{', '.join(sorted(SUPPORTED_BLUEPRINT_API_VERSIONS))}"
        )

    blueprint_ref = as_non_empty_string(spec.get("blueprint_ref"), "blueprint_ref")
    if not BLUEPRINT_REF_RE.fullmatch(blueprint_ref):
        raise ValueError(
            "blueprint_ref must match <scope>/<name>@<version>, e.g. onprem/eve-ng@v1"
        )

    mode = str(spec.get("mode") or "hybrid").strip().lower()
    if mode not in MODE_SET:
        raise ValueError(f"mode must be one of: {', '.join(sorted(MODE_SET))}")

    metadata = spec.get("metadata")
    if metadata is not None:
        as_mapping(metadata, "metadata")
    policy = validate_policy(spec.get("policy"))
    authorities = validate_authorities(spec.get("authorities"))
    raw_recoverable = spec.get("recoverable_secrets") or []
    if not isinstance(raw_recoverable, list):
        raise ValueError("recoverable_secrets must be a list")
    recoverable_secrets: list[str] = []
    for idx, value in enumerate(raw_recoverable, start=1):
        name = as_non_empty_string(value, f"recoverable_secrets[{idx}]")
        if name not in recoverable_secrets:
            recoverable_secrets.append(name)
    access: dict[str, Any] = {}
    if spec.get("access") is not None:
        raw_access = as_mapping(spec.get("access"), "access")
        access_type = as_non_empty_string(raw_access.get("type"), "access.type")
        if access_type not in {
            "direct-http",
            "ssh-forward",
            "ssh-tcp-forward",
            "gcp-iap-http",
            "gcp-iap-ssh-forward",
            "linux-host-http",
        }:
            raise ValueError(
                "access.type must be direct-http, ssh-forward, ssh-tcp-forward, "
                "gcp-iap-http, gcp-iap-ssh-forward, or linux-host-http"
            )
        state_ref = str(raw_access.get("state_ref") or "").strip()
        if access_type != "linux-host-http":
            state_ref = as_non_empty_string(
                raw_access.get("state_ref"), "access.state_ref"
            )
        scheme = str(raw_access.get("scheme") or "http").strip().lower()
        if scheme not in {"http", "https"}:
            raise ValueError("access.scheme must be http or https")
        access = {
            "type": access_type,
            "state_ref": state_ref,
            "host": str(raw_access.get("host") or "").strip(),
            "scheme": scheme,
            "remote_port": int(raw_access.get("remote_port") or 80),
            "local_port": int(raw_access.get("local_port") or 0),
            "path": str(raw_access.get("path") or "/").strip() or "/",
            "open_browser": bool(raw_access.get("open_browser", True)),
            "ssh_user": str(raw_access.get("ssh_user") or "").strip(),
            "ssh_key_file": str(raw_access.get("ssh_key_file") or "").strip(),
            "native_console_mode": str(
                raw_access.get("native_console_mode") or ""
            ).strip(),
            "native_console_username": str(
                raw_access.get("native_console_username") or ""
            ).strip(),
            "native_console_password_env": str(
                raw_access.get("native_console_password_env") or ""
            ).strip(),
            "guest_network_label": str(
                raw_access.get("guest_network_label") or ""
            ).strip(),
            "guest_gateway": str(raw_access.get("guest_gateway") or "").strip(),
            "guest_dhcp_range": str(
                raw_access.get("guest_dhcp_range") or ""
            ).strip(),
            "offer_destroy_on_close": bool_field(
                raw_access.get("offer_destroy_on_close"),
                "access.offer_destroy_on_close",
            ),
        }
        if not 1 <= access["remote_port"] <= 65535:
            raise ValueError("access.remote_port must be between 1 and 65535")
        if access["local_port"] and not 1 <= access["local_port"] <= 65535:
            raise ValueError("access.local_port must be between 1 and 65535")
        if access_type in {
            "ssh-forward",
            "ssh-tcp-forward",
            "gcp-iap-ssh-forward",
        }:
            if not access["ssh_user"]:
                raise ValueError(
                    "access.ssh_user is required for SSH-forward access"
                )
            if not access["ssh_key_file"]:
                raise ValueError(
                    "access.ssh_key_file is required for SSH-forward access"
                )
        if access_type == "linux-host-http":
            if not access["host"]:
                raise ValueError("access.host is required for linux-host-http")
            local_hosts = {"localhost", "127.0.0.1", "::1"}
            if access["host"] not in local_hosts:
                raise ValueError(
                    "access.host must be loopback for linux-host-http"
                )
        if access["native_console_mode"] not in {"", "eve-ng-qemu", "gns3-api"}:
            raise ValueError(
                "access.native_console_mode must be eve-ng-qemu or gns3-api when set"
            )
        if access["native_console_mode"] == "gns3-api":
            if not access["native_console_username"]:
                raise ValueError(
                    "access.native_console_username is required for gns3-api consoles"
                )
            if not access["native_console_password_env"]:
                raise ValueError(
                    "access.native_console_password_env is required for gns3-api consoles"
                )
        guest_fields = [
            access["guest_network_label"],
            access["guest_gateway"],
            access["guest_dhcp_range"],
        ]
        if any(guest_fields) and not all(guest_fields):
            raise ValueError(
                "access guest network guidance requires guest_network_label, "
                "guest_gateway, and guest_dhcp_range"
            )
        raw_automation = raw_access.get("automation")
        if raw_automation is not None:
            automation = as_mapping(raw_automation, "access.automation")
            discovery_mode = str(
                automation.get("discovery_mode") or "dnsmasq-leases"
            ).strip()
            if discovery_mode not in {"dnsmasq-leases", "containerlab-inspect"}:
                raise ValueError(
                    "access.automation.discovery_mode must be dnsmasq-leases or "
                    "containerlab-inspect"
                )
            management_cidr = as_non_empty_string(
                automation.get("management_cidr"),
                "access.automation.management_cidr",
            )
            management_gateway = as_non_empty_string(
                automation.get("management_gateway"),
                "access.automation.management_gateway",
            )
            try:
                management_network = ipaddress.ip_network(
                    management_cidr,
                    strict=False,
                )
                gateway_address = ipaddress.ip_address(management_gateway)
            except ValueError as exc:
                raise ValueError(
                    "access.automation requires a valid IPv4 management network"
                ) from exc
            if management_network.version != 4 or gateway_address.version != 4:
                raise ValueError("access.automation supports IPv4 management networks")
            if gateway_address not in management_network:
                raise ValueError(
                    "access.automation.management_gateway must be inside management_cidr"
                )
            management_dhcp_range = ""
            lease_file = ""
            discovery_topology_path = ""
            if discovery_mode == "dnsmasq-leases":
                management_dhcp_range = as_non_empty_string(
                    automation.get("management_dhcp_range"),
                    "access.automation.management_dhcp_range",
                )
                try:
                    dhcp_start_raw, dhcp_end_raw = management_dhcp_range.split("-", 1)
                    dhcp_start = ipaddress.ip_address(dhcp_start_raw.strip())
                    dhcp_end = ipaddress.ip_address(dhcp_end_raw.strip())
                except ValueError as exc:
                    raise ValueError(
                        "access.automation.management_dhcp_range must be START-END"
                    ) from exc
                reserved_addresses = {
                    management_network.network_address,
                    management_network.broadcast_address,
                }
                if (
                    dhcp_start.version != 4
                    or dhcp_end.version != 4
                    or dhcp_start not in management_network
                    or dhcp_end not in management_network
                    or int(dhcp_start) > int(dhcp_end)
                    or dhcp_start in reserved_addresses
                    or dhcp_end in reserved_addresses
                    or int(dhcp_start) <= int(gateway_address) <= int(dhcp_end)
                ):
                    raise ValueError(
                        "access.automation.management_dhcp_range must contain an "
                        "ordered, usable range inside management_cidr"
                    )
                lease_file = as_non_empty_string(
                    automation.get("lease_file"),
                    "access.automation.lease_file",
                )
                if not lease_file.startswith("/"):
                    raise ValueError(
                        "access.automation.lease_file must be an absolute path"
                    )
            else:
                discovery_topology_path = str(
                    automation.get("discovery_topology_path") or ""
                ).strip()
                if discovery_topology_path and not discovery_topology_path.startswith("/"):
                    raise ValueError(
                        "access.automation.discovery_topology_path must be an absolute path"
                    )
                if (
                    discovery_topology_path
                    and ".." in PurePosixPath(discovery_topology_path).parts
                ):
                    raise ValueError(
                        "access.automation.discovery_topology_path must not traverse parent directories"
                    )
            local_socks_port = int(automation.get("local_socks_port") or 0)
            if local_socks_port and not 1 <= local_socks_port <= 65535:
                raise ValueError(
                    "access.automation.local_socks_port must be between 1 and 65535"
                )
            access["automation"] = {
                "management_network_label": as_non_empty_string(
                    automation.get("management_network_label"),
                    "access.automation.management_network_label",
                ),
                "management_cidr": str(management_network),
                "management_gateway": str(gateway_address),
                "management_dhcp_range": management_dhcp_range,
                "lease_file": lease_file,
                "discovery_topology_path": discovery_topology_path,
                "discovery_mode": discovery_mode,
                "default_user": str(
                    automation.get("default_user") or "admin"
                ).strip()
                or "admin",
                "local_socks_port": local_socks_port,
            }

    archive_before_destroy: dict[str, Any] = {}
    if spec.get("archive_before_destroy") is not None:
        raw_archive = as_mapping(
            spec.get("archive_before_destroy"), "archive_before_destroy"
        )
        allowed = {
            "module_ref",
            "state_instance",
            "inputs",
            "contract_prefix",
            "contents_label",
            "node_state",
            "restore_overwrite_default",
        }
        unknown = sorted(str(key) for key in raw_archive if str(key) not in allowed)
        if unknown:
            raise ValueError(
                "archive_before_destroy has unknown keys: " + ", ".join(unknown)
            )
        archive_inputs = raw_archive.get("inputs")
        if archive_inputs is not None:
            archive_inputs = as_mapping(
                archive_inputs, "archive_before_destroy.inputs"
            )
        archive_before_destroy = {
            "module_ref": module_ref_field(
                raw_archive.get("module_ref"),
                "archive_before_destroy.module_ref",
            ),
            "state_instance": as_non_empty_string(
                raw_archive.get("state_instance"),
                "archive_before_destroy.state_instance",
            ),
            "inputs": archive_inputs if isinstance(archive_inputs, dict) else {},
            "contract_prefix": as_non_empty_string(
                raw_archive.get("contract_prefix", "eveng_lab_archive"),
                "archive_before_destroy.contract_prefix",
            ),
            "contents_label": as_non_empty_string(
                raw_archive.get("contents_label", "lab definitions"),
                "archive_before_destroy.contents_label",
            ),
            "node_state": bool_field(
                raw_archive.get("node_state", True),
                "archive_before_destroy.node_state",
            ),
            "restore_overwrite_default": bool_field(
                raw_archive.get("restore_overwrite_default", False),
                "archive_before_destroy.restore_overwrite_default",
            ),
        }
        if not re.fullmatch(
            r"[a-z][a-z0-9_]*",
            archive_before_destroy["contract_prefix"],
        ):
            raise ValueError(
                "archive_before_destroy.contract_prefix must be a lowercase "
                "input/output prefix"
            )

    raw_steps = spec.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("steps must be a non-empty list")

    steps: list[dict[str, Any]] = []
    step_ids: set[str] = set()

    for idx, raw in enumerate(raw_steps, start=1):
        step = as_mapping(raw, f"steps[{idx}]")
        step_id = as_non_empty_string(step.get("id"), f"steps[{idx}].id")
        if not STEP_ID_RE.fullmatch(step_id):
            raise ValueError(f"steps[{idx}].id has invalid format: {step_id!r}")
        unknown = sorted(str(key) for key in step if key not in STEP_KEYS)
        if unknown:
            raise ValueError(
                f"steps[{idx}] ({step_id!r}) has unknown keys: {', '.join(unknown)}"
            )
        if step_id in step_ids:
            raise ValueError(f"duplicate step id: {step_id}")
        step_ids.add(step_id)

        module_ref = module_ref_field(step.get("module_ref"), f"steps[{idx}].module_ref")
        execution_profile = str(step.get("execution_profile") or "").strip()
        if execution_profile and not re.fullmatch(
            r"[a-z0-9][a-z0-9@._-]*", execution_profile
        ):
            raise ValueError(f"steps[{idx}].execution_profile has invalid format")

        action = str(step.get("action") or "deploy").strip().lower()
        if action not in ACTION_SET:
            raise ValueError(
                f"steps[{idx}].action must be one of: {', '.join(sorted(ACTION_SET))}"
            )

        phase = str(step.get("phase") or "").strip().lower()
        if not phase:
            if mode == "bootstrap":
                phase = "bootstrap"
            elif mode == "authoritative":
                phase = "authoritative"
            else:
                phase = "operations"
        if phase not in PHASE_SET:
            raise ValueError(f"steps[{idx}].phase must be one of: {', '.join(sorted(PHASE_SET))}")

        raw_requires = step.get("requires")
        requires: list[str] = []
        if raw_requires is not None:
            if not isinstance(raw_requires, list):
                raise ValueError(f"steps[{idx}].requires must be a list when set")
            seen_req: set[str] = set()
            for r_idx, ref in enumerate(raw_requires, start=1):
                req_id = as_non_empty_string(ref, f"steps[{idx}].requires[{r_idx}]")
                if req_id in seen_req:
                    continue
                seen_req.add(req_id)
                requires.append(req_id)

        inputs = step.get("inputs")
        if inputs is not None:
            as_mapping(inputs, f"steps[{idx}].inputs")

        inputs_file = step.get("inputs_file")
        if inputs_file is not None:
            as_non_empty_string(inputs_file, f"steps[{idx}].inputs_file")
        state_instance = ""
        if step.get("state_instance") is not None:
            from hyops.runtime.module_state import normalize_state_instance

            token = as_non_empty_string(step.get("state_instance"), f"steps[{idx}].state_instance")
            norm_token = normalize_state_instance(token)
            state_instance = norm_token or ""

        destroy_subsumed_by = ""
        if step.get("destroy_subsumed_by") is not None:
            destroy_subsumed_by = as_non_empty_string(
                step.get("destroy_subsumed_by"),
                f"steps[{idx}].destroy_subsumed_by",
            )

        presentation: dict[str, Any] = {}
        raw_presentation = step.get("presentation")
        if raw_presentation is not None:
            presentation_map = as_mapping(
                raw_presentation,
                f"steps[{idx}].presentation",
            )
            allowed = {"label", "success", "items_label", "items"}
            unknown = sorted(
                str(key)
                for key in presentation_map.keys()
                if str(key) not in allowed
            )
            if unknown:
                raise ValueError(
                    f"steps[{idx}].presentation has unknown keys: "
                    f"{', '.join(unknown)}"
                )
            for key in ("label", "success", "items_label"):
                if presentation_map.get(key) is not None:
                    presentation[key] = as_non_empty_string(
                        presentation_map.get(key),
                        f"steps[{idx}].presentation.{key}",
                    )
            raw_items = presentation_map.get("items")
            if raw_items is not None:
                if not isinstance(raw_items, list):
                    raise ValueError(
                        f"steps[{idx}].presentation.items must be a list"
                    )
                presentation["items"] = [
                    as_non_empty_string(
                        item,
                        f"steps[{idx}].presentation.items[{item_idx}]",
                    )
                    for item_idx, item in enumerate(raw_items, start=1)
                ]

        contracts: dict[str, Any] = {
            "addressing_mode": "static",
            "requires_module_state_ok": [],
            "requires_authority": "none",
        }
        raw_contracts = step.get("contracts")
        if raw_contracts is not None:
            contract_map = as_mapping(raw_contracts, f"steps[{idx}].contracts")
            allowed = {
                "addressing_mode",
                "requires_module_state_ok",
                "requires_authority",
                "authority_observation",
            }
            unknown = sorted([str(k) for k in contract_map.keys() if str(k) not in allowed])
            if unknown:
                raise ValueError(
                    f"steps[{idx}].contracts has unknown keys: {', '.join(unknown)}"
                )

            if "addressing_mode" in contract_map:
                addressing_mode = as_non_empty_string(
                    contract_map.get("addressing_mode"),
                    f"steps[{idx}].contracts.addressing_mode",
                ).lower()
                if addressing_mode not in ADDRESSING_MODE_SET:
                    raise ValueError(
                        f"steps[{idx}].contracts.addressing_mode must be one of: "
                        f"{', '.join(sorted(ADDRESSING_MODE_SET))}"
                    )
                contracts["addressing_mode"] = addressing_mode

            if "requires_module_state_ok" in contract_map:
                contracts["requires_module_state_ok"] = module_ref_list(
                    contract_map.get("requires_module_state_ok"),
                    f"steps[{idx}].contracts.requires_module_state_ok",
                )

            if "requires_authority" in contract_map:
                raw_authority = contract_map.get("requires_authority")
                if isinstance(raw_authority, dict):
                    requirement = as_mapping(
                        raw_authority,
                        f"steps[{idx}].contracts.requires_authority",
                    )
                    allowed_requirement = {"ref", "capability"}
                    unknown_requirement = sorted(
                        str(key)
                        for key in requirement
                        if str(key) not in allowed_requirement
                    )
                    if unknown_requirement:
                        raise ValueError(
                            f"steps[{idx}].contracts.requires_authority has unknown keys: "
                            f"{', '.join(unknown_requirement)}"
                        )
                    logical_ref = as_non_empty_string(
                        requirement.get("ref"),
                        f"steps[{idx}].contracts.requires_authority.ref",
                    ).lower()
                    capability = as_non_empty_string(
                        requirement.get("capability"),
                        f"steps[{idx}].contracts.requires_authority.capability",
                    ).lower()
                    if not AUTHORITY_REF_RE.fullmatch(logical_ref):
                        raise ValueError(
                            f"steps[{idx}].contracts.requires_authority.ref has invalid format"
                        )
                    if not AUTHORITY_TOKEN_RE.fullmatch(capability):
                        raise ValueError(
                            f"steps[{idx}].contracts.requires_authority.capability has invalid format"
                        )
                    contracts["requires_authority"] = {
                        "ref": logical_ref,
                        "capability": capability,
                    }
                else:
                    authority = as_non_empty_string(
                        raw_authority,
                        f"steps[{idx}].contracts.requires_authority",
                    ).lower()
                    if authority not in LEGACY_AUTHORITY_SET and not AUTHORITY_REF_RE.fullmatch(authority):
                        raise ValueError(
                            f"steps[{idx}].contracts.requires_authority must be a logical "
                            "authority reference or the legacy value netbox/none"
                        )
                    contracts["requires_authority"] = authority

            if "authority_observation" in contract_map:
                observation = as_mapping(
                    contract_map.get("authority_observation"),
                    f"steps[{idx}].contracts.authority_observation",
                )
                allowed_observation = {"expected_change", "on_unverifiable"}
                unknown_observation = sorted(
                    str(key)
                    for key in observation
                    if str(key) not in allowed_observation
                )
                if unknown_observation:
                    raise ValueError(
                        f"steps[{idx}].contracts.authority_observation has unknown keys: "
                        f"{', '.join(unknown_observation)}"
                    )
                expected_change = as_non_empty_string(
                    observation.get("expected_change"),
                    f"steps[{idx}].contracts.authority_observation.expected_change",
                ).lower()
                if expected_change not in AUTHORITY_EXPECTED_CHANGE_SET:
                    raise ValueError(
                        f"steps[{idx}].contracts.authority_observation.expected_change "
                        "must be one of: none, operation"
                    )
                on_unverifiable = str(
                    observation.get("on_unverifiable") or "fail"
                ).strip().lower()
                if on_unverifiable not in AUTHORITY_UNVERIFIABLE_ACTION_SET:
                    raise ValueError(
                        f"steps[{idx}].contracts.authority_observation.on_unverifiable "
                        "must be one of: fail, record"
                    )
                contracts["authority_observation"] = {
                    "expected_change": expected_change,
                    "on_unverifiable": on_unverifiable,
                }

        authority_requirement = contracts["requires_authority"]
        if isinstance(authority_requirement, dict):
            logical_ref = authority_requirement["ref"]
            capability = authority_requirement["capability"]
            declaration = authorities.get(logical_ref)
            if declaration is None:
                raise ValueError(
                    f"steps[{idx}] requires missing authority binding '{logical_ref}'"
                )
            if declaration["capability"] != capability:
                raise ValueError(
                    f"steps[{idx}] authority capability mismatch: '{logical_ref}' "
                    f"declares '{declaration['capability']}', requires '{capability}'"
                )
        elif authority_requirement not in LEGACY_AUTHORITY_SET:
            declaration = authorities.get(authority_requirement)
            if declaration is None:
                raise ValueError(
                    f"steps[{idx}] requires missing authority binding '{authority_requirement}'"
                )

        if (
            "authority_observation" in contracts
            and not isinstance(authority_requirement, dict)
            and authority_requirement in {"none", ""}
        ):
            raise ValueError(
                f"steps[{idx}] authority_observation requires an authority binding"
            )

        if contracts["addressing_mode"] == "ipam":
            if not isinstance(authority_requirement, dict) and authority_requirement in {"none", ""}:
                raise ValueError(
                    f"steps[{idx}] uses addressing_mode=ipam and must require an "
                    "inventory_ipam authority"
                )
            if isinstance(authority_requirement, dict):
                required_capability = authority_requirement["capability"]
            elif authority_requirement == "netbox":
                required_capability = "inventory_ipam"
            else:
                required_capability = authorities[authority_requirement]["capability"]
            if required_capability != "inventory_ipam":
                raise ValueError(
                    f"steps[{idx}] uses addressing_mode=ipam but authority capability is "
                    f"'{required_capability}', expected 'inventory_ipam'"
                )

        steps.append(
            {
                "id": step_id,
                "module_ref": module_ref,
                "execution_profile": execution_profile,
                "action": action,
                "phase": phase,
                "requires": requires,
                "with_deps": bool_field(step.get("with_deps"), f"steps[{idx}].with_deps"),
                "skip_if_state_ok": bool_field(
                    step.get("skip_if_state_ok"),
                    f"steps[{idx}].skip_if_state_ok",
                ),
                "verify_state_on_skip": bool_field(
                    step.get("verify_state_on_skip"),
                    f"steps[{idx}].verify_state_on_skip",
                ),
                "retain_on_destroy": bool_field(
                    step.get("retain_on_destroy"),
                    f"steps[{idx}].retain_on_destroy",
                ),
                "destroy_subsumed_by": destroy_subsumed_by,
                "destroy_gate": bool_field(
                    step.get("destroy_gate"),
                    f"steps[{idx}].destroy_gate",
                ),
                "optional": bool_field(step.get("optional"), f"steps[{idx}].optional"),
                "inputs": inputs if isinstance(inputs, dict) else None,
                "inputs_file": str(inputs_file).strip() if isinstance(inputs_file, str) else "",
                "state_instance": state_instance,
                "presentation": presentation,
                "contracts": contracts,
            }
        )

    id_set = {s["id"] for s in steps}
    by_id = {s["id"]: s for s in steps}

    def depends_on(step_id: str, required_id: str) -> bool:
        pending = list(by_id[step_id]["requires"])
        visited: set[str] = set()
        while pending:
            candidate = pending.pop()
            if candidate == required_id:
                return True
            if candidate in visited or candidate not in by_id:
                continue
            visited.add(candidate)
            pending.extend(by_id[candidate]["requires"])
        return False

    for step in steps:
        for req in step["requires"]:
            if req not in id_set:
                raise ValueError(f"step '{step['id']}' requires unknown step '{req}'")
        if step["destroy_gate"]:
            if not step["requires"]:
                raise ValueError(
                    f"step '{step['id']}' uses destroy_gate and must declare requires"
                )
            if step["optional"] or step["retain_on_destroy"]:
                raise ValueError(
                    f"step '{step['id']}' destroy_gate cannot be optional or retained"
                )
        destroy_parent = step["destroy_subsumed_by"]
        if destroy_parent:
            if destroy_parent not in id_set:
                raise ValueError(
                    f"step '{step['id']}' destroy_subsumed_by references unknown step "
                    f"'{destroy_parent}'"
                )
            if not depends_on(step["id"], destroy_parent):
                raise ValueError(
                    f"step '{step['id']}' destroy_subsumed_by must reference an "
                    "upstream dependency"
                )
            if step["retain_on_destroy"] or step["destroy_gate"]:
                raise ValueError(
                    f"step '{step['id']}' destroy_subsumed_by cannot be retained or a destroy gate"
                )

    order = topological_order(steps)

    return {
        "path": str(path),
        "api_version": api_version,
        "blueprint_ref": blueprint_ref,
        "mode": mode,
        "metadata": metadata if isinstance(metadata, dict) else {},
        "policy": policy,
        "authorities": authorities,
        "recoverable_secrets": recoverable_secrets,
        "access": access,
        "archive_before_destroy": archive_before_destroy,
        "steps": steps,
        "order": order,
    }
