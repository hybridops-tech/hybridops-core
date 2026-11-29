"""Restore a retained Containerlab source tree on an empty runtime."""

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

from hyops.lab.migration import inspect_migration_archive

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


class RestoreError(ValueError):
    """A stable reason that does not reveal input or command output."""


@dataclass(frozen=True)
class Restore:
    operation_id: str
    archive: Path
    digest: str
    destination: Path
    containerlab: Path

    def check_request(self, request: dict) -> None:
        if request.get("operation_id") != self.operation_id:
            raise RestoreError("operation_mismatch")
        if request.get("operation") != "restore" or request.get("inputs") != {}:
            raise RestoreError("unsupported_restore_request")

    def check_target(self) -> None:
        if self.destination.exists() or self.destination.is_symlink():
            raise RestoreError("destination_exists")
        if self.native("inspect", "--all", "--format", "json"):
            raise RestoreError("target_not_empty")

    def inspect_archive(self, archive: Path) -> dict:
        try:
            report = inspect_migration_archive(
                platform="containerlab",
                archive=archive,
                expected_sha256=self.digest.removeprefix("sha256:"),
            )
        except (OSError, ValueError, tarfile.TarError):
            raise RestoreError("invalid_recovery_archive") from None
        metadata = report["containerlab"]
        if (
            metadata["mode"] != "rebuild"
            or not metadata["source_root_included"]
            or metadata["native_config_save_attempted"]
        ):
            raise RestoreError("unsupported_recovery_archive")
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
                        raise RestoreError("unsupported_recovery_archive")
                continue
            if parts[:2] != (root, "lab-source") or parts[2:3] == ("startup-configs",):
                raise RestoreError("unsupported_recovery_archive")
            selected.append(member)
        return selected

    def admit(self, request: dict) -> None:
        self.check_request(request)
        self.check_target()
        report = self.inspect_archive(self.archive)
        with tarfile.open(self.archive, "r:*") as handle:
            self.source_members(handle, report["containerlab"]["bundle_root"])

    def execute(self, request: dict) -> dict:
        self.check_request(request)
        report = self.inspect_archive(self.archive)
        required = (
            report["archive"]["size_bytes"] + report["archive"]["expanded_size_bytes"]
        )
        if required > shutil.disk_usage(self.destination.parent).free:
            raise RestoreError("insufficient_restore_space")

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
            raise RestoreError("restored_lab_not_running")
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
            raise RestoreError(f"containerlab_{action}_failed") from None
        if not isinstance(result, dict):
            raise RestoreError(f"containerlab_{action}_failed")
        return result


def _describe() -> dict:
    return {
        "identity": {
            "name": "containerlab",
            "distribution": _DISTRIBUTION,
            "version": version(_DISTRIBUTION),
            "revision": "sha256:"
            + hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "contract_version": "1",
        },
        "operations": ["restore"],
        "destructive_operations": [],
        "owned_cleanup": [],
    }


def _reply(adapter: Restore, request: dict) -> dict:
    if (
        not isinstance(request, dict)
        or request.keys() != {"version", "id", "method", "params"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or type(request["id"]) is not int
        or not isinstance(request["params"], dict)
    ):
        raise RestoreError("invalid_adapter_request")
    method, params = request["method"], request["params"]
    if method == "describe" and params == {}:
        result = _describe()
    elif method == "admit":
        try:
            adapter.admit(params)
        except RestoreError as exc:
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
        raise RestoreError("invalid_adapter_request")
    return {"version": 1, "id": request["id"], "result": result}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-digest", required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--containerlab", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.archive_digest):
        parser.error("--archive-digest must be a SHA-256 identity")
    if not all(
        path.is_absolute()
        for path in (args.archive, args.destination, args.containerlab)
    ):
        parser.error("archive, destination and executable paths must be absolute")
    destination = args.destination.parent.resolve() / args.destination.name
    if not destination.parent.is_dir() or destination.parent == destination:
        parser.error("--destination must have an existing parent")
    adapter = Restore(
        args.operation_id,
        args.archive,
        args.archive_digest,
        destination,
        args.containerlab,
    )
    while frame := sys.stdin.buffer.readline(_FRAME_LIMIT + 1):
        try:
            if len(frame) > _FRAME_LIMIT or not frame.endswith(b"\n"):
                raise RestoreError("invalid_adapter_request")
            response = _reply(adapter, json.loads(frame))
            print(json.dumps(response, allow_nan=False), flush=True)
        except RestoreError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except (OSError, ValueError, tarfile.TarError, RecursionError):
            print("containerlab_restore_failed", file=sys.stderr)
            return 1
    return 0
