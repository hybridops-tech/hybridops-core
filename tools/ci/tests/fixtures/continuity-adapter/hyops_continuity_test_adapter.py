"""Installed adapter fixture for a single record operation."""

import json
import os
import sys
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path

from hyops.continuity import (
    AdapterIdentity,
    AdapterRequest,
    AdmissionResult,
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


def main() -> None:
    artifact, trace = map(Path, sys.argv[1:])
    recorder = Recorder(artifact)
    for line in sys.stdin.buffer:
        request = json.loads(line)
        method = request["method"]
        if request["version"] != 1:
            raise ValueError("unsupported wire version")
        params = request["params"]
        with trace.open("a", encoding="ascii") as stream:
            stream.write(json.dumps([method, os.getpid()]) + "\n")
        match method:
            case "describe":
                result = {
                    "identity": recorder.identity.to_evidence(),
                    "operations": sorted(recorder.operations),
                    "destructive_operations": [],
                    "owned_cleanup": [],
                }
            case "admit":
                result = asdict(recorder.admit(AdapterRequest(**params)))
            case "execute":
                outcome = recorder.execute(AdapterRequest(**params))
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
