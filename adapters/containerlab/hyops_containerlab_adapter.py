"""Capture and restore declared Containerlab source trees."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path, PurePosixPath
from typing import ClassVar

from hyops.lab.migration import (
    ContainerlabCaptureBinding,
    capture_existing_lab,
    inspect_migration_archive,
)

_DISTRIBUTION = "hyops-containerlab-adapter"
_FRAME_LIMIT = 1024 * 1024
_MANIFEST = "hybridops-recovery-manifest.json"
_METADATA = frozenset(
    {
        _MANIFEST,
        "containerlab-version.json",
        "containerlab-inspect.json",
    }
)


class AdapterError(ValueError):
    """A stable reason that does not reveal input or command output."""


def _check_request(operation_id: str, operation: str, request: dict) -> None:
    if request.get("operation_id") != operation_id:
        raise AdapterError("operation_mismatch")
    if request.get("operation") != operation or request.get("inputs") != {}:
        raise AdapterError(f"unsupported_{operation}_request")


@dataclass(frozen=True)
class Capture:
    operation: ClassVar[str] = "capture"
    operation_id: str
    archive: Path
    source_host: str
    source_root: str
    topology_relpath: str
    source_labdir_base: str
    binding: ContainerlabCaptureBinding
    become: bool

    def admit(self, request: dict) -> None:
        _check_request(self.operation_id, self.operation, request)
        if self.archive.exists() or self.archive.is_symlink():
            raise AdapterError("archive_exists")
        if not self.binding.ssh_config.is_file():
            raise AdapterError("ssh_config_unavailable")

    def execute(self, request: dict) -> dict:
        self.admit(request)
        try:
            report = capture_existing_lab(
                platform="containerlab",
                host=self.source_host,
                output=self.archive,
                source_root=self.source_root,
                topology_relpath=self.topology_relpath,
                source_labdir_base=self.source_labdir_base,
                become=self.become,
                containerlab_binding=self.binding,
            )
        except (OSError, ValueError, tarfile.TarError):
            raise AdapterError("containerlab_capture_failed") from None
        digest = "sha256:" + report["archive"]["sha256"]
        return {
            "outputs": {"archive_sha256": digest},
            "evidence": [
                {"name": "containerlab-archive", "role": "recovery", "digest": digest}
            ],
        }


@dataclass(frozen=True)
class Restore:
    operation: ClassVar[str] = "restore"
    operation_id: str
    archive: Path
    digest: str
    destination: Path
    containerlab: Path

    def check_target(self) -> None:
        if self.destination.exists() or self.destination.is_symlink():
            raise AdapterError("destination_exists")
        if self.native("inspect", "--all", "--format", "json"):
            raise AdapterError("target_not_empty")

    def inspect_archive(self, archive: Path) -> dict:
        try:
            report = inspect_migration_archive(
                platform="containerlab",
                archive=archive,
                expected_sha256=self.digest.removeprefix("sha256:"),
            )
        except (OSError, ValueError, tarfile.TarError):
            raise AdapterError("invalid_recovery_archive") from None
        metadata = report["containerlab"]
        if (
            metadata["mode"] != "rebuild"
            or not metadata["source_root_included"]
            or metadata["native_config_save_attempted"]
        ):
            raise AdapterError("unsupported_recovery_archive")
        return report

    def source_members(
        self, handle: tarfile.TarFile, root: str
    ) -> list[tarfile.TarInfo]:
        selected = []
        for member in handle:
            parts = PurePosixPath(member.name).parts
            if parts in {(), (root,)} and member.isdir():
                continue
            if (
                len(parts) == 2
                and parts[0] == root
                and parts[1] in _METADATA
                and member.isfile()
            ):
                if parts[1] == _MANIFEST:
                    with handle.extractfile(member) as manifest:
                        metadata = json.load(manifest)
                    if not isinstance(metadata, dict) or any(
                        metadata.get(key, default) != default
                        for key, default in (
                            ("native_snapshots_requested", False),
                            ("lab_directory_included", False),
                            ("additional_paths_count", 0),
                        )
                    ):
                        raise AdapterError("unsupported_recovery_archive")
                continue
            if parts[:2] != (root, "lab-source") or parts[2:3] == ("startup-configs",):
                raise AdapterError("unsupported_recovery_archive")
            selected.append(member)
        return selected

    def admit(self, request: dict) -> None:
        _check_request(self.operation_id, self.operation, request)
        self.check_target()
        report = self.inspect_archive(self.archive)
        with tarfile.open(self.archive, "r:*") as handle:
            self.source_members(handle, report["containerlab"]["bundle_root"])

    def execute(self, request: dict) -> dict:
        _check_request(self.operation_id, self.operation, request)
        report = self.inspect_archive(self.archive)
        required = (
            report["archive"]["size_bytes"] + report["archive"]["expanded_size_bytes"]
        )
        if required > shutil.disk_usage(self.destination.parent).free:
            raise AdapterError("insufficient_restore_space")

        with tempfile.TemporaryDirectory(
            dir=self.destination.parent, prefix=".containerlab-restore-"
        ) as temporary:
            # Verify the same private copy that will be extracted.
            snapshot = Path(temporary) / "recovery.tar.gz"
            shutil.copyfile(self.archive, snapshot)
            report = self.inspect_archive(snapshot)
            metadata = report["containerlab"]
            root = metadata["bundle_root"]
            with tarfile.open(snapshot, "r:*") as handle:
                members = self.source_members(handle, root)
                self.check_target()
                self.destination.mkdir(mode=0o700)
                handle.extractall(self.destination, members=members, filter="data")

        labdir = self.destination / "labdirs"
        labdir.mkdir(mode=0o700)
        topology = self.destination / root / "lab-source" / metadata["topology_relpath"]
        self.native(
            "deploy", "--topo", str(topology), "--format", "json", labdir=labdir
        )
        labs = self.native(
            "inspect", "--topo", str(topology), "--format", "json", labdir=labdir
        )
        nodes = next(iter(labs.values()), None)
        if (
            len(labs) != 1
            or not isinstance(nodes, list)
            or not nodes
            or not all(
                isinstance(node, dict)
                and node.get("state") == "running"
                and node.get("absLabPath") == str(topology)
                for node in nodes
            )
        ):
            raise AdapterError("restored_lab_not_running")
        return {
            "outputs": {
                "archive_sha256": self.digest,
                "node_count": len(nodes),
            },
            "evidence": [],
        }

    def native(self, *args: str, labdir: Path | None = None) -> dict:
        env = {"PATH": os.defpath, "CLAB_VERSION_CHECK": "disable"}
        if labdir is not None:
            env["CLAB_LABDIR_BASE"] = str(labdir)
        action = args[0]
        try:
            completed = subprocess.run(
                [str(self.containerlab), *args, "--runtime", "docker"],
                cwd=self.destination.parent,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=300 if action == "deploy" else 30,
            )
            result = json.loads(completed.stdout)
        except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
            raise AdapterError(f"containerlab_{action}_failed") from None
        if not isinstance(result, dict):
            raise AdapterError(f"containerlab_{action}_failed")
        return result


def _describe(operation: str) -> dict:
    return {
        "identity": {
            "name": "containerlab",
            "distribution": _DISTRIBUTION,
            "version": version(_DISTRIBUTION),
            "revision": "sha256:"
            + hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "contract_version": "1",
        },
        "operations": [operation],
        "destructive_operations": [],
        "owned_cleanup": [],
    }


def _reply(adapter: Capture | Restore, request: dict) -> dict:
    if (
        not isinstance(request, dict)
        or request.keys() != {"version", "id", "method", "params"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or type(request["id"]) is not int
        or not isinstance(request["params"], dict)
    ):
        raise AdapterError("invalid_adapter_request")
    method, params = request["method"], request["params"]
    if method == "describe" and params == {}:
        result = _describe(adapter.operation)
    elif method == "admit":
        try:
            adapter.admit(params)
        except AdapterError as exc:
            result = {"allowed": False, "reason_code": str(exc)}
        except (OSError, ValueError, tarfile.TarError, RecursionError):
            result = {"allowed": False, "reason_code": "recovery_archive_unreadable"}
        else:
            result = {"allowed": True, "reason_code": ""}
    elif method == "execute":
        result = adapter.execute(params)
    elif method == "recover":
        result = {"succeeded": False, "reason_code": "recovery_not_owned"}
    else:
        raise AdapterError("invalid_adapter_request")
    return {"version": 1, "id": request["id"], "result": result}


def _configure() -> Capture | Restore:
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="operation", required=True)
    capture = operations.add_parser("capture")
    capture.add_argument("--source-host", required=True)
    capture.add_argument("--ssh-config", type=Path, required=True)
    capture.add_argument("--source-root", required=True)
    capture.add_argument("--topology-relpath", default="lab.clab.yml")
    capture.add_argument("--topology-digest", required=True)
    capture.add_argument("--source-labdir-base", required=True)
    capture.add_argument("--become", action="store_true")
    restore = operations.add_parser("restore")
    restore.add_argument("--archive-digest", required=True)
    restore.add_argument("--destination", type=Path, required=True)
    restore.add_argument("--containerlab", type=Path, required=True)
    for operation in (capture, restore):
        operation.add_argument("--operation-id", required=True)
        operation.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args()
    if not args.archive.is_absolute():
        parser.error("--archive must be absolute")
    if args.operation == "capture":
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.topology_digest):
            parser.error("--topology-digest must be a SHA-256 identity")
        source = PurePosixPath(args.source_root)
        if not source.is_absolute() or source == PurePosixPath("/"):
            parser.error("--source-root must be an absolute lab directory")
        if not args.ssh_config.is_absolute() or not args.archive.parent.is_dir():
            parser.error(
                "capture needs an absolute SSH config and existing archive parent"
            )
        return Capture(
            args.operation_id,
            args.archive,
            args.source_host,
            args.source_root,
            args.topology_relpath,
            args.source_labdir_base,
            ContainerlabCaptureBinding(
                args.topology_digest.removeprefix("sha256:"), args.ssh_config
            ),
            args.become,
        )
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.archive_digest):
        parser.error("--archive-digest must be a SHA-256 identity")
    if not all(path.is_absolute() for path in (args.destination, args.containerlab)):
        parser.error("destination and executable paths must be absolute")
    destination = args.destination.parent.resolve() / args.destination.name
    if not destination.parent.is_dir() or destination.parent == destination:
        parser.error("--destination must have an existing parent")
    return Restore(
        args.operation_id,
        args.archive,
        args.archive_digest,
        destination,
        args.containerlab,
    )


def main() -> int:
    adapter = _configure()
    while frame := sys.stdin.buffer.readline(_FRAME_LIMIT + 1):
        try:
            if len(frame) > _FRAME_LIMIT or not frame.endswith(b"\n"):
                raise AdapterError("invalid_adapter_request")
            response = _reply(adapter, json.loads(frame))
            print(json.dumps(response, allow_nan=False), flush=True)
        except AdapterError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except (OSError, ValueError, tarfile.TarError, RecursionError):
            print(f"containerlab_{adapter.operation}_failed", file=sys.stderr)
            return 1
    return 0
