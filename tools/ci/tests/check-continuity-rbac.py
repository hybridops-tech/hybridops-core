"""Exercise the two continuity roles against the disposable API server."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from continuity_cluster import client as fixture_client
from continuity_denials import check_denials
from continuity_identity import identity
from hyops.continuity.api.v1alpha1 import API_VERSION_VALUE
from hyops.continuity.engine import ContinuityEngine
from hyops.continuity.storage import FileOperationStore
from hyops.controller.binding import bind_operation
from hyops.controller.client import TERMINAL_FINALIZER
from hyops.controller.reconcile import reconcile
from hyops.controller.terminal import run_and_retain_terminal
from tools.acceptance.continuity_contract.runner import (
    retirement_engine,
    retirement_resource,
)


LABS, RECORDS = "hyops-workloads", "hyops-records"
NAME = "scoped-operation"
CONTRACTS = f"/apis/{API_VERSION_VALUE}/namespaces/{LABS}/continuitycontracts"
OBSERVER = "example.com/observe-result"


class ScopedReconciliation(unittest.TestCase):
    def test_reconcile_and_finalize_as_controller(self):
        dispatcher = fixture_client()
        submitter = identity(LABS, "operator")
        controller = identity(RECORDS, "hyops-controller")
        worker = controller.client()
        resource = retirement_resource(NAME)
        resource["metadata"]["finalizers"] = [OBSERVER]
        resource["status"] = {"phase": "Running", "observedGeneration": 1}
        code, created = submitter.request("POST", CONTRACTS, resource)
        self.assertEqual(code, 201, created)
        self.assertEqual(created.get("status", {}).get("phase", "Pending"), "Pending")
        generation = created["metadata"]["generation"]
        path = f"{CONTRACTS}/{NAME}"

        self.assertTrue(reconcile(worker, LABS, NAME, record_namespace=RECORDS))
        code, pending = submitter.request("GET", path)
        self.assertEqual(code, 200, pending)
        self.assertEqual(pending["status"]["phase"], "Pending")
        self.assertEqual(
            [(c["type"], c["status"]) for c in pending["status"]["conditions"]],
            [("ContractValid", "True")],
        )

        receipt = bind_operation(dispatcher, RECORDS, LABS, NAME)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adapter, engine = retirement_engine(
                root, receipt.operation_id, FileOperationStore(root / "operations")
            )
            adapter.source.parent.mkdir()
            adapter.source.write_bytes(b"scoped controller test")
            run_and_retain_terminal(dispatcher, RECORDS, receipt, engine)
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
        with patch.object(
            ContinuityEngine, "run", side_effect=AssertionError("redispatch")
        ):
            self.assertTrue(reconcile(worker, LABS, NAME, record_namespace=RECORDS))
            self.assertFalse(reconcile(worker, LABS, NAME, record_namespace=RECORDS))
        code, result = submitter.request("GET", path)
        self.assertEqual(code, 200, result)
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
