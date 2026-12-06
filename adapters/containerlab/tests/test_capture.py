import io
import sys
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hyops_containerlab_adapter import (
    AdapterError,
    Capture,
    _configure,
    _reply,
    _validate_captured_archive,
)

from hyops.lab.migration import ContainerlabCaptureBinding

_REQUEST = {
    "operation_id": "dispatch-capture",
    "operation": "capture",
    "stage_id": "capture",
    "authority_receipt": None,
    "inputs": {},
}


class CaptureTests(unittest.TestCase):
    def test_incompatible_core_is_refused_before_dispatch(self):
        argv = [
            "hyops-containerlab-adapter", "restore", "--operation-id", "op",
            "--archive", "/archive", "--archive-digest", "sha256:" + "a" * 64,
            "--destination", "/dest", "--containerlab", "/usr/bin/containerlab",
        ]
        with (
            patch("hyops_containerlab_adapter.migration", object()),
            patch.object(sys, "argv", argv),
            redirect_stderr(io.StringIO()) as error,
            self.assertRaises(SystemExit) as exit_status,
        ):
            _configure()
        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn("incompatible Core", error.getvalue())

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "ssh.config"
        config.touch()
        self.adapter = Capture(
            operation_id=_REQUEST["operation_id"],
            archive=root / "archive.tar.gz",
            source_host="source",
            source_root="/lab/source",
            topology_relpath="lab.clab.yml",
            source_labdir_base="/lab/runtime",
            binding=ContainerlabCaptureBinding("a" * 64, config),
            become=True,
        )
        self.capture = self.enterContext(
            patch("hyops_containerlab_adapter.migration.capture_existing_lab")
        )

    def test_capture_publishes_only_retained_content_identity(self):
        self.capture.return_value = {
            "archive": {"sha256": "b" * 64, "path": "/private/archive.tar.gz"},
        }
        digest = "sha256:" + "b" * 64
        self.assertEqual(
            self.adapter.execute(_REQUEST),
            {
                "outputs": {"archive_sha256": digest},
                "evidence": [
                    {
                        "name": "containerlab-archive",
                        "role": "recovery",
                        "digest": digest,
                    }
                ],
            },
        )
        self.capture.assert_called_once_with(
            platform="containerlab",
            host="source",
            output=self.adapter.archive,
            source_root="/lab/source",
            topology_relpath="lab.clab.yml",
            source_labdir_base="/lab/runtime",
            become=True,
            containerlab_binding=replace(
                self.adapter.binding, validate_archive=_validate_captured_archive
            ),
        )

    def test_capture_does_not_replace_an_existing_archive(self):
        self.adapter.archive.write_bytes(b"retained")
        with self.assertRaisesRegex(AdapterError, "^archive_exists$"):
            self.adapter.execute(_REQUEST)
        self.assertEqual(self.adapter.archive.read_bytes(), b"retained")
        self.capture.assert_not_called()

    def test_stage_cannot_supply_a_host_or_redirect_the_archive(self):
        for params, reason in (
            ({**_REQUEST, "operation_id": "dispatch-another"}, "operation_mismatch"),
            ({**_REQUEST, "inputs": {"host": "other"}}, "unsupported_capture_request"),
            (
                {**_REQUEST, "inputs": {"archive": "other"}},
                "unsupported_capture_request",
            ),
        ):
            with self.subTest(params=params):
                self.assertEqual(
                    _reply(
                        self.adapter,
                        {
                            "version": 1,
                            "id": 1,
                            "method": "admit",
                            "params": params,
                        },
                    )["result"],
                    {"allowed": False, "reason_code": reason},
                )
        self.capture.assert_not_called()

    def test_capture_failure_does_not_return_evidence_or_expose_errors(self):
        self.capture.side_effect = ValueError("unredacted remote diagnostic")
        with self.assertRaisesRegex(AdapterError, "^containerlab_capture_failed$"):
            self.adapter.execute(_REQUEST)
        self.assertFalse(self.adapter.archive.exists())
