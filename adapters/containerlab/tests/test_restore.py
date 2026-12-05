import hashlib
import io
import json
import subprocess
import tarfile
import unittest
from dataclasses import replace
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hyops_containerlab_adapter import (
    AdapterError,
    Restore,
    _RehearsalProbe,
    _reply,
    _validate_captured_archive,
)

from hyops.lab.migration import inspect_migration_archive

_TOPOLOGY = b"name: recovery-test\ntopology:\n  nodes: {edge: {kind: linux}}\n"
_REQUEST = {
    "operation_id": "dispatch-restore",
    "stage_id": "restore",
    "operation": "restore",
    "inputs": {},
    "authority_receipt": None,
}
_REHEARSE_REQUEST = {**_REQUEST, "stage_id": "rehearse", "operation": "rehearse"}
_SOURCE_INSTANCE = "a" * 64
_TARGET_INSTANCE = "b" * 64


def inventory(names, path="/source/lab.clab.yml"):
    return {
        "recovery-test": [
            {"kind": "linux", "state": "running", "absLabPath": str(path), "name": name}
            for name in names
        ]
    }


def write_archive(
    path: Path, *, metadata=None, extras=(), topology=_TOPOLOGY, inspection=None
) -> str:
    manifest = {
        "schema": "hybridops.containerlab.recovery/v1",
        "mode": "rebuild",
        "topology_relpath": "lab.clab.yml",
        "topology_sha256": hashlib.sha256(topology).hexdigest(),
        "labdir_base": "/source/labdirs",
        "source_root_included": True,
        "image_refs": [],
        "source_instance_sha256": _SOURCE_INSTANCE,
        **(metadata or {}),
    }
    with tarfile.open(path, "w:gz") as handle:
        for name, data in (
            ("bundle/hybridops-recovery-manifest.json", json.dumps(manifest).encode()),
            (
                "bundle/containerlab-inspect.json",
                json.dumps(
                    inventory(["clab-recovery-test-edge"])
                    if inspection is None
                    else inspection
                ).encode(),
            ),
            ("bundle/lab-source/lab.clab.yml", topology),
            ("bundle/lab-source/state/config", b"saved configuration"),
            *extras,
        ):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            handle.addfile(member, io.BytesIO(data))
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.archive = self.root / "retained.tar.gz"
        self.destination = self.root / "replacement"
        self.restore = Restore(
            _REQUEST["operation_id"],
            self.archive,
            write_archive(self.archive),
            self.destination,
            Path("/usr/bin/containerlab"),
        )
        self.topology = self.destination / "bundle/lab-source/lab.clab.yml"
        self.nodes = inventory(["clab-recovery-test-edge"], self.topology)
        self.native = self.enterContext(
            patch.object(Restore, "native", return_value={})
        )
        self.docker = self.enterContext(
            patch(
                "hyops_containerlab_adapter.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout=b""),
            )
        )

    def test_restore_reads_saved_state_and_does_not_repeat_deploy(self):
        self.native.side_effect = [{}, {}, {}, self.nodes]
        self.restore.admit(_REQUEST)
        result = self.restore.execute(_REQUEST)
        self.assertEqual(
            (self.topology.parent / "state/config").read_bytes(), b"saved configuration"
        )
        self.assertEqual(
            result["outputs"],
            {
                "archive_sha256": self.restore.digest,
                "node_count": 1,
            },
        )
        self.assertEqual(
            [call.args[0] for call in self.native.call_args_list],
            ["inspect", "inspect", "deploy", "inspect"],
        )
        with self.assertRaisesRegex(AdapterError, "^destination_exists$"):
            self.restore.execute(_REQUEST)
        self.assertEqual(self.native.call_count, 4)
        self.assertTrue(self.archive.is_file())

    def test_archive_changed_after_admission_is_rejected(self):
        self.restore.admit(_REQUEST)
        self.archive.write_bytes(b"changed")
        with self.assertRaisesRegex(AdapterError, "^invalid_recovery_archive$"):
            self.restore.execute(_REQUEST)
        self.assertFalse(self.destination.exists())
        self.assertTrue(
            all(call.args[0] == "inspect" for call in self.native.call_args_list)
        )

    def test_verified_copy_not_the_original_is_extracted(self):
        def change_while_copying(source, snapshot):
            self.assertEqual(source, self.archive)
            write_archive(
                snapshot, extras=(("bundle/lab-source/state/extra", b"changed"),)
            )

        with (
            patch("shutil.copyfile", side_effect=change_while_copying),
            self.assertRaisesRegex(AdapterError, "^invalid_recovery_archive$"),
        ):
            self.restore.execute(_REQUEST)
        self.assertFalse(self.destination.exists())
        self.native.assert_not_called()

    def test_wrong_operation_and_contract_supplied_paths_are_denied(self):
        for request, reason in (
            ({**_REQUEST, "operation_id": "dispatch-other"}, "operation_mismatch"),
            (
                {**_REQUEST, "inputs": {"archive": "/other"}},
                "unsupported_restore_request",
            ),
        ):
            with self.subTest(reason=reason):
                reply = _reply(
                    self.restore,
                    {
                        "version": 1,
                        "id": 1,
                        "method": "admit",
                        "params": request,
                    },
                )
                self.assertEqual(
                    reply["result"], {"allowed": False, "reason_code": reason}
                )
        self.assertFalse(self.destination.exists())
        self.native.assert_not_called()

    def test_occupied_runtime_is_not_changed(self):
        self.native.return_value = self.nodes
        with self.assertRaisesRegex(AdapterError, "^target_not_empty$"):
            self.restore.execute(_REQUEST)
        self.native.assert_called_once_with("inspect", "--all", "--format", "json")
        self.assertFalse(self.destination.exists())

    def test_archive_with_external_state_is_denied(self):
        for path in (
            "bundle/lab-directory/runtime",
            "bundle/snapshots/device.tar",
            "bundle/lab-source/startup-configs/device.cfg",
        ):
            with self.subTest(path=path):
                digest = write_archive(self.archive, extras=((path, b"device state"),))
                with self.assertRaisesRegex(
                    AdapterError, "^unsupported_recovery_archive$"
                ):
                    replace(self.restore, digest=digest).admit(_REQUEST)
        self.assertFalse(self.destination.exists())

    def test_native_save_archive_is_not_used_as_source_only(self):
        digest = write_archive(
            self.archive,
            metadata={"native_config_save_attempted": True, "native_config_save_rc": 0},
        )
        with self.assertRaisesRegex(AdapterError, "^unsupported_recovery_archive$"):
            replace(self.restore, digest=digest).admit(_REQUEST)
        self.assertFalse(self.destination.exists())

    def test_declared_external_state_cannot_be_ignored(self):
        for claim in (
            {"native_snapshots_requested": True},
            {"lab_directory_included": True},
            {"additional_paths_count": 1},
        ):
            with self.subTest(claim=claim):
                digest = write_archive(self.archive, metadata=claim)
                with self.assertRaisesRegex(
                    AdapterError, "^unsupported_recovery_archive$"
                ):
                    replace(self.restore, digest=digest).admit(_REQUEST)
        self.assertFalse(self.destination.exists())

    def test_unsafe_member_is_rejected(self):
        digest = write_archive(
            self.archive, extras=(("bundle/lab-source/../../other", b"data"),)
        )
        with self.assertRaisesRegex(AdapterError, "^invalid_recovery_archive$"):
            replace(self.restore, digest=digest).execute(_REQUEST)
        self.assertFalse(self.destination.exists())
        self.native.assert_not_called()

    def test_native_deploy_without_running_nodes_is_not_success(self):
        self.native.side_effect = [{}, {}, {}]
        with self.assertRaisesRegex(AdapterError, "^lab_node_inventory_mismatch$"):
            self.restore.execute(_REQUEST)
        self.assertTrue(self.topology.is_file())
        self.assertTrue(self.archive.is_file())

    def test_declared_file_dependencies_must_be_inside_the_archive(self):
        outside = self.root / "outside"
        outside.write_text("available on the target, absent from the archive")
        for section in (
            {"nodes": {"edge": {"binds": [f"{outside}:/state"]}}},
            {"defaults": {"binds": ["../outside:/state"]}},
            {"kinds": {"linux": {"env-files": ["missing.env"]}}},
            {
                "groups": {
                    "edge": {"startup-config": "https://example.invalid/node.cfg"}
                }
            },
        ):
            with self.subTest(section=section):
                digest = write_archive(
                    self.archive, topology=json.dumps({"topology": section}).encode()
                )
                restore = replace(self.restore, digest=digest)
                for stage in (restore.admit, restore.execute):
                    with self.assertRaisesRegex(
                        AdapterError, "^unretained_topology_dependency$"
                    ):
                        stage(_REQUEST)
                    self.assertFalse(self.destination.exists())
                self.native.assert_not_called()

    def test_retained_relative_bind_passes_admission(self):
        digest = write_archive(
            self.archive,
            topology=b"name: recovery-test\ntopology:\n  nodes:\n    edge:\n      binds: ['./state/config:/state:ro']\n",
        )
        replace(self.restore, digest=digest).admit(_REQUEST)

    def test_missing_extra_and_duplicate_observations_are_not_a_complete_lab(self):
        names = [f"clab-recovery-test-{node}" for node in ("edge", "peer", "spare")]
        topo = b"name: recovery-test\ntopology:\n  nodes: {edge: {}, peer: {}, spare: {}}\n"
        for index, observed in enumerate(
            (names[:2], names + ["extra"], [names[0], names[1], names[1]])
        ):
            with self.subTest(observed=observed):
                write_archive(
                    self.archive, topology=topo, inspection=inventory(observed)
                )
                report = inspect_migration_archive(
                    platform="containerlab", archive=self.archive
                )
                with self.assertRaisesRegex(
                    AdapterError, "^lab_node_inventory_mismatch$"
                ):
                    _validate_captured_archive(self.archive, report)

                digest = write_archive(
                    self.archive, topology=topo, inspection=inventory(names)
                )
                destination = self.root / f"target-{index}"
                rehearsal = replace(
                    self.restore,
                    destination=destination,
                    digest=digest,
                    rehearsal=_RehearsalProbe(
                        names[0], "eth1", IPv4Address("198.51.100.1")
                    ),
                )
                restored_topology = destination / "bundle/lab-source/lab.clab.yml"
                self.native.side_effect = [
                    {},
                    {},
                    inventory(observed, restored_topology),
                ]
                with (
                    patch(
                        "hyops_containerlab_adapter._instance_identity",
                        return_value=_TARGET_INSTANCE,
                    ),
                    patch.object(_RehearsalProbe, "verify") as probe,
                    self.assertRaisesRegex(
                        AdapterError, "^lab_node_inventory_mismatch$"
                    ),
                ):
                    rehearsal.execute(_REHEARSE_REQUEST)
                probe.assert_not_called()

    def test_inspection_matches_native_prefix_rules(self):
        for prefix, name in (
            ("", "edge"),
            ("__lab-name", "recovery-test-edge"),
            ("lab", "lab-recovery-test-edge"),
        ):
            with self.subTest(prefix=prefix):
                topo = f"prefix: '{prefix}'\n".encode() + _TOPOLOGY
                digest = write_archive(
                    self.archive, topology=topo, inspection=inventory([name])
                )
                replace(self.restore, digest=digest).admit(_REQUEST)

    def test_rejects_ambient_workload_values_and_host_links_before_deploy(self):
        for layout in (
            {"nodes": {"edge": {"image": "alpine:${TAG:-3}"}}},
            {"nodes": {"edge": {"env": {"F": "$FEATURE"}}}},
            {"defaults": {"env": {"__IMPORT_ENVS": True}}, "nodes": {"edge": {}}},
            {
                "nodes": {"edge": {}},
                "links": [{"type": "macvlan", "host-interface": "uplink0"}],
            },
            {
                "nodes": {"edge": {}},
                "links": [{"endpoints": ["edge:eth1", "host:eth9"]}],
            },
            {
                "nodes": {"edge": {}, "HOST": {}},
                "links": [{"endpoints": ["edge:eth1", "HOST:eth9"]}],
            },
        ):
            with self.subTest(layout=layout):
                topo = json.dumps(
                    {"name": "recovery-test", "topology": layout}
                ).encode()
                digest = write_archive(self.archive, topology=topo)
                restore = replace(self.restore, digest=digest)
                for method in (restore.admit, restore.execute):
                    with self.assertRaisesRegex(
                        AdapterError, "^unsupported_recovery_topology$"
                    ):
                        method(_REQUEST)
                self.native.assert_not_called()
                self.assertFalse(self.destination.exists())

    def rehearsal(self):
        node = self.nodes["recovery-test"][0]
        node.update(name="clab-recovery-test-edge", kind="linux", container_id="a" * 12)
        identity = self.enterContext(
            patch(
                "hyops_containerlab_adapter._instance_identity",
                return_value=_TARGET_INSTANCE,
            )
        )
        return replace(
            self.restore,
            rehearsal=_RehearsalProbe(
                node["name"], "eth1", IPv4Address("198.51.100.1")
            ),
        ), identity

    def test_rehearsal_emits_the_restored_digest_only_after_the_probe(self):
        rehearsal, _ = self.rehearsal()
        self.native.side_effect = [{}, {}, {}, self.nodes]
        rehearsal.admit(_REHEARSE_REQUEST)
        self.assertEqual(self.docker.call_args.args[0][3:], ["ps", "--all", "--quiet"])
        result = rehearsal.execute(_REHEARSE_REQUEST)

        self.assertEqual(
            result,
            {
                "outputs": {
                    "archive_sha256": rehearsal.digest,
                    "node_count": 1,
                    "rehearsal_instance_sha256": "sha256:" + _TARGET_INSTANCE,
                },
                "evidence": [
                    {
                        "name": "containerlab-archive",
                        "role": "recovery",
                        "digest": rehearsal.digest,
                    }
                ],
            },
        )
        self.assertEqual(self.docker.call_count, 3)
        self.assertEqual(
            self.docker.call_args.args[0],
            [
                "/usr/bin/docker",
                "--host",
                "unix:///var/run/docker.sock",
                "exec",
                "a" * 12,
                "ping",
                "-q",
                "-I",
                "eth1",
                "-c",
                "2",
                "-W",
                "2",
                "198.51.100.1",
            ],
        )
        self.assertTrue(self.docker.call_args.kwargs["check"])
        self.assertEqual(self.docker.call_args.kwargs["timeout"], 15)

    def test_rehearsal_refuses_source_before_deploy_even_after_admission(self):
        rehearsal, identity = self.rehearsal()
        rehearsal.admit(_REHEARSE_REQUEST)
        identity.return_value = _SOURCE_INSTANCE
        for method in (rehearsal.admit, rehearsal.execute):
            with self.assertRaisesRegex(AdapterError, "^rehearsal_on_source$"):
                method(_REHEARSE_REQUEST)
        self.native.assert_called_once_with("inspect", "--all", "--format", "json")
        self.assertFalse(self.destination.exists())

    def test_rehearsal_requires_a_stable_source_identity(self):
        rehearsal, _ = self.rehearsal()
        digest = write_archive(self.archive, metadata={"source_instance_sha256": ""})
        rehearsal = replace(rehearsal, digest=digest)
        with self.assertRaisesRegex(
            AdapterError, "^source_instance_identity_unavailable$"
        ):
            rehearsal.admit(_REHEARSE_REQUEST)
        self.native.assert_not_called()

    def test_restore_and_rehearsal_refuse_unrelated_docker_containers(self):
        rehearsal, _ = self.rehearsal()
        self.docker.return_value = subprocess.CompletedProcess(
            [], 0, stdout=b"container\n"
        )
        for adapter, request in (
            (self.restore, _REQUEST),
            (rehearsal, _REHEARSE_REQUEST),
        ):
            for method in (adapter.admit, adapter.execute):
                with (
                    self.subTest(operation=adapter.operation, method=method.__name__),
                    self.assertRaisesRegex(AdapterError, "^target_not_empty$"),
                ):
                    method(request)
                self.assertEqual(
                    self.docker.call_args.args[0][3:], ["ps", "--all", "--quiet"]
                )
        self.native.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_restore_refuses_unavailable_docker_runtime(self):
        self.docker.side_effect = FileNotFoundError
        with self.assertRaisesRegex(AdapterError, "^target_runtime_unavailable$"):
            self.restore.execute(_REQUEST)
        self.native.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_running_lab_without_connectivity_does_not_emit_evidence(self):
        rehearsal, _ = self.rehearsal()
        self.native.side_effect = [{}, {}, self.nodes]
        err = subprocess.CalledProcessError(1, ["docker"], stderr=b"private output")
        self.docker.side_effect = [self.docker.return_value, err]
        with self.assertRaisesRegex(AdapterError, "^rehearsal_probe_failed$"):
            rehearsal.execute(_REHEARSE_REQUEST)
        self.assertTrue(self.topology.is_file())
        self.assertTrue(self.archive.is_file())

    def test_rehearsal_refuses_wrong_kind_and_unverified_container_id(self):
        rehearsal, _ = self.rehearsal()
        original = self.nodes["recovery-test"][0]
        for change in (
            {"kind": "cisco_iol"},
            {"container_id": "edge"},
            {"name": "peer"},
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(
                    AdapterError, "^rehearsal_probe_node_unavailable$"
                ),
            ):
                rehearsal.rehearsal.verify([{**original, **change}])
            self.docker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
