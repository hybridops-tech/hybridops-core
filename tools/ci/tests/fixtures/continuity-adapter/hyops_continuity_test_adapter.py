"""Installed adapter fixture for a single record operation."""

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
