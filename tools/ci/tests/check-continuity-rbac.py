"""Exercise the two continuity roles against the disposable API server."""

import hashlib
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

from continuity_cluster import client as fixture_client
from continuity_denials import check_denials
from continuity_identity import identity
from hyops.continuity.api.v1alpha1 import API_VERSION_VALUE
from hyops.continuity.storage import FileOperationStore
from hyops.controller.binding import bind_operation
from hyops.controller.client import TERMINAL_FINALIZER
from hyops.controller.terminal import run_and_retain_terminal
from tools.acceptance.continuity_contract.runner import (
    retirement_engine,
    retirement_resource,
)


LABS, RECORDS = "hyops-workloads", "hyops-records"
NAME = "scoped-operation"
CONTRACTS = f"/apis/{API_VERSION_VALUE}/namespaces/{LABS}/continuitycontracts"
OBSERVER = "example.com/observe-result"


@contextmanager
def running_worker(server, credentials):
    command = [
        sys.executable,
        "-m",
        "hyops.controller.worker",
        "--namespace",
        LABS,
        "--record-namespace",
        RECORDS,
        "--api-server",
        server,
        "--service-account-dir",
        str(credentials),
        "--resync-seconds",
        "1",
    ]
    with subprocess.Popen(
        command,
        cwd=Path(__file__).resolve().parents[3],
        env={"HOME": str(credentials), "PYTHONNOUSERSITE": "1"},
        stdin=subprocess.DEVNULL,
    ) as process:
        try:
            yield process
        finally:
            process.terminate()
            try:
                rc = process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
            if rc != 0:
                raise AssertionError(f"worker exited with code {rc}")


def await_contract(process, reader, name, predicate):
    deadline = time.monotonic() + 30
    while process.poll() is None and time.monotonic() < deadline:
        obj = reader.read(LABS, name)
        if obj and predicate(obj):
            return obj
        time.sleep(0.1)
    raise AssertionError(f"{name} did not converge; worker exit: {process.poll()}")


def validated(obj):
    status = obj.get("status", {})
    return (
        status.get("phase") == "Pending"
        and status.get("observedGeneration") == obj["metadata"]["generation"]
        and [(c["type"], c["status"]) for c in status.get("conditions", [])]
        == [("ContractValid", "True")]
    )


class ScopedReconciliation(unittest.TestCase):
    def submit(self, submitter, resource):
        code, created = submitter.request("POST", CONTRACTS, resource)
        self.assertEqual(code, 201, created)
        return created

    def test_reconcile_and_finalize_as_controller(self):
        dispatcher = fixture_client()
        credentials = Path(self.enterContext(tempfile.TemporaryDirectory()))
        operator_credentials = Path(self.enterContext(tempfile.TemporaryDirectory()))
        submitter = identity(LABS, "operator", operator_credentials)
        controller = identity(RECORDS, "hyops-controller", credentials)
        reader = submitter.client()
        worker = controller.client()
        submitted = [f"page-{i:02d}" for i in range(33)]
        for name in submitted:
            self.submit(submitter, retirement_resource(name))
        first, cursor = worker.contract_page(LABS)
        self.assertTrue(cursor)
        second, end = worker.contract_page(LABS, cursor)
        self.assertFalse(end)
        self.assertEqual(len(first), 32)
        self.assertCountEqual(first + second, submitted)
        (baseline_name,) = second
        with running_worker(controller.server, credentials) as process:
            baseline = await_contract(process, reader, baseline_name, validated)
            resource = retirement_resource(NAME)
            resource["metadata"]["finalizers"] = [OBSERVER]
            resource["status"] = {"phase": "Running", "observedGeneration": 1}
            created = self.submit(submitter, resource)
            self.assertEqual(
                created.get("status", {}).get("phase", "Pending"), "Pending"
            )
            await_contract(process, reader, NAME, validated)
        generation = created["metadata"]["generation"]
        path = f"{CONTRACTS}/{NAME}"

        receipt = bind_operation(dispatcher, RECORDS, LABS, NAME)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        adapter, engine = retirement_engine(
            root, receipt.operation_id, FileOperationStore(root / "operations")
        )
        adapter.source.parent.mkdir()
        adapter.source.write_bytes(b"scoped controller test")
        run_and_retain_terminal(dispatcher, RECORDS, receipt, engine)
        replacement = adapter.replacement.stat()
        self.assertEqual(
            [stage for action, stage in adapter.calls if action == "execute"],
            ["capture", "retire", "restore"],
        )

        def records():
            return [
                worker.read_binding(RECORDS, key)
                for key in (
                    receipt.record_name,
                    receipt.operation_id,
                    receipt.terminal_name,
                )
            ] + [worker.read_terminal_evidence(LABS, receipt.terminal_name)]

        retained = records()
        self.assertTrue(all(retained))
        active = worker.read(LABS, NAME)
        self.assertCountEqual(
            active["metadata"]["finalizers"], [OBSERVER, TERMINAL_FINALIZER]
        )
        check_denials(controller, submitter, active, receipt)
        code, response = submitter.request("DELETE", path)
        self.assertIn(code, (200, 202), response)
        with running_worker(controller.server, credentials) as process:
            result = await_contract(
                process,
                reader,
                NAME,
                lambda obj: obj["metadata"].get("finalizers") == [OBSERVER],
            )
            self.submit(submitter, retirement_resource("next-pass"))
            await_contract(process, reader, "next-pass", validated)
        self.assertEqual(reader.read(LABS, baseline_name), baseline)
        self.assertEqual(reader.read(LABS, NAME), result)
        self.assertFalse(adapter.source.exists())
        current = adapter.replacement.stat()
        self.assertEqual(
            (current.st_ino, current.st_mtime_ns),
            (replacement.st_ino, replacement.st_mtime_ns),
        )
        self.assertTrue(result["metadata"]["deletionTimestamp"])
        self.assertEqual(result["metadata"]["finalizers"], [OBSERVER])
        status = result["status"]
        self.assertEqual(
            (status["phase"], status["observedGeneration"]), ("Succeeded", generation)
        )
        evidence = retained[-1]["data"]["terminal.json"].encode()
        self.assertEqual(
            status["terminalEvidenceRef"]["digest"],
            "sha256:" + hashlib.sha256(evidence).hexdigest(),
        )

        dispatcher.replace_finalizers(
            LABS,
            NAME,
            result["metadata"]["uid"],
            result["metadata"]["resourceVersion"],
            [],
            deleting=True,
        )
        code, response = submitter.request("GET", path)
        self.assertEqual(code, 404, response)
        self.assertEqual(records(), retained)


if __name__ == "__main__":
    unittest.main()
