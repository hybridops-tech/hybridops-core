"""Capture, restore and rehearse declared Containerlab source trees."""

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
from dataclasses import dataclass, replace
from importlib.metadata import version
from ipaddress import IPv4Address
from pathlib import Path, PurePosixPath
from typing import ClassVar
from uuid import UUID

import yaml

from hyops.lab import migration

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
_TOPOLOGY_KEYS = {"name", "prefix", "mgmt", "topology"}
_TOPOLOGY_SECTIONS = {"defaults", "kinds", "groups", "nodes", "links"}
_NODE_KEYS = {
    "kind",
    "group",
    "image",
    "image-pull-policy",
    "binds",
    "env",
    "env-files",
    "startup-config",
    "entrypoint",
    "cmd",
    "exec",
    "user",
    "labels",
    "ports",
    "mgmt-ipv4",
    "mgmt-ipv6",
    "hostname",
    "sysctls",
    "cap-add",
    "cpu",
    "memory",
    "startup-delay",
    "restart-policy",
}


class AdapterError(ValueError):
    """A stable reason that does not reveal input or command output."""


def _check_request(operation_id: str, operation: str, request: dict) -> None:
    if request.get("operation_id") != operation_id:
        raise AdapterError("operation_mismatch")
    if request.get("operation") != operation or request.get("inputs") != {}:
        raise AdapterError(f"unsupported_{operation}_request")


@dataclass(frozen=True)
class _DeclaredLab:
    name: str
    containers: frozenset[str]

    def running_nodes(
        self, inspection: object, topology: Path | None = None
    ) -> list[dict]:
        if not isinstance(inspection, dict) or inspection.keys() != {self.name}:
            raise AdapterError("lab_node_inventory_mismatch")
        nodes = inspection[self.name]
        if not isinstance(nodes, list) or len(nodes) != len(self.containers):
            raise AdapterError("lab_node_inventory_mismatch")
        remaining = set(self.containers)
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("name"), str):
                raise AdapterError("lab_node_inventory_mismatch")
            name = node["name"]
            if name not in remaining or node.get("kind") != "linux":
                raise AdapterError("lab_node_inventory_mismatch")
            if node.get("state") != "running" or (
                topology is not None and node.get("absLabPath") != str(topology)
            ):
                raise AdapterError("lab_node_not_running")
            remaining.remove(name)
        return nodes


def _validate_topology(
    payload: bytes, topology: PurePosixPath, paths: dict
) -> _DeclaredLab:
    try:
        if b"{{" in payload or re.search(rb"\$(?:\{|[A-Za-z_0-9])", payload):
            raise ValueError("template")
        document = yaml.safe_load(payload)
    except (yaml.YAMLError, RecursionError, ValueError):
        raise AdapterError("unsupported_recovery_topology") from None
    if not isinstance(document, dict) or document.keys() - _TOPOLOGY_KEYS:
        raise AdapterError("unsupported_recovery_topology")
    layout = document.get("topology")
    if not isinstance(layout, dict) or layout.keys() - _TOPOLOGY_SECTIONS:
        raise AdapterError("unsupported_recovery_topology")
    mgmt = document.get("mgmt", {})
    if (
        not isinstance(mgmt, dict)
        or mgmt.keys()
        - {"network", "ipv4-subnet", "ipv4-gw", "ipv6-subnet", "ipv6-gw", "mtu"}
        or not isinstance(mgmt.get("network", ""), str)
        or mgmt.get("network") in {"bridge", "host", "none"}
    ):
        raise AdapterError("unsupported_recovery_topology")

    def retained_path(value, *, file_only):
        if (
            not isinstance(value, str)
            or not value
            or any(token in value for token in ("$", "~", "__clab", "\\", ":"))
            or any(ord(character) < 32 for character in value)
        ):
            raise AdapterError("unretained_topology_dependency")
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts:
            raise AdapterError("unretained_topology_dependency")
        entry = paths.get(topology.parent / path)
        if entry is None or (file_only and not entry.isfile()):
            raise AdapterError("unretained_topology_dependency")

    def check_node(node):
        if (
            not isinstance(node, dict)
            or node.keys() - _NODE_KEYS
            or node.get("kind", "linux") != "linux"
        ):
            raise AdapterError("unsupported_recovery_topology")
        env = node.get("env", {})
        if not isinstance(env, dict) or "__IMPORT_ENVS" in env:
            raise AdapterError("unsupported_recovery_topology")
        for field in ("binds", "env-files"):
            values = node.get(field, [])
            if not isinstance(values, list):
                raise AdapterError("unsupported_recovery_topology")
            for value in values:
                if field == "binds":
                    if not isinstance(value, str) or ":" not in value:
                        raise AdapterError("unsupported_recovery_topology")
                    value = value.split(":", 1)[0]
                retained_path(value, file_only=field == "env-files")
        if node.get("startup-config"):
            retained_path(node["startup-config"], file_only=True)

    check_node(layout.get("defaults", {}))
    for section in ("kinds", "groups", "nodes"):
        values = layout.get(section, {})
        if not isinstance(values, dict):
            raise AdapterError("unsupported_recovery_topology")
        for node in values.values():
            check_node(node)
    name = document.get("name")
    nodes = layout.get("nodes")
    prefix = document.get("prefix", "clab")
    if (
        not isinstance(name, str)
        or not name
        or not isinstance(prefix, str)
        or not nodes
        or not all(isinstance(n, str) and n for n in nodes)
    ):
        raise AdapterError("unsupported_recovery_topology")
    links = layout.get("links", [])
    if not isinstance(links, list):
        raise AdapterError("unsupported_recovery_topology")
    for link in links:
        if not isinstance(link, dict) or link.keys() != {"endpoints"}:
            raise AdapterError("unsupported_recovery_topology")
        endpoints = link["endpoints"]
        if not isinstance(endpoints, list) or len(endpoints) != 2:
            raise AdapterError("unsupported_recovery_topology")
        for endpoint in endpoints:
            if not isinstance(endpoint, str) or endpoint.count(":") != 1:
                raise AdapterError("unsupported_recovery_topology")
            node, interface = endpoint.split(":")
            if (
                node not in nodes
                or node.strip().lower() in {"host", "macvlan", "mgmt-net"}
                or not interface
            ):
                raise AdapterError("unsupported_recovery_topology")
    if prefix == "__lab-name":
        prefix = f"{name}-"
    elif prefix:
        prefix = f"{prefix}-{name}-"
    return _DeclaredLab(name, frozenset(f"{prefix}{node}" for node in nodes))


def _validate_captured_archive(archive: Path, report: dict) -> None:
    metadata = report["containerlab"]
    if not metadata["source_instance_sha256"]:
        raise AdapterError("source_instance_identity_unavailable")
    with tarfile.open(archive, "r:*") as handle:
        _source_members(handle, metadata)


@dataclass(frozen=True)
class Capture:
    operation: ClassVar[str] = "capture"
    operation_id: str
    archive: Path
    source_host: str
    source_root: str
    topology_relpath: str
    source_labdir_base: str
    binding: migration.ContainerlabCaptureBinding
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
            report = migration.capture_existing_lab(
                platform="containerlab",
                host=self.source_host,
                output=self.archive,
                source_root=self.source_root,
                topology_relpath=self.topology_relpath,
                source_labdir_base=self.source_labdir_base,
                become=self.become,
                containerlab_binding=replace(
                    self.binding, validate_archive=_validate_captured_archive
                ),
            )
        except AdapterError:
            raise
        except (OSError, ValueError, tarfile.TarError):
            raise AdapterError("containerlab_capture_failed") from None
        digest = "sha256:" + report["archive"]["sha256"]
        return {
            "outputs": {"archive_sha256": digest},
            "evidence": [
                {"name": "containerlab-archive", "role": "recovery", "digest": digest}
            ],
        }


def _instance_identity() -> str:
    try:
        instance = UUID(Path("/sys/class/dmi/id/product_uuid").read_text().strip())
    except (OSError, ValueError):
        raise AdapterError("rehearsal_host_identity_unavailable") from None
    if instance.int in {0, (1 << 128) - 1}:
        raise AdapterError("rehearsal_host_identity_unavailable")
    return hashlib.sha256(instance.bytes).hexdigest()


def _source_members(
    handle: tarfile.TarFile, metadata: dict
) -> tuple[list[tarfile.TarInfo], _DeclaredLab]:
    root = metadata["bundle_root"]
    selected = {}
    inspection = None
    for member in handle:
        path = PurePosixPath(member.name)
        parts = path.parts
        if parts in {(), (root,)} and member.isdir():
            continue
        if (
            len(parts) == 2
            and parts[0] == root
            and parts[1] in _METADATA
            and member.isfile()
        ):
            if parts[1] == "containerlab-inspect.json":
                inspection = member
            if parts[1] == _MANIFEST:
                with handle.extractfile(member) as manifest:
                    value = json.load(manifest)
                if not isinstance(value, dict) or any(
                    value.get(key, default) != default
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
        selected[PurePosixPath(*parts[2:])] = member
    topology = PurePosixPath(metadata["topology_relpath"])
    with handle.extractfile(selected[topology]) as stream:
        lab = _validate_topology(stream.read(), topology, selected)
    if metadata["source_instance_sha256"]:
        if inspection is None or inspection.size > 16 * 1024 * 1024:
            raise AdapterError("source_inventory_unavailable")
        try:
            with handle.extractfile(inspection) as stream:
                lab.running_nodes(json.load(stream))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise AdapterError("source_inventory_unavailable") from None
    return list(selected.values()), lab


def _docker(
    *args: str, stdout: int = subprocess.DEVNULL
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", *args],
        env={"PATH": os.defpath},
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=15,
    )


@dataclass(frozen=True)
class _RehearsalProbe:
    node: str
    interface: str
    address: IPv4Address

    def check_host(self, source_instance: str) -> str:
        if not source_instance:
            raise AdapterError("source_instance_identity_unavailable")
        target = _instance_identity()
        if target == source_instance:
            raise AdapterError("rehearsal_on_source")
        return target

    def verify(self, nodes: list[dict]) -> None:
        matching = [node for node in nodes if node.get("name") == self.node]
        if len(matching) != 1 or matching[0].get("kind") != "linux":
            raise AdapterError("rehearsal_probe_node_unavailable")
        container = matching[0].get("container_id")
        if not isinstance(container, str) or not re.fullmatch(
            r"(?:[0-9a-f]{12}|[0-9a-f]{64})", container
        ):
            raise AdapterError("rehearsal_probe_node_unavailable")
        try:
            _docker(
                "exec",
                container,
                "ping",
                "-q",
                "-I",
                self.interface,
                "-c",
                "2",
                "-W",
                "2",
                str(self.address),
            )
        except (OSError, subprocess.SubprocessError):
            raise AdapterError("rehearsal_probe_failed") from None


@dataclass(frozen=True)
class Restore:
    operation_id: str
    archive: Path
    digest: str
    destination: Path
    containerlab: Path
    rehearsal: _RehearsalProbe | None = None

    @property
    def operation(self) -> str:
        return "rehearse" if self.rehearsal is not None else "restore"

    def check_target(self) -> None:
        if self.destination.exists() or self.destination.is_symlink():
            raise AdapterError("destination_exists")
        try:
            containers = _docker("ps", "--all", "--quiet", stdout=subprocess.PIPE)
        except (OSError, subprocess.SubprocessError):
            raise AdapterError("target_runtime_unavailable") from None
        if containers.stdout.strip():
            raise AdapterError("target_not_empty")
        if self.native("inspect", "--all", "--format", "json"):
            raise AdapterError("target_not_empty")

    def inspect_archive(self, archive: Path) -> dict:
        try:
            report = migration.inspect_migration_archive(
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

    def admit(self, request: dict) -> None:
        _check_request(self.operation_id, self.operation, request)
        metadata = self.inspect_archive(self.archive)["containerlab"]
        if self.rehearsal is not None:
            self.rehearsal.check_host(metadata["source_instance_sha256"])
        with tarfile.open(self.archive, "r:*") as handle:
            _source_members(handle, metadata)
        self.check_target()

    def execute(self, request: dict) -> dict:
        _check_request(self.operation_id, self.operation, request)
        report = self.inspect_archive(self.archive)
        if self.rehearsal is not None:
            self.rehearsal.check_host(report["containerlab"]["source_instance_sha256"])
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
                members, lab = _source_members(handle, metadata)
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
        nodes = lab.running_nodes(labs, topology)
        outputs = {"archive_sha256": self.digest, "node_count": len(nodes)}
        evidence = []
        if self.rehearsal is not None:
            target = self.rehearsal.check_host(metadata["source_instance_sha256"])
            self.rehearsal.verify(nodes)
            outputs["rehearsal_instance_sha256"] = "sha256:" + target
            evidence.append(
                {
                    "name": "containerlab-archive",
                    "role": "recovery",
                    "digest": self.digest,
                }
            )
        return {
            "outputs": outputs,
            "evidence": evidence,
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
    rehearse = operations.add_parser("rehearse")
    rehearse.add_argument("--probe-node", required=True)
    rehearse.add_argument("--probe-interface", required=True)
    rehearse.add_argument("--probe-address", type=IPv4Address, required=True)
    for operation in (restore, rehearse):
        operation.add_argument("--archive-digest", required=True)
        operation.add_argument("--destination", type=Path, required=True)
        operation.add_argument("--containerlab", type=Path, required=True)
    for operation in (capture, restore, rehearse):
        operation.add_argument("--operation-id", required=True)
        operation.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args()
    if not hasattr(migration, "ContainerlabCaptureBinding"):
        parser.error(
            "incompatible Core: install Core and the adapter from the same integration revision"
        )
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
            migration.ContainerlabCaptureBinding(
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
    probe = None
    if args.operation == "rehearse":
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", args.probe_node):
            parser.error("--probe-node must be the full restored container name")
        if args.probe_interface == "lo" or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", args.probe_interface
        ):
            parser.error("--probe-interface must be a Linux interface name")
        address = args.probe_address
        if (
            address.is_loopback
            or address.is_multicast
            or address.is_unspecified
            or address.is_reserved
        ):
            parser.error("--probe-address must be a remote unicast IPv4 address")
        probe = _RehearsalProbe(args.probe_node, args.probe_interface, address)
    return Restore(
        args.operation_id,
        args.archive,
        args.archive_digest,
        destination,
        args.containerlab,
        probe,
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
