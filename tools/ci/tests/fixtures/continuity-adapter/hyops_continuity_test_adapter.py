"""Installed adapter fixture for recording and disposable retirement."""

import hashlib
import json
import os
import sys
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path

from hyops.authority.models import AuthorityProviderIdentity, AuthorityReceipt
from hyops.continuity import (
    AdapterIdentity,
    AdapterRequest,
    AdmissionResult,
    EvidenceIdentity,
    ExecutionResult,
    RecoveryRequest,
    RecoveryResult,
)


class Recorder:
    identity = AdapterIdentity(
        name="conformance-recorder",
        distribution="hyops-continuity-test-adapter",
        version=version("hyops-continuity-test-adapter"),
        revision="recorder-v1",
        contract_version="1",
    )
    operations = frozenset({"record"})
    destructive_operations = frozenset()

    def __init__(self, artifact: Path) -> None:
        self.artifact = artifact
        self.calls: list[tuple[str, str]] = []

    def admit(self, request: AdapterRequest) -> AdmissionResult:
        self.calls.append(("admit", request.operation))
        return AdmissionResult(allowed=True)

    def execute(self, request: AdapterRequest) -> ExecutionResult:
        self.calls.append(("execute", request.operation))
        with self.artifact.open("x", encoding="ascii") as stream:
            stream.write(request.operation_id)
        return ExecutionResult(outputs={"recorded": request.operation_id})

    def recover(self, request: RecoveryRequest) -> RecoveryResult:
        self.calls.append(("recover", request.recovery_operation))
        return RecoveryResult(succeeded=False, reason_code="unsupported_recovery")


class RetirementRecorder(Recorder):
    operations = frozenset({"capture", "retire"})
    destructive_operations = frozenset({"retire"})

    def __init__(self, artifact: Path, source: Path) -> None:
        super().__init__(artifact)
        self.source = source

    @staticmethod
    def require_authority(request: AdapterRequest, read: int) -> None:
        receipt = request.authority_receipt
        if request.operation == "capture" and receipt is None:
            return
        if (
            request.operation == "retire"
            and isinstance(receipt, AuthorityReceipt)
            and (
                receipt.logical_ref,
                receipt.capability,
                receipt.provider,
                receipt.state,
                receipt.instance,
                receipt.revision,
            )
            == ("release", "retire", "fixture-release", "ready", "source", "1")
            and receipt.freshness == {"read": read}
        ):
            return
        raise ValueError("unexpected retirement authority")

    def admit(self, request: AdapterRequest) -> AdmissionResult:
        self.require_authority(request, 1)
        return super().admit(request)

    def execute(self, request: AdapterRequest) -> ExecutionResult:
        self.require_authority(request, 2)
        if request.operation == "capture":
            content = self.source.read_bytes()
            with self.artifact.open("xb") as stream:
                stream.write(content)
            digest = "sha256:" + hashlib.sha256(content).hexdigest()
            return ExecutionResult(
                evidence=(EvidenceIdentity("state", "recovery", digest),)
            )
        if request.operation == "retire":
            self.source.unlink()
            self.source.parent.rmdir()
            return ExecutionResult()
        raise ValueError("unknown retirement operation")


def _stage_request(params: dict) -> AdapterRequest:
    fields = dict(params)
    wire = fields.pop("authority_receipt")
    receipt = None
    if wire is not None:
        receipt = AuthorityReceipt(
            logical_ref=wire["logical_authority"],
            capability=wire["capability"],
            provider=wire["provider"],
            provider_identity=AuthorityProviderIdentity(**wire["provider_identity"]),
            state=wire["verified_state"],
            result=wire["result"],
            instance=wire["instance"],
            revision=wire["revision"],
            freshness=wire["freshness"],
        )
    return AdapterRequest(**fields, authority_receipt=receipt)


def main() -> None:
    artifact, trace, *source = map(Path, sys.argv[1:])
    recorder = RetirementRecorder(artifact, *source) if source else Recorder(artifact)
    for line in sys.stdin.buffer:
        request = json.loads(line)
        method = request["method"]
        if request["version"] != 1:
            raise ValueError("unsupported wire version")
        params = request["params"]
        with trace.open("a", encoding="ascii") as stream:
            stream.write(
                json.dumps([method, params.get("operation"), os.getpid()]) + "\n"
            )
        match method:
            case "describe":
                result = {
                    "identity": recorder.identity.to_evidence(),
                    "operations": sorted(recorder.operations),
                    "destructive_operations": sorted(recorder.destructive_operations),
                    "owned_cleanup": [],
                }
            case "admit":
                result = asdict(recorder.admit(_stage_request(params)))
            case "execute":
                outcome = recorder.execute(_stage_request(params))
                result = {
                    "outputs": dict(outcome.outputs),
                    "evidence": [item.to_evidence() for item in outcome.evidence],
                }
            case "recover":
                result = asdict(recorder.recover(RecoveryRequest(**params)))
            case _:
                raise ValueError("unknown method")
        print(
            json.dumps({"version": 1, "id": request["id"], "result": result}),
            flush=True,
        )
