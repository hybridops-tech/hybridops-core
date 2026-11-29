import hashlib
import io
import json
import tarfile
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hyops_containerlab_adapter import Restore, RestoreError, _reply

_TOPOLOGY = b"name: recovery-test\ntopology:\n  nodes: {}\n"
_REQUEST = {
    "operation_id": "dispatch-restore",
    "stage_id": "restore",
    "operation": "restore",
    "inputs": {},
    "authority_receipt": None,
}


def write_archive(path: Path, *, metadata=None, extras=()) -> str:
    manifest = {
        "schema": "hybridops.containerlab.recovery/v1",
        "mode": "rebuild",
        "topology_relpath": "lab.clab.yml",
        "topology_sha256": hashlib.sha256(_TOPOLOGY).hexdigest(),
        "labdir_base": "/source/labdirs",
        "source_root_included": True,
        "image_refs": [],
        **(metadata or {}),
    }
    with tarfile.open(path, "w:gz") as handle:
        for name, data in (
            ("bundle/hybridops-recovery-manifest.json", json.dumps(manifest).encode()),
            ("bundle/lab-source/lab.clab.yml", _TOPOLOGY),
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
        self.nodes = {
            "recovery-test": [{"state": "running", "absLabPath": str(self.topology)}]
        }
        self.native = self.enterContext(
            patch.object(Restore, "native", return_value={})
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
        with self.assertRaisesRegex(RestoreError, "^destination_exists$"):
            self.restore.execute(_REQUEST)
        self.assertEqual(self.native.call_count, 4)
        self.assertTrue(self.archive.is_file())

    def test_archive_changed_after_admission_is_rejected(self):
        self.restore.admit(_REQUEST)
        self.archive.write_bytes(b"changed")
        with self.assertRaisesRegex(RestoreError, "^invalid_recovery_archive$"):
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

        with patch("shutil.copyfile", side_effect=change_while_copying):
            with self.assertRaisesRegex(RestoreError, "^invalid_recovery_archive$"):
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
        with self.assertRaisesRegex(RestoreError, "^target_not_empty$"):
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
                    RestoreError, "^unsupported_recovery_archive$"
                ):
                    replace(self.restore, digest=digest).admit(_REQUEST)
        self.assertFalse(self.destination.exists())

    def test_native_save_archive_is_not_used_as_source_only(self):
        digest = write_archive(
            self.archive,
            metadata={"native_config_save_attempted": True, "native_config_save_rc": 0},
        )
        with self.assertRaisesRegex(RestoreError, "^unsupported_recovery_archive$"):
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
                    RestoreError, "^unsupported_recovery_archive$"
                ):
                    replace(self.restore, digest=digest).admit(_REQUEST)
        self.assertFalse(self.destination.exists())

    def test_unsafe_member_is_rejected(self):
        digest = write_archive(
            self.archive, extras=(("bundle/lab-source/../../other", b"data"),)
        )
        with self.assertRaisesRegex(RestoreError, "^invalid_recovery_archive$"):
            replace(self.restore, digest=digest).execute(_REQUEST)
        self.assertFalse(self.destination.exists())
        self.native.assert_not_called()

    def test_native_deploy_without_running_nodes_is_not_success(self):
        self.native.side_effect = [{}, {}, {}]
        with self.assertRaisesRegex(RestoreError, "^restored_lab_not_running$"):
            self.restore.execute(_REQUEST)
        self.assertTrue(self.topology.is_file())
        self.assertTrue(self.archive.is_file())


if __name__ == "__main__":
    unittest.main()
