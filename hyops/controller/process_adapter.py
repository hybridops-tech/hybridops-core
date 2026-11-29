"""Local process transport for explicitly configured continuity adapters."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import TypeVar

from hyops.continuity import (
    AdapterIdentity,
    AdapterRequest,
    AdmissionResult,
    ContinuityAdapter,
    EvidenceIdentity,
    ExecutionResult,
    RecoveryRequest,
    RecoveryResult,
)
from hyops.continuity.json_values import thaw_json
from hyops.continuity.models import ADAPTER_CONTRACT_VERSION
from hyops.continuity.validation import is_token

_WIRE_VERSION = 1
_FRAME_LIMIT = 1024 * 1024
_Result = TypeVar("_Result")


class AdapterProcessError(RuntimeError):
    """A classified transport failure; the message never contains process output."""


def _fields(value: object, *names: str) -> dict:
    if not isinstance(value, dict) or value.keys() != set(names):
        raise AdapterProcessError("adapter_invalid_reply")
    return value


def _distinct_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("invalid JSON constant")


def _operations(value: object) -> frozenset[str]:
    if not isinstance(value, list) or not all(is_token(item) for item in value):
        raise AdapterProcessError("adapter_invalid_description")
    operations = frozenset(value)
    if len(operations) != len(value):
        raise AdapterProcessError("adapter_invalid_description")
    return operations


def _decision(value: object, outcome: str) -> tuple[bool, str]:
    decision = _fields(value, outcome, "reason_code")
    reason = decision["reason_code"]
    if type(decision[outcome]) is not bool or (reason != "" and not is_token(reason)):
        raise AdapterProcessError("adapter_invalid_reply")
    return decision[outcome], reason


def _execution(value: object) -> ExecutionResult:
    result = _fields(value, "outputs", "evidence")
    if not isinstance(result["outputs"], dict) or not isinstance(
        result["evidence"], list
    ):
        raise AdapterProcessError("adapter_invalid_reply")
    evidence = tuple(
        EvidenceIdentity(**_fields(item, "name", "role", "digest"))
        for item in result["evidence"]
    )
    return ExecutionResult(outputs=result["outputs"], evidence=evidence)


def _parameters(request: AdapterRequest | RecoveryRequest) -> dict:
    parameters = {
        "operation_id": request.operation_id,
        "stage_id": request.stage_id,
        "operation": request.operation,
        "inputs": request.inputs,
    }
    if isinstance(request, RecoveryRequest):
        parameters.update(
            recovery_operation=request.recovery_operation, outputs=request.outputs
        )
    else:
        receipt = request.authority_receipt
        parameters["authority_receipt"] = receipt.to_evidence() if receipt else None
    return parameters


class _ProcessAdapter:
    def __init__(
        self, channel: socket.socket, process: subprocess.Popen, timeout: float
    ) -> None:
        self._channel = channel
        self._process: subprocess.Popen | None = process
        self._timeout = timeout
        self._sequence = 0
        self._lock = RLock()

    def describe(self, name: str) -> None:
        self._call("describe", {}, lambda value: self._describe(name, value))

    def close(self) -> None:
        with self._lock:
            if self._process is None:
                return
            process, self._process = self._process, None
            # Signal before reaping the session leader so its group ID cannot be reused.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            self._channel.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                raise AdapterProcessError("adapter_shutdown_timeout") from None

    def _describe(self, name: str, value: object) -> None:
        description = _fields(
            value, "identity", "operations", "destructive_operations", "owned_cleanup"
        )
        identity = _fields(
            description["identity"],
            "name",
            "distribution",
            "version",
            "revision",
            "contract_version",
        )
        if identity["name"] != name:
            raise AdapterProcessError("adapter_identity_mismatch")
        if identity["contract_version"] != ADAPTER_CONTRACT_VERSION:
            raise AdapterProcessError("unsupported_adapter_contract")
        if not all(
            isinstance(field, str) and field.strip() and field == field.strip()
            for field in identity.values()
        ):
            raise AdapterProcessError("adapter_invalid_description")
        cleanup = description["owned_cleanup"]
        if not isinstance(cleanup, list) or not all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(is_token(op) for op in pair)
            for pair in cleanup
        ):
            raise AdapterProcessError("adapter_invalid_description")
        self.identity = AdapterIdentity(**identity)
        self.operations = _operations(description["operations"])
        self.destructive_operations = _operations(description["destructive_operations"])
        self.owned_cleanup = frozenset(tuple(pair) for pair in cleanup)
        if len(self.owned_cleanup) != len(cleanup):
            raise AdapterProcessError("adapter_invalid_description")

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _read_frame(self, deadline: float) -> bytes:
        frame = bytearray()
        while len(frame) < _FRAME_LIMIT:
            self._channel.settimeout(self._remaining(deadline))
            data = self._channel.recv(min(65536, _FRAME_LIMIT - len(frame)))
            if not data:
                raise AdapterProcessError("adapter_process_exited")
            frame.extend(data)
            if b"\n" in data:
                if frame.index(b"\n") != len(frame) - 1:
                    raise AdapterProcessError("adapter_invalid_reply")
                return bytes(frame[:-1])
        raise AdapterProcessError("adapter_reply_too_large")

    def _call(
        self, method: str, parameters: dict, decode: Callable[[object], _Result]
    ) -> _Result:
        if not self._lock.acquire(blocking=False):
            raise AdapterProcessError("adapter_process_busy")
        try:
            return self._exchange(method, parameters, decode)
        finally:
            self._lock.release()

    def _exchange(
        self, method: str, parameters: dict, decode: Callable[[object], _Result]
    ) -> _Result:
        if self._process is None:
            raise AdapterProcessError("adapter_process_unavailable")
        self._sequence += 1
        deadline = monotonic() + self._timeout
        try:
            payload = (
                json.dumps(
                    {
                        "version": _WIRE_VERSION,
                        "id": self._sequence,
                        "method": method,
                        "params": thaw_json(parameters),
                    },
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
            )
            if len(payload) > _FRAME_LIMIT:
                raise AdapterProcessError("adapter_request_too_large")
            self._channel.settimeout(self._remaining(deadline))
            self._channel.sendall(payload)
            value = json.loads(
                self._read_frame(deadline).decode("utf-8"),
                object_pairs_hook=_distinct_fields,
                parse_constant=_reject_constant,
            )
            reply = _fields(value, "version", "id", "result")
            if type(reply["version"]) is not int or reply["version"] != _WIRE_VERSION:
                raise AdapterProcessError("unsupported_adapter_wire_version")
            if type(reply["id"]) is not int or reply["id"] != self._sequence:
                raise AdapterProcessError("adapter_invalid_reply")
            result = decode(reply["result"])
            self._remaining(deadline)
            return result
        except (
            AdapterProcessError,
            OSError,
            ValueError,
            TypeError,
            RecursionError,
        ) as exc:
            self.close()
            if isinstance(exc, AdapterProcessError):
                raise
            if isinstance(exc, TimeoutError):
                reason = "adapter_request_timeout"
            elif isinstance(exc, OSError):
                reason = "adapter_transport_failed"
            else:
                reason = "adapter_invalid_message"
            raise AdapterProcessError(reason) from None
        except BaseException:
            self.close()
            raise

    def admit(self, request: AdapterRequest) -> AdmissionResult:
        return self._call(
            "admit",
            _parameters(request),
            lambda value: AdmissionResult(*_decision(value, "allowed")),
        )

    def execute(self, request: AdapterRequest) -> ExecutionResult:
        return self._call("execute", _parameters(request), _execution)

    def recover(self, request: RecoveryRequest) -> RecoveryResult:
        return self._call(
            "recover",
            _parameters(request),
            lambda value: RecoveryResult(*_decision(value, "succeeded")),
        )


@contextmanager
def open_process_adapter(
    name: str, command: Sequence[str], *, timeout: float = 30.0
) -> Iterator[ContinuityAdapter]:
    """Open one trusted, operator-selected POSIX adapter for one execution."""
    if os.name != "posix":
        raise ValueError("process adapters require POSIX")
    if not is_token(name):
        raise ValueError("invalid adapter name")
    argv = tuple(command)
    if (
        isinstance(command, (str, bytes))
        or not argv
        or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
        or not Path(argv[0]).is_absolute()
    ):
        raise ValueError("adapter command requires an absolute executable path")
    if type(timeout) not in (int, float) or not 0 < timeout <= 86400:
        raise ValueError("adapter timeout must be between 0 and 86400 seconds")

    channel, peer = socket.socketpair()
    with channel, peer:
        try:
            process = subprocess.Popen(
                argv,
                stdin=peer,
                stdout=peer,
                stderr=subprocess.DEVNULL,
                env={},
                start_new_session=True,
            )
        except OSError:
            raise AdapterProcessError("adapter_start_failed") from None
        peer.close()
        adapter = _ProcessAdapter(channel, process, timeout)
        try:
            adapter.describe(name)
            yield adapter
        finally:
            adapter.close()
