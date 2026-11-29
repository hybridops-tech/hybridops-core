"""Exercise bound dispatch using Core and adapter wheels."""

import hashlib
import json
import os
import sys
import sysconfig
import unittest
from importlib.metadata import PackageNotFoundError, distribution
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

import hyops
from continuity_cluster import client, kubectl
from hyops.authority.models import AuthorityContext, AuthorityEvaluation
from hyops.authority.registry import AuthorityProviderRegistry
from hyops.authority.resolver import AuthorityResolver
from hyops.continuity import ContinuityEngine, ControllerIdentity, WorkloadIdentity
from hyops.continuity.api import API_KIND
from hyops.continuity.api.v1alpha1 import API_VERSION_VALUE
from hyops.continuity.models import json_digest
from hyops.continuity.storage import FileOperationStore
from hyops.controller.binding import bind_operation
from hyops.controller.process_adapter import open_process_adapter
from hyops.controller.terminal import publish_terminal_status, run_and_retain_terminal


WORKLOADS = "adapter-workloads"
RECORDS = "adapter-records"
ADAPTER = "conformance-recorder"
PROJECT = "hyops-continuity-test-adapter"
WORKLOAD = WorkloadIdentity("adapter-conformance", "1", "sha256:" + "a" * 64)


def record_spec(*, requires_inspect=False):
    stages = [
        {
            "id": "record",
            "adapterRef": {"name": ADAPTER},
            "operation": "record",
            "publish": ["recorded"],
        }
    ]
    if requires_inspect:
        stages.append(
            {
                "id": "inspect",
                "adapterRef": {"name": ADAPTER},
                "operation": "inspect",
                "requires": ["record"],
            }
        )
    return {"stages": stages}


class ReleaseAuthority:
    name = "fixture-release"
    capabilities = frozenset({"retire"})

    def __init__(self):
        self.reads = 0

    def validate_configuration(self, declaration, context):
        if declaration.config:
            raise ValueError("unexpected fixture configuration")

    def evaluate(self, declaration, context):
        self.reads += 1
        return AuthorityEvaluation(
            healthy=True,
            state="ready",
            result="fixture",
            instance="source",
            revision="1",
            freshness={"read": self.reads},
        )


class RetainedFile:
    def __init__(self, path, fault):
        self.path = path
        self.fault = fault
        self.lookups = []
        self.captured = None

    def open_evidence(
        self, operation_id, workload, producer_stage, name, role, *, deadline
    ):
        binding = (workload, producer_stage, name, role)
        self.lookups.append((operation_id, *binding))
        if binding != (WORKLOAD, "capture", "state", "recovery"):
            raise FileNotFoundError
        self.captured = self.path.read_bytes()
        if self.fault == "missing":
            self.path.unlink()
        elif self.fault == "changed":
            self.path.write_bytes(b"changed after capture")
        return self.path.open("rb")


class InstalledAdapter(unittest.TestCase):
    def setUp(self):
        self.assertNotEqual(sys.prefix, sys.base_prefix, "test requires a virtualenv")
        self.core_version = self.installed_version(hyops, "hybridops-core")
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.artifact = self.root / "recorded"
        self.trace = self.root / "exchanges"
        self.store = FileOperationStore(self.root / "operations")
        self.client = client()

    def installed_version(self, module, project):
        package = distribution(project)
        source = Path(module.__file__).resolve()
        site = Path(sysconfig.get_path("purelib")).resolve()
        self.assertTrue(source.is_relative_to(site), f"{project} was not installed")
        self.assertIn(
            source.relative_to(site).as_posix(), map(str, package.files or ())
        )
        return package.version

    def adapter(self):
        import hyops_continuity_test_adapter

        version = self.installed_version(hyops_continuity_test_adapter, PROJECT)
        return hyops_continuity_test_adapter.Recorder(self.artifact), version

    def process_adapter(self, *arguments):
        module = "hyops_continuity_test_adapter"
        self.assertNotIn(module, sys.modules)
        self.addCleanup(self.assertNotIn, module, sys.modules)
        executable = Path(sysconfig.get_path("scripts")) / PROJECT
        package = distribution(PROJECT)
        self.assertIn(
            executable.resolve(),
            (entry.locate().resolve() for entry in package.files or ()),
        )
        return open_process_adapter(
            ADAPTER,
            (
                str(executable),
                str(self.artifact),
                str(self.trace),
                *map(str, arguments),
            ),
            timeout=10,
        )

    def assert_process_calls(self, *expected):
        trace = [
            json.loads(line)
            for line in self.trace.read_text(encoding="ascii").splitlines()
        ]
        self.assertEqual([(method, op) for method, op, _ in trace], list(expected))
        pids = {pid for _, _, pid in trace}
        self.assertEqual(len(pids), 1)
        self.assertNotIn(os.getpid(), pids)

    def run_contract(
        self, name, adapters, *, spec=None, registry=None, evidence_reader=None
    ):
        kubectl(
            WORKLOADS,
            "create",
            "--validate=strict",
            "-f",
            "-",
            obj={
                "apiVersion": API_VERSION_VALUE,
                "kind": API_KIND,
                "metadata": {"name": name},
                "spec": {
                    "workload": WORKLOAD.to_evidence(),
                    **(record_spec() if spec is None else spec),
                },
            },
        )
        receipt = bind_operation(self.client, RECORDS, WORKLOADS, name)
        engine = ContinuityEngine(
            adapters=adapters,
            authority_gate=AuthorityResolver(
                AuthorityProviderRegistry() if registry is None else registry
            ),
            authority_context=AuthorityContext(self.root, self.root, {}),
            controller_identity=ControllerIdentity(
                "hybridops-core", self.core_version, "installed-adapter-conformance"
            ),
            operation_store=self.store,
            evidence_reader=evidence_reader,
        )
        result = run_and_retain_terminal(self.client, RECORDS, receipt, engine)
        persisted = self.store.terminal_path(receipt.operation_id).read_bytes()
        retained = self.client.read_terminal_evidence(WORKLOADS, receipt.terminal_name)
        self.assertEqual(retained["data"]["terminal.json"].encode("utf-8"), persisted)
        record = json.loads(persisted)
        self.assertEqual(record, result.to_evidence())
        self.assertEqual(record["operation_id"], receipt.operation_id)
        self.assertTrue(publish_terminal_status(self.client, RECORDS, receipt))
        status = self.client.read(WORKLOADS, name)["status"]
        self.assertEqual(
            status["terminalEvidenceRef"],
            {
                "apiGroup": "",
                "kind": "ConfigMap",
                "name": receipt.terminal_name,
                "digest": "sha256:" + hashlib.sha256(persisted).hexdigest(),
            },
        )
        return record, status["phase"]

    def assert_rejected(self, record, phase, reason):
        self.assertEqual((record["status"], phase), ("failed", "Failed"))
        self.assertEqual(record["reason_code"], reason)
        self.assertEqual(record["stages"], [])
        self.assertFalse(self.artifact.exists())

    def test_missing_adapter(self):
        self.assertIsNone(find_spec("hyops_continuity_test_adapter"))
        with self.assertRaises(PackageNotFoundError):
            distribution(PROJECT)
        record, phase = self.run_contract("adapter-missing", {})
        self.assert_rejected(record, phase, "unknown_adapter")

    def test_compatible_adapter(self):
        adapter, version = self.adapter()
        record, phase = self.run_contract("adapter-compatible", {ADAPTER: adapter})
        self.assertEqual(adapter.calls, [("admit", "record"), ("execute", "record")])
        self.assert_completed(record, phase, version)

    def assert_completed(self, record, phase, version):
        self.assertEqual((record["status"], phase), ("succeeded", "Succeeded"))
        content = self.artifact.read_text(encoding="ascii")
        self.assertEqual(content, record["operation_id"])
        (stage,) = record["stages"]
        self.assertEqual(stage["status"], "succeeded")
        self.assertEqual(stage["operation"], "record")
        self.assertEqual(stage["adapter_operations"], ["record"])
        self.assertEqual(
            stage["adapter"],
            {
                "name": ADAPTER,
                "distribution": PROJECT,
                "version": version,
                "revision": "recorder-v1",
                "contract_version": "1",
            },
        )
        self.assertEqual(
            stage["outputs"], [{"name": "recorded", "digest": json_digest(content)}]
        )

    def test_incompatible_adapter(self):
        adapter, _ = self.adapter()
        record, phase = self.run_contract(
            "adapter-incompatible",
            {ADAPTER: adapter},
            spec=record_spec(requires_inspect=True),
        )
        self.assert_rejected(record, phase, "unsupported_operation")
        self.assertEqual(adapter.calls, [])

    def test_compatible_process_adapter(self):
        with self.process_adapter() as adapter:
            record, phase = self.run_contract(
                "adapter-process-compatible", {ADAPTER: adapter}
            )
        self.assert_completed(record, phase, distribution(PROJECT).version)
        self.assert_process_calls(
            ("describe", None), ("admit", "record"), ("execute", "record")
        )

    def test_incompatible_process_adapter(self):
        with self.process_adapter() as adapter:
            record, phase = self.run_contract(
                "adapter-process-incompatible",
                {ADAPTER: adapter},
                spec=record_spec(requires_inspect=True),
            )
        self.assert_rejected(record, phase, "unsupported_operation")
        self.assert_process_calls(("describe", None))

    def check_retirement(self, scenario, reason):
        source = self.root / "source" / "state"
        source.parent.mkdir()
        original = b"disposable workload state"
        source.write_bytes(original)
        digest = "sha256:" + hashlib.sha256(original).hexdigest()
        authority = ReleaseAuthority()
        registry = AuthorityProviderRegistry()
        registry.register(authority)
        reader = RetainedFile(self.artifact, scenario)
        spec = {
            "authorities": [
                {"name": "release", "capability": "retire", "provider": authority.name}
            ],
            "recoverySets": [
                {
                    "name": "saved",
                    "producer": {
                        "stage": "capture",
                        "evidence": "state",
                        "role": "recovery",
                    },
                }
            ],
            "stages": [
                {"id": key, "operation": key, "adapterRef": {"name": ADAPTER}, **fields}
                for key, fields in (
                    ("capture", {}),
                    (
                        "retire",
                        {
                            "requires": ["capture"],
                            "destructive": True,
                            "authorityRef": "release",
                            "recoverySets": ["saved"],
                        },
                    ),
                )
            ],
        }
        with self.process_adapter(source) as adapter:
            record, phase = self.run_contract(
                f"adapter-retire-{scenario}",
                {ADAPTER: adapter},
                spec=spec,
                registry=registry,
                evidence_reader=reader,
            )
            identity = adapter.identity.to_evidence()
        capture, retire = record["stages"]
        self.assertEqual(
            reader.lookups,
            [(record["operation_id"], WORKLOAD, "capture", "state", "recovery")],
        )
        self.assertEqual(reader.captured, original)
        self.assertEqual(
            capture["evidence"],
            [{"name": "state", "role": "recovery", "digest": digest}],
        )
        self.assertEqual(capture["status"], "succeeded")
        self.assertEqual(retire["adapter"], identity)
        self.assertEqual(retire["operation"], "retire")
        self.assertEqual(retire["adapter_operations"], ["capture", "retire"])
        self.assertEqual(retire["authority_receipt"]["decision"], "admitted")
        calls = [
            ("describe", None),
            ("admit", "capture"),
            ("execute", "capture"),
            ("admit", "retire"),
        ]
        if reason:
            self.assertEqual((record["status"], phase), ("failed", "Failed"))
            self.assertEqual(
                (retire["status"], retire["reason_code"]), ("failed", reason)
            )
            self.assertEqual(record["reason_code"], reason)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(authority.reads, 1)
            if scenario == "missing":
                self.assertFalse(self.artifact.exists())
            else:
                self.assertEqual(self.artifact.read_bytes(), b"changed after capture")
        else:
            self.assertEqual((record["status"], phase), ("succeeded", "Succeeded"))
            self.assertEqual(retire["status"], "succeeded")
            self.assertFalse(source.parent.exists())
            self.assertEqual(self.artifact.read_bytes(), original)
            self.assertEqual(authority.reads, 2)
            calls.append(("execute", "retire"))
        self.assert_process_calls(*calls)

    def test_process_retires_with_verified_evidence(self):
        self.check_retirement("verified", "")

    def test_process_cannot_retire_with_changed_evidence(self):
        self.check_retirement("changed", "retained_evidence_mismatch")

    def test_process_cannot_retire_with_missing_evidence(self):
        self.check_retirement("missing", "retained_evidence_unavailable")


if __name__ == "__main__":
    unittest.main(verbosity=2)
