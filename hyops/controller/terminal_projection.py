"""Project a committed engine record into the contract's terminal status."""

from dataclasses import replace
from datetime import UTC, datetime

from hyops.authority.models import AuthorityDenial
from hyops.continuity.api import (
    ApiCondition,
    ApiResource,
    ApiStatus,
    RecoverySetIdentity,
    TerminalEvidenceReference,
    v1alpha1,
)
from hyops.continuity.models import TERMINAL_RECORD_SCHEMA_VERSION
from hyops.continuity.validation import is_sha256_digest, is_token

from .references import ReferenceBindingError

_RETIREMENT_BLOCKED = "RetirementBlocked"
_DENIAL_STATUS = {
    AuthorityDenial.RESOURCE_IDENTITY_CHANGED: (
        "ResourceIdentityChanged",
        "A resource no longer matches the approved identity.",
    ),
    AuthorityDenial.SOURCE_STATE_CHANGED: (
        "SourceStateChanged",
        "The source no longer matches the approved state.",
    ),
    AuthorityDenial.REPLACEMENT_STATE_MISMATCH: (
        "ReplacementStateMismatch",
        "The replacement does not match the approved state.",
    ),
    AuthorityDenial.CLIENT_NOT_ON_REPLACEMENT: (
        "ClientNotOnReplacement",
        "The declared client is not using the replacement.",
    ),
    AuthorityDenial.SOURCE_FENCE_REQUIRED: (
        "SourceFenceRequired",
        "The declared client login must be disabled on the source.",
    ),
    AuthorityDenial.SOURCE_CLIENTS_PRESENT: (
        "SourceClientsPresent",
        "The source still has sessions for the declared client login.",
    ),
    AuthorityDenial.HANDOFF_UNVERIFIED: (
        "HandoffUnverified",
        "The handoff could not be verified.",
    ),
}


def _invalid() -> ReferenceBindingError:
    return ReferenceBindingError("InvalidTerminalRecord")


def _outcome(record: dict) -> str:
    if not isinstance(record, dict) or (
        record.get("schema_version") != TERMINAL_RECORD_SCHEMA_VERSION
        or record.get("kind") != "ContinuityOperationRecord"
        or not isinstance(record.get("stages"), list)
    ):
        raise _invalid()
    match record.get("status"), record.get("closure"):
        case "succeeded", "completed":
            return "Succeeded"
        case "recovered", "recovered":
            return "Recovered"
        case "failed", ("none" | "recovery_failed"):
            return "Failed"
        case _:
            raise _invalid()


def _stage_evidence(items: object) -> dict:
    if not isinstance(items, list):
        raise _invalid()
    evidence = {}
    for item in items:
        if not isinstance(item, dict) or (
            not is_token(item.get("name"))
            or not is_token(item.get("role"))
            or not is_sha256_digest(item.get("digest"))
            or item["name"] in evidence
        ):
            raise _invalid()
        evidence[item["name"]] = item
    return evidence


def _producer_sets(
    resource: ApiResource, record: dict, phase: str
) -> tuple[RecoverySetIdentity, ...]:
    stages = {s.id for s in resource.spec.stages}
    attempted = set()
    outputs = {}
    for step in record["stages"]:
        if not isinstance(step, dict) or not is_token(step.get("stage_id")):
            raise _invalid()
        stage_id = step["stage_id"]
        if stage_id not in stages or stage_id in attempted:
            raise _invalid()
        attempted.add(stage_id)
        evidence = _stage_evidence(step.get("evidence", []))
        if step.get("status") == "succeeded":
            outputs[stage_id] = evidence
        elif step.get("status") not in ("failed", "denied") or evidence:
            raise _invalid()
    if phase == "Succeeded" and outputs.keys() != stages:
        raise _invalid()
    if phase == "Recovered":
        cleanup = [step.get("recovery_status") for step in record["stages"]]
        if "succeeded" not in cleanup or any(
            value not in ("succeeded", "not_required") for value in cleanup
        ):
            raise _invalid()
    if record["closure"] == "recovery_failed" and not attempted:
        raise _invalid()
    result = []
    for declaration in resource.spec.recovery_sets:
        if declaration.stage not in outputs:
            continue
        item = outputs[declaration.stage].get(declaration.evidence)
        if item is None or item["role"] != declaration.role:
            raise _invalid()
        result.append(
            RecoverySetIdentity(
                declaration.name, item["name"], item["role"], item["digest"]
            )
        )
    return tuple(result)


def terminal_status(
    resource: ApiResource, record: dict, evidence_name: str, evidence_digest: str
) -> dict:
    phase = _outcome(record)
    identities = _producer_sets(resource, record, phase)
    previous = resource.status or ApiStatus()
    if not set(previous.recovery_sets).issubset(identities):
        raise ReferenceBindingError("RecoverySetConflict")
    proposed = replace(
        previous,
        observed_generation=resource.metadata.operation_generation,
        phase=phase,
        conditions=_conditions(resource, record, previous.conditions),
        recovery_sets=identities,
        terminal_evidence=TerminalEvidenceReference(
            "", "ConfigMap", evidence_name, evidence_digest
        ),
    )
    return v1alpha1.encode(replace(resource, status=proposed))["status"]


def _conditions(
    resource: ApiResource, record: dict, previous: tuple[ApiCondition, ...]
) -> tuple[ApiCondition, ...]:
    denials = [step for step in record["stages"] if "authority_denial" in step]
    if not denials:
        return previous
    if len(denials) != 1 or record.get("reason_code") != "authority_denied":
        raise _invalid()
    (step,) = denials
    if (
        step.get("status") != "failed"
        or step.get("reason_code") != "authority_denied"
        or not any(
            stage.id == step["stage_id"] and stage.destructive and stage.authority_ref
            for stage in resource.spec.stages
        )
    ):
        raise _invalid()
    try:
        reason, message = _DENIAL_STATUS[AuthorityDenial(step["authority_denial"])]
        completed = datetime.fromisoformat(record["completed_at"])
        if completed.tzinfo is None:
            raise ValueError("completion time without timezone")
    except (KeyError, ValueError, TypeError):
        raise _invalid() from None
    condition = ApiCondition(
        _RETIREMENT_BLOCKED,
        "True",
        reason,
        message,
        completed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        resource.metadata.operation_generation,
    )
    others = tuple(c for c in previous if c.type != _RETIREMENT_BLOCKED)
    # A diagnostic must not prevent publication of the terminal evidence.
    if len(others) >= v1alpha1.MAX_STATUS_CONDITIONS:
        return previous
    return others + (condition,)
