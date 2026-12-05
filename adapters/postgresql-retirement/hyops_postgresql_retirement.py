"""Bound PostgreSQL retirement for a configured Kubernetes deployment."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import hyops
from hyops.authority.models import (
    AuthorityContext,
    AuthorityDenial,
    AuthorityEvaluation,
    AuthorityNotReady,
    AuthorityProviderIdentity,
)
from hyops.authority.registry import AuthorityProviderRegistry
from hyops.authority.resolver import AuthorityResolver
from hyops.continuity import (
    AdapterIdentity,
    AdmissionResult,
    ContinuityEngine,
    ControllerIdentity,
    EvidenceIdentity,
    ExecutionResult,
    WorkloadIdentity,
)
from hyops.continuity.api.v1alpha1 import API_VERSION_VALUE, decode
from hyops.continuity.errors import PostconditionFailed
from hyops.continuity.json_values import digest_json
from hyops.continuity.storage import FileOperationStore
from hyops.controller.binding import bind_operation, verify_operation
from hyops.controller.references import ReferenceBindingError
from hyops.controller.terminal import run_and_retain_terminal
from hyops.controller.transport import service_account_client

_DUMP, _DELETE = "retain-table", "retire-source"
_ADAPTER, _AUTHORITY = "postgresql-retirement", "postgresql-handoff"
_ARTIFACT, _ROLE = "required-table", "recovery_set"
_KUBE_NAME = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?\Z")
_KUBE_SUBDOMAIN = re.compile(
    r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*"
)
_SQL_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,62}\Z")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z")
_VERSION = "0.1.0"
_APPROVAL_VERSION = 4
_TRANSPORT_ERRORS = (HTTPException, OSError, ValueError)


@dataclass(frozen=True)
class Resource:
    name: str
    uid: str

    def __post_init__(self):
        if not (
            len(self.name) <= 253
            and _KUBE_SUBDOMAIN.fullmatch(self.name)
            and str(UUID(self.uid)) == self.uid
        ):
            raise ValueError("invalid resource identity")


@dataclass(frozen=True)
class Approval:
    namespace: str
    contract_namespace: str
    record_namespace: str
    source: Resource
    replacement: Resource
    client: Resource
    database: str
    database_user: str
    schema: str
    table: str
    source_database_id: str
    replacement_database_id: str
    state_digest: str
    client_login: str
    source_claims: tuple[Resource, ...]

    def __post_init__(self):
        namespaces = (self.namespace, self.contract_namespace, self.record_namespace)
        resources = (self.source, self.replacement, self.client)
        db_ids = (self.source_database_id, self.replacement_database_id)
        if len(set(namespaces)) != 3 or not all(
            _KUBE_NAME.fullmatch(n) for n in namespaces
        ):
            raise ValueError("target, contract and record namespaces must be distinct")
        if (
            not all(_KUBE_NAME.fullmatch(r.name) for r in resources)
            or len({r.name for r in resources}) != 3
            or len({r.uid for r in resources}) != 3
        ):
            raise ValueError(
                "source, replacement and client require distinct valid names and UIDs"
            )
        claims = tuple(sorted(self.source_claims, key=lambda claim: claim.name))
        if len({r.name for r in claims}) != len(claims) or len(
            {r.uid for r in (*resources, *claims)}
        ) != len(resources) + len(claims):
            raise ValueError("source claims must have distinct names and UIDs")
        object.__setattr__(self, "source_claims", claims)
        if self.client.name == f"{self.source.name}-0":
            raise ValueError("the client must survive source retirement")
        if max(len(self.source.name), len(self.replacement.name)) > 61:
            raise ValueError("StatefulSet name is too long for its pod")
        if not all(
            _SQL_NAME.fullmatch(n)
            for n in (
                self.database,
                self.database_user,
                self.schema,
                self.table,
                self.client_login,
            )
        ):
            raise ValueError("invalid PostgreSQL identifier")
        if self.client_login == self.database_user:
            raise ValueError("executor and client must use separate login roles")
        if len(set(db_ids)) != 2 or not all(
            re.fullmatch(r"[1-9][0-9]{0,19}", i) for i in db_ids
        ):
            raise ValueError(
                "database identities must be distinct numeric system identifiers"
            )
        if not _SHA256.fullmatch(self.state_digest):
            raise ValueError("invalid required state digest")

    @classmethod
    def read(cls, path):
        raw = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object
        )
        version = raw.pop("version", None) if isinstance(raw, dict) else None
        if type(version) is not int or version != _APPROVAL_VERSION:
            raise ValueError("invalid approval schema version")
        for field in ("source", "replacement", "client"):
            raw[field] = Resource(**raw[field])
        if not isinstance(raw.get("source_claims"), list):
            raise ValueError("source_claims must be a list of approved PVC identities")
        raw["source_claims"] = tuple(Resource(**claim) for claim in raw["source_claims"])
        return cls(**raw)

    @property
    def digest(self):
        return digest_json(self.to_document())

    def to_document(self):
        return {"version": _APPROVAL_VERSION, **asdict(self)}

    @property
    def guard_name(self):
        return f"postgresql-retire-{self.source.uid}"

    def guard_data(self, operation=""):
        return {"sourceUID": self.source.uid, "operation": operation}


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key in approved configuration")
        value[key] = item
    return value


def _table(schema, table):
    if not (_SQL_NAME.fullmatch(schema) and _SQL_NAME.fullmatch(table)):
        raise ValueError("invalid PostgreSQL identifier")
    return f'"{schema}"."{table}"'


def state_query(schema, table, *, database=None, login=None):
    predicates = []
    if database is not None:
        if _SQL_NAME.fullmatch(database) is None:
            raise ValueError("invalid PostgreSQL database name")
        predicates.append(f"pg_catalog.current_database() = '{database}'")
    if login is not None:
        if _SQL_NAME.fullmatch(login) is None:
            raise ValueError("invalid PostgreSQL login name")
        predicates.append(f"SESSION_USER = '{login}'")
    predicate = " WHERE " + " AND ".join(predicates) if predicates else ""
    relation = _table(schema, table)
    return f"""WITH columns AS (
        SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(
            a.attname, n.nspname, t.typname, a.atttypmod) ORDER BY a.attnum) AS shape
        FROM pg_catalog.pg_attribute AS a
        JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
        JOIN pg_catalog.pg_namespace AS n ON n.oid = t.typnamespace
        WHERE a.attrelid = '{relation}'::pg_catalog.regclass AND a.attnum > 0 AND NOT a.attisdropped
    ), contents AS (
        SELECT pg_catalog.jsonb_agg(v ORDER BY v::text COLLATE "C") AS rows
        FROM (SELECT pg_catalog.to_jsonb(t) AS v FROM {relation} AS t) AS r
    )
    SELECT pg_catalog.jsonb_build_array(
        (pg_catalog.pg_control_system()).system_identifier::text,
        'sha256:' || pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            pg_catalog.jsonb_build_array(COALESCE(shape, '[]'::jsonb),
                COALESCE(rows, '[]'::jsonb))::text, 'UTF8')), 'hex'))
    FROM columns CROSS JOIN contents{predicate};"""


def observed_state(raw):
    identifier, digest = json.loads(raw)
    if not (
        re.fullmatch(r"[1-9][0-9]{0,19}", identifier) and _SHA256.fullmatch(digest)
    ):
        raise ValueError("invalid PostgreSQL state observation")
    return identifier, digest


def retirement_contract(name, approval):
    if not _KUBE_NAME.fullmatch(name):
        raise ValueError("invalid contract name")
    return {
        "apiVersion": API_VERSION_VALUE,
        "kind": "ContinuityContract",
        "metadata": {"namespace": approval.contract_namespace, "name": name},
        "spec": {
            "workload": {
                "name": "postgresql-handoff",
                "revision": "1",
                "digest": approval.digest,
            },
            "authorities": [
                {"name": "replacement", "capability": _DELETE, "provider": _AUTHORITY}
            ],
            "recoverySets": [
                {
                    "name": "saved",
                    "producer": {
                        "stage": "preserve",
                        "evidence": _ARTIFACT,
                        "role": _ROLE,
                    },
                }
            ],
            "stages": [
                {
                    "id": "preserve",
                    "adapterRef": {"name": _ADAPTER},
                    "operation": _DUMP,
                },
                {
                    "id": "retire",
                    "adapterRef": {"name": _ADAPTER},
                    "operation": _DELETE,
                    "requires": ["preserve"],
                    "publish": ["retired"],
                    "recoverySets": ["saved"],
                    "authorityRef": "replacement",
                    "destructive": True,
                },
            ],
        },
    }


class Refusal(RuntimeError):
    pass


def _owned_by_set(metadata, resource):
    owners = metadata.get("ownerReferences", [])
    return len(owners) == 1 and (
        owners[0].get("apiVersion") == "apps/v1"
        and owners[0].get("kind") == "StatefulSet"
        and owners[0].get("name") == resource.name
        and owners[0].get("uid") == resource.uid
        and owners[0].get("controller") is True
    )


class KubernetesPostgres:
    def __init__(self, client, kubeconfig, approval):
        self.client, self.kubeconfig, self.approval = client, kubeconfig, approval
        self.sets = f"/apis/apps/v1/namespaces/{approval.namespace}/statefulsets"
        self.pods = f"/api/v1/namespaces/{approval.namespace}/pods"

    def request(self, method, path, payload=None):
        body = json.dumps(payload) if payload is not None else None
        media = (
            "application/json-patch+json" if method == "PATCH" else "application/json"
        )
        with closing(self.client.connect()) as conn:
            conn.request(method, path, body, {"Content-Type": media})
            with conn.getresponse() as response:
                return response.status, json.load(response)

    def client_survives(self):
        client = self.approval.client
        code, obj = self.request("GET", f"{self.pods}/{client.name}")
        return (
            code == 200
            and obj["metadata"]["uid"] == client.uid
            and not obj["metadata"].get("deletionTimestamp")
            and (
                not obj["metadata"].get("ownerReferences")
                or _owned_by_set(obj["metadata"], self.approval.replacement)
            )
        )

    def statefulset_version(self, resource):
        status, obj = self.request("GET", f"{self.sets}/{resource.name}")
        if (
            status != 200
            or obj["metadata"]["uid"] != resource.uid
            or obj["metadata"].get("deletionTimestamp")
            or (
                resource == self.approval.replacement
                and obj["metadata"].get("ownerReferences")
            )
            or obj["spec"].get("replicas") != 1
            or (
                resource == self.approval.source
                and obj["spec"]
                .get("persistentVolumeClaimRetentionPolicy", {})
                .get("whenDeleted", "Retain")
                != "Retain"
            )
            or type(obj["metadata"].get("generation")) is not int
            or obj.get("status", {}).get("observedGeneration")
            != obj["metadata"]["generation"]
            or obj.get("status", {}).get("replicas") != 1
            or obj.get("status", {}).get("readyReplicas") != 1
        ):
            return None
        status, pod = self.request("GET", f"{self.pods}/{resource.name}-0")
        if (
            status != 200
            or pod["metadata"].get("deletionTimestamp")
            or not _owned_by_set(pod["metadata"], resource)
        ):
            return None
        return obj["metadata"]["resourceVersion"]

    def source_storage_retained(self):
        plan = self.approval
        code, pod = self.request("GET", f"{self.pods}/{plan.source.name}-0")
        if (
            code != 200
            or pod["metadata"].get("deletionTimestamp")
            or not _owned_by_set(pod["metadata"], plan.source)
        ):
            return False
        attached = set()
        for volume in pod["spec"].get("volumes", ()):
            if "ephemeral" in volume:
                return False
            if "persistentVolumeClaim" in volume:
                attached.add(volume["persistentVolumeClaim"]["claimName"])
        if attached != {claim.name for claim in plan.source_claims}:
            return False
        for claim in plan.source_claims:
            path = f"/api/v1/namespaces/{plan.namespace}/persistentvolumeclaims/{claim.name}"
            code, current = self.request("GET", path)
            if code != 200:
                return False
            metadata = current["metadata"]
            if (
                metadata["uid"] != claim.uid
                or metadata.get("deletionTimestamp")
                or metadata.get("ownerReferences")
                or current.get("status", {}).get("phase") != "Bound"
            ):
                return False
        return True

    def _command(self, pod, *args, stdin=False):
        return [
            "kubectl",
            "--kubeconfig",
            str(self.kubeconfig),
            "--request-timeout=10s",
            "-n",
            self.approval.namespace,
            "exec",
            *(["-i"] if stdin else []),
            pod,
            "--",
            *args,
        ]

    def execute(self, pod, *args, data=None):
        proc = subprocess.run(
            self._command(pod, *args, stdin=data is not None),
            input=data,
            text=True,
            capture_output=True,
            check=False,
            timeout=20,
        )
        if proc.returncode:
            raise Refusal("PostgreSQL probe failed")
        return proc.stdout

    def connection(self, *, among_clients=False):
        return (
            ()
            if among_clients
            else (
                "-h",
                "127.0.0.1",
                "-U",
                self.approval.database_user,
                "-d",
                self.approval.database,
            )
        )

    def sql(self, pod, statement, *, among_clients=False):
        return self.execute(
            pod,
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            *self.connection(among_clients=among_clients),
            "--file=-",
            data=statement,
        )

    def observe(self, pod, *, among_clients=False):
        approval = self.approval
        return observed_state(
            self.sql(
                pod,
                state_query(
                    approval.schema,
                    approval.table,
                    database=approval.database,
                    login=approval.client_login if among_clients else None,
                ),
                among_clients=among_clients,
            )
        )

    def source_client_fence(self, pod):
        login = self.approval.client_login
        verdict = self.sql(
            pod,
            f"""SELECT CASE
            WHEN NOT EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{login}' AND NOT rolcanlogin
            ) THEN 'source_fence_required'
            WHEN EXISTS (
                SELECT 1 FROM pg_catalog.pg_stat_activity
                WHERE usename = '{login}'
            ) THEN 'source_clients_present'
            ELSE 'eligible' END;""",
        ).strip()
        return verdict if verdict == "eligible" else AuthorityDenial(verdict)

    def standalone_table(self, pod):
        table = _table(self.approval.schema, self.approval.table)
        return (
            self.sql(
                pod,
                f"""SELECT EXISTS (
                SELECT 1 FROM pg_catalog.pg_class AS relation
                WHERE relation.oid = '{table}'::pg_catalog.regclass
                    AND relation.relkind = 'r' AND NOT relation.relispartition
                    AND NOT EXISTS (
                        SELECT 1 FROM pg_catalog.pg_inherits
                        WHERE inhparent = relation.oid OR inhrelid = relation.oid
                    )
            );""",
            ).strip()
            == "t"
        )

    def claim_retirement(self, operation):
        plan = self.approval
        path = f"/api/v1/namespaces/{plan.namespace}/configmaps/{plan.guard_name}"
        status, guard = self.request("GET", path)
        if status != 200 or guard.get("data") != plan.guard_data():
            raise Refusal("source retirement guard is missing or already claimed")
        metadata = guard["metadata"]
        if metadata.get("deletionTimestamp"):
            raise Refusal("source retirement guard is being removed")
        status, saved = self.request(
            "PATCH",
            path,
            [
                {"op": "test", "path": "/metadata/uid", "value": metadata["uid"]},
                {
                    "op": "test",
                    "path": "/metadata/resourceVersion",
                    "value": metadata["resourceVersion"],
                },
                {"op": "test", "path": "/data", "value": plan.guard_data()},
                {"op": "replace", "path": "/data/operation", "value": operation},
            ],
        )
        if status != 200 or saved.get("data") != plan.guard_data(operation):
            raise Refusal("source retirement guard was not acquired")

    def prepare_fence(self, pod, gid):
        table = _table(self.approval.schema, self.approval.table)
        ready = self.sql(
            pod,
            f"""BEGIN;
            SELECT (pg_catalog.pg_control_system()).system_identifier::text =
                   '{self.approval.source_database_id}' AS approved \\gset
            \\if :approved
            LOCK TABLE ONLY {table} IN SHARE MODE NOWAIT;
            PREPARE TRANSACTION '{gid}';
            \\echo prepared
            \\else
            ROLLBACK;
            \\endif""",
        )
        if ready.strip() != "prepared":
            raise Refusal("could not prepare the approved source fence")

    def _fence_query(self, gid):
        return f"""SELECT (pg_catalog.pg_control_system()).system_identifier::text =
                       '{self.approval.source_database_id}' AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_prepared_xacts
                WHERE gid = '{gid}' AND database = current_database() AND owner = current_user
            )"""

    def prepared_fence_held(self, pod, gid):
        return self.sql(pod, self._fence_query(gid) + ";").strip() == "t"

    def retire_source(self, version, operation, record, verify_handoff):
        plan = self.approval
        source = f"{self.sets}/{plan.source.name}"
        pod_name = f"{plan.source.name}-0"
        pod = f"{self.pods}/{pod_name}"
        if not re.fullmatch(r"dispatch-[a-f0-9]{54}", operation):
            raise ValueError("invalid operation identity")
        gid = f"hyops-{operation}"
        if (
            self.sql(
                pod_name,
                """SELECT count(*) < pg_catalog.current_setting('max_prepared_transactions')::int
                   FROM pg_catalog.pg_prepared_xacts;""",
            ).strip()
            != "t"
        ):
            raise AuthorityNotReady(
                "prepared source fence unavailable",
                AuthorityDenial.SOURCE_FENCE_CAPACITY_UNAVAILABLE,
            )
        self.claim_retirement(operation)
        record("claimed")
        prepared = False
        try:
            self.prepare_fence(pod_name, gid)
            prepared = True
            record("pending")
            verify_handoff()
            if not self.prepared_fence_held(pod_name, gid):
                raise AuthorityNotReady(
                    "source write fence lost", AuthorityDenial.HANDOFF_UNVERIFIED
                )
        except Exception:
            if prepared:
                record("not_sent")
                self._release_after_refusal(pod_name, gid, "not_sent", record)
            else:
                # A lost PREPARE reply can leave a durable lock; no DELETE was sent.
                record("not_sent_fence_unconfirmed")
            raise
        try:
            status, _ = self.request(
                "DELETE",
                source,
                {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "preconditions": {
                        "uid": plan.source.uid,
                        "resourceVersion": version,
                    },
                    "propagationPolicy": "Foreground",
                },
            )
        except _TRANSPORT_ERRORS:
            status = None
        if status in {400, 401, 403, 405, 409, 422}:
            record("rejected")
            self._release_after_refusal(pod_name, gid, "rejected", record)
            raise Refusal("Kubernetes refused retirement")
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                source_status, resource = self.request("GET", source)
                pod_status, _ = self.request("GET", pod)
            except _TRANSPORT_ERRORS:
                pass
            else:
                if source_status == pod_status == 404:
                    record("confirmed")
                    return
                if (
                    source_status == 200
                    and resource.get("metadata", {}).get("uid") != plan.source.uid
                ):
                    break
            time.sleep(0.25)
        record("unconfirmed")
        raise Refusal("source retirement outcome could not be confirmed")

    def release_fence(self, pod, gid):
        self.sql(
            pod,
            f"""{self._fence_query(gid)} AS held \\gset
            \\if :held
            ROLLBACK PREPARED '{gid}';
            \\endif""",
        )

    def _release_after_refusal(self, pod, gid, outcome, record):
        try:
            self.release_fence(pod, gid)
        except (*_TRANSPORT_ERRORS, Refusal, subprocess.TimeoutExpired):
            record(outcome + "_fence_unconfirmed")

    @contextmanager
    def fence(self, pod):
        tag = "hyops-fence-" + uuid4().hex
        marker = _table(self.approval.schema, self.approval.table)
        command = self._command(
            pod,
            "env",
            f"PGAPPNAME={tag}",
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            *self.connection(),
            stdin=True,
        )
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as proc:

            def locked():
                return (
                    proc.poll() is None
                    and self.sql(
                        pod,
                        f"""SELECT EXISTS (
                   SELECT 1 FROM pg_catalog.pg_locks JOIN pg_catalog.pg_stat_activity USING (pid)
                   WHERE relation='{marker}'::regclass AND mode='ShareLock' AND granted AND application_name='{tag}');""",
                    ).strip()
                    == "t"
                )

            try:
                proc.stdin.write(
                    f"BEGIN; LOCK TABLE {marker} IN SHARE MODE NOWAIT;\n".encode()
                )
                proc.stdin.flush()
                deadline = time.monotonic() + 5
                while not locked():
                    if proc.poll() is not None or time.monotonic() >= deadline:
                        raise Refusal("PostgreSQL write fence unavailable")
                    time.sleep(0.1)
                yield locked
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


class Handoff:
    name = _AUTHORITY
    capabilities = frozenset({_DELETE})

    def __init__(self, postgres, operation):
        self.pg, self.operation = postgres, operation
        self.plan = postgres.approval
        self.binding = digest_json([operation, "retire", _DELETE, self.plan.digest])
        self.result = "not_checked"

    def validate_configuration(self, declaration, context):
        if declaration.config:
            raise ValueError(
                "operator-supplied authority configuration is not supported"
            )

    def live(self):
        p, pg = self.plan, self.pg
        try:
            if not pg.statefulset_version(p.source):
                return AuthorityDenial.RESOURCE_IDENTITY_CHANGED
            pod = f"{p.source.name}-0"
            if pg.observe(pod) != (
                p.source_database_id,
                p.state_digest,
            ):
                return AuthorityDenial.SOURCE_STATE_CHANGED
            replacement = self.replacement_live()
            if replacement != "eligible":
                return replacement
            fence = pg.source_client_fence(pod)
            if fence != "eligible":
                return fence
            if not pg.source_storage_retained():
                return AuthorityDenial.SOURCE_STORAGE_UNVERIFIED
            return "eligible"
        except (*_TRANSPORT_ERRORS, Refusal, subprocess.TimeoutExpired):
            return AuthorityDenial.HANDOFF_UNVERIFIED

    def replacement_live(self):
        p, pg = self.plan, self.pg
        try:
            if not pg.statefulset_version(p.replacement) or not pg.client_survives():
                return AuthorityDenial.RESOURCE_IDENTITY_CHANGED
            expected = p.replacement_database_id, p.state_digest
            pod = f"{p.replacement.name}-0"
            if not pg.standalone_table(pod) or pg.observe(pod) != expected:
                return AuthorityDenial.REPLACEMENT_STATE_MISMATCH
            if pg.observe(p.client.name, among_clients=True) != expected:
                return AuthorityDenial.CLIENT_NOT_ON_REPLACEMENT
        except (*_TRANSPORT_ERRORS, Refusal, subprocess.TimeoutExpired):
            return AuthorityDenial.HANDOFF_UNVERIFIED
        return "eligible"

    def evaluate(self, declaration, context):
        self.result = self.live()
        return AuthorityEvaluation(
            self.result == "eligible",
            self.result,
            self.result,
            instance=self.plan.source.uid,
            endpoint=self.plan.replacement.uid,
            revision=self.binding,
            denial=self.result if isinstance(self.result, AuthorityDenial) else None,
        )

    def admits(self, request):
        receipt = request.authority_receipt
        return (
            (request.operation_id, request.stage_id, request.operation)
            == (self.operation, "retire", _DELETE)
            and not request.inputs
            and receipt is not None
            and (
                receipt.capability,
                receipt.provider,
                receipt.state,
                receipt.instance,
                receipt.endpoint,
                receipt.revision,
            )
            == (
                _DELETE,
                self.name,
                "eligible",
                self.plan.source.uid,
                self.plan.replacement.uid,
                self.binding,
            )
        )


class RecoveryArtifact:
    def __init__(self, root, operation, workload):
        self.path = root / f"{operation}.sql"
        self.attempt_path = root / f"{operation}.retirement.json"
        self.retirement = "not_attempted"
        self.published = False
        self.expected = operation, workload, "preserve", _ARTIFACT, _ROLE

    def retain(self, data):
        self._write_new(self.path, data)
        self.published = True
        return EvidenceIdentity(
            _ARTIFACT, _ROLE, "sha256:" + hashlib.sha256(data).hexdigest()
        )

    def record_retirement(self, state):
        data = (json.dumps({"state": state}) + "\n").encode()
        if state == "claimed":
            self._write_new(self.attempt_path, data)
        else:
            update = self.attempt_path.with_suffix(".update")
            self._write_new(update, data)
            update.replace(self.attempt_path)
            self._sync_parent()
        self.retirement = state

    def _write_new(self, path, data):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        self._sync_parent()

    def _sync_parent(self):
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def open_evidence(
        self, operation_id, workload, producer_stage, name, role, *, deadline
    ):
        if (operation_id, workload, producer_stage, name, role) != self.expected:
            raise Refusal("retained evidence does not match the approved operation")
        return self.path.open("rb")


class Retirement:
    identity = AdapterIdentity(
        _ADAPTER, "hyops-postgresql-retirement", _VERSION, _VERSION
    )
    operations = frozenset({_DUMP, _DELETE})
    destructive_operations = frozenset({_DELETE})

    def __init__(self, authority, retained):
        self.authority, self.retained = authority, retained

    def admit(self, request):
        allowed = request.operation == _DUMP or self.authority.admits(request)
        return AdmissionResult(
            allowed=allowed, reason_code="" if allowed else "target_not_authorized"
        )

    def execute(self, request):
        authority = self.authority
        pg, plan = authority.pg, authority.plan
        pod = f"{plan.source.name}-0"
        if request.operation == _DUMP:
            if not pg.statefulset_version(plan.source):
                raise Refusal("source is not the approved single-replica workload")
            with pg.fence(pod) as locked:
                if not pg.standalone_table(pod):
                    raise Refusal(
                        "retirement requires an ordinary table without partitions or inheritance"
                    )
                if not pg.statefulset_version(plan.source) or pg.observe(pod) != (
                    plan.source_database_id,
                    plan.state_digest,
                ):
                    raise Refusal("source changed before capture")
                dump = pg.execute(
                    pod,
                    "pg_dump",
                    *pg.connection(),
                    f"--table={_table(plan.schema, plan.table)}",
                    "--no-owner",
                    "--no-privileges",
                )
                if not locked():
                    raise Refusal("source write fence lost during capture")
                return ExecutionResult(evidence=(self.retained.retain(dump.encode()),))
        if not authority.admits(request):
            raise Refusal("retirement is not authorized for this operation")

        def verify_handoff():
            authority.result = authority.live()
            if authority.result != "eligible":
                raise AuthorityNotReady("retirement refused", authority.result)
            if not pg.standalone_table(pod):
                raise AuthorityNotReady(
                    "source table changed", AuthorityDenial.SOURCE_STATE_CHANGED
                )

        version = pg.statefulset_version(plan.source)
        if not version:
            raise AuthorityNotReady(
                "source identity changed", AuthorityDenial.RESOURCE_IDENTITY_CHANGED
            )
        verify_handoff()
        pg.retire_source(
            version,
            authority.operation,
            self.retained.record_retirement,
            verify_handoff,
        )
        authority.result = authority.replacement_live()
        if authority.result != "eligible":
            raise PostconditionFailed()
        return ExecutionResult(outputs={"retired": plan.source.uid})

    def recover(self, request):
        raise Refusal("no automatic workload mutation was declared")


def dispatch(client, kubeconfig, plan, name, state_root, revision, *, request_uid):
    namespace, records = plan.contract_namespace, plan.record_namespace
    expected = decode(retirement_contract(name, plan)).spec
    request = client.read(namespace, name)
    if (
        request is None
        or request["metadata"]["uid"] != request_uid
        or decode(request).spec != expected
    ):
        raise Refusal("request does not match the approved deployment")
    receipt = bind_operation(client, records, namespace, name, expected_uid=request_uid)
    if verify_operation(client, records, receipt) != expected:
        raise Refusal("bound request does not match the approved deployment")
    pg = KubernetesPostgres(client, kubeconfig, plan)
    authority = Handoff(pg, receipt.operation_id)
    registry = AuthorityProviderRegistry()
    registry.register(
        authority,
        identity=AuthorityProviderIdentity(
            "direct",
            Retirement.identity.distribution,
            _VERSION,
            "hyops_postgresql_retirement:Handoff",
        ),
    )
    state_root.mkdir(mode=0o700, exist_ok=True)
    if state_root.stat().st_mode & 0o077:
        raise Refusal("state root must be private")
    workload = WorkloadIdentity("postgresql-handoff", "1", plan.digest)
    retained = RecoveryArtifact(state_root, receipt.operation_id, workload)
    engine = ContinuityEngine(
        adapters={_ADAPTER: Retirement(authority, retained)},
        authority_gate=AuthorityResolver(registry),
        authority_context=AuthorityContext(state_root, state_root, {}),
        controller_identity=ControllerIdentity(
            "hybridops-core", hyops.__version__, revision
        ),
        operation_store=FileOperationStore(state_root / "operations"),
        evidence_reader=retained,
    )
    terminal = run_and_retain_terminal(client, records, receipt, engine)
    return {
        "status": terminal.status,
        "reason": terminal.reason_code,
        "authority": next(
            (
                step.authority_denial
                for step in terminal.stages
                if step.authority_denial is not None
            ),
            authority.result,
        ),
        "operation": receipt.operation_id,
        "artifact": retained.path.name if retained.published else None,
        "retirement": retained.retirement,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--api-server", default="https://kubernetes.default.svc")
    parser.add_argument(
        "--credentials",
        type=Path,
        default=Path("/var/run/secrets/kubernetes.io/serviceaccount"),
    )
    parser.add_argument("--request", required=True)
    parser.add_argument("--request-uid", required=True)
    parser.add_argument("--state-root", type=Path, required=True)
    args = parser.parse_args()
    try:
        plan = Approval.read(args.approval)
        cred = args.credentials.resolve(strict=True)
        client = service_account_client(args.api_server, cred)
        with TemporaryDirectory(prefix="hyops-retire-") as directory:
            kubeconfig = Path(directory) / "kubeconfig.json"
            kubeconfig.write_text(
                json.dumps(
                    {
                        "apiVersion": "v1",
                        "kind": "Config",
                        "current-context": "scope",
                        "clusters": [
                            {
                                "name": "scope",
                                "cluster": {
                                    "server": args.api_server,
                                    "certificate-authority": str(cred / "ca.crt"),
                                },
                            }
                        ],
                        "users": [
                            {
                                "name": "executor",
                                "user": {"tokenFile": str(cred / "token")},
                            }
                        ],
                        "contexts": [
                            {
                                "name": "scope",
                                "context": {"cluster": "scope", "user": "executor"},
                            }
                        ],
                    }
                )
            )
            report = dispatch(
                client,
                kubeconfig,
                plan,
                args.request,
                args.state_root,
                os.environ["HYOPS_CONTROLLER_REVISION"],
                request_uid=args.request_uid,
            )
    except (Refusal, ReferenceBindingError, TypeError, ValueError, OSError, KeyError):
        print(
            json.dumps(
                {
                    "status": "refused",
                    "reason": "request or approved scope could not be verified",
                }
            )
        )
        return 2
    print(json.dumps(report))
    return 0 if report["status"] == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
