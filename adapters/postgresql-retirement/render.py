"""Render an approved request or its separately scoped executor Job."""

import argparse
import json
import re
from pathlib import Path
from uuid import UUID

from hyops_postgresql_retirement import Approval, retirement_contract, state_query

from hyops.continuity.api import API_GROUP
from hyops.continuity.json_values import digest_json
from hyops.controller.binding import record_names
from hyops.controller.client import valid_namespace


def _object(kind, name, namespace, version="v1", **values):
    return {
        "apiVersion": version,
        "kind": kind,
        "metadata": {"namespace": namespace, "name": name},
        **values,
    }


def _rule(group, resources, verbs, names=()):
    rule = {"apiGroups": [group], "resources": resources, "verbs": verbs}
    if names:
        rule["resourceNames"] = names
    return rule


def source_guard(plan):
    return _object("ConfigMap", plan.guard_name, plan.namespace, data=plan.guard_data())


def job_resources(plan, request, image, state_claim, *, request_uid, local_image=False):
    if not valid_namespace(request) or not valid_namespace(state_claim):
        raise ValueError("invalid request or evidence claim name")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@-]*", image) or (
        not local_image and not re.search(r"@sha256:[a-f0-9]{64}$", image)
    ):
        raise ValueError("executor image must be digest-pinned unless loaded locally")

    if str(UUID(request_uid)) != request_uid:
        raise ValueError("invalid request UID")
    keys = record_names(request_uid)
    key = digest_json([plan.digest, request_uid]).split(":")[1][:24]
    name = f"retire-{key}"
    records = plan.record_namespace
    subject = {"kind": "ServiceAccount", "name": name, "namespace": records}
    items = [_object("ServiceAccount", name, records)]
    pods = [f"{plan.source.name}-0", f"{plan.replacement.name}-0", plan.client.name]
    permissions = {
        plan.contract_namespace: [
            _rule(API_GROUP, ["continuitycontracts"], ["get", "patch"], [request]),
            _rule("", ["configmaps"], ["get"], [keys.terminal]),
            _rule("", ["configmaps"], ["create"]),
        ],
        records: [
            _rule("", ["configmaps"], ["get", "patch"], [keys.binding]),
            _rule("", ["configmaps"], ["get"], [keys.dispatch, keys.terminal]),
            _rule("", ["configmaps"], ["create"]),
        ],
        plan.namespace: [
            _rule(
                "apps",
                ["statefulsets"],
                ["get"],
                [plan.source.name, plan.replacement.name],
            ),
            _rule("apps", ["statefulsets"], ["delete"], [plan.source.name]),
            _rule("", ["pods"], ["get"], pods),
            _rule("", ["pods/exec"], ["get", "create"], pods),
            _rule("", ["configmaps"], ["get", "patch"], [plan.guard_name]),
        ],
    }
    if plan.source_claims:
        permissions[plan.namespace].append(
            _rule(
                "",
                ["persistentvolumeclaims"],
                ["get"],
                [claim.name for claim in plan.source_claims],
            )
        )
    group = "rbac.authorization.k8s.io"
    for namespace, rules in permissions.items():
        items.extend(
            (
                _object("Role", name, namespace, f"{group}/v1", rules=rules),
                _object(
                    "RoleBinding",
                    name,
                    namespace,
                    f"{group}/v1",
                    subjects=[subject],
                    roleRef={"apiGroup": group, "kind": "Role", "name": name},
                ),
            )
        )
    items.append(
        _object(
            "ConfigMap",
            name,
            records,
            immutable=True,
            data={"approval.json": json.dumps(plan.to_document(), sort_keys=True)},
        )
    )
    pod = {
        "serviceAccountName": name,
        "restartPolicy": "Never",
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 65532,
            "runAsGroup": 65532,
            "fsGroup": 65532,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": "executor",
                "image": image,
                "imagePullPolicy": "Never" if local_image else "IfNotPresent",
                "args": [
                    "--approval",
                    "/approval/approval.json",
                    "--request",
                    request,
                    "--request-uid",
                    request_uid,
                    "--state-root",
                    f"/retained/{name}",
                ],
                "env": [{"name": "HOME", "value": "/tmp"}],
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "readOnlyRootFilesystem": True,
                    "capabilities": {"drop": ["ALL"]},
                },
                "volumeMounts": [
                    {"name": "approval", "mountPath": "/approval", "readOnly": True},
                    {"name": "retained", "mountPath": "/retained"},
                    {"name": "tmp", "mountPath": "/tmp"},
                ],
            }
        ],
        "volumes": [
            {"name": "approval", "configMap": {"name": name}},
            {"name": "retained", "persistentVolumeClaim": {"claimName": state_claim}},
            {"name": "tmp", "emptyDir": {}},
        ],
    }
    if not local_image:
        pod["nodeSelector"] = {"kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64"}
    items.append(
        _object(
            "Job",
            name,
            records,
            "batch/v1",
            spec={
                "backoffLimit": 0,
                "activeDeadlineSeconds": 300,
                "template": {"spec": pod},
            },
        )
    )
    return {"apiVersion": "v1", "kind": "List", "items": items}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="kind", required=True)
    observe = commands.add_parser("observe-sql")
    observe.add_argument("--schema", required=True)
    observe.add_argument("--table", required=True)
    guard = commands.add_parser("guard")
    guard.add_argument("--approval", required=True, type=Path)
    for kind in ("contract", "job"):
        command = commands.add_parser(kind)
        command.add_argument("--approval", required=True, type=Path)
        command.add_argument("--request", required=True)
        if kind == "job":
            command.add_argument("--request-uid", required=True)
            command.add_argument("--image", required=True)
            command.add_argument("--state-claim", required=True)
            command.add_argument("--local-image", action="store_true")
    opts = parser.parse_args()
    try:
        if opts.kind == "observe-sql":
            print(state_query(opts.schema, opts.table))
            return
        plan = Approval.read(opts.approval)
        if opts.kind == "guard":
            result = source_guard(plan)
        elif opts.kind == "contract":
            result = retirement_contract(opts.request, plan)
        else:
            result = job_resources(
                plan,
                opts.request,
                opts.image,
                opts.state_claim,
                request_uid=opts.request_uid,
                local_image=opts.local_image,
            )
    except (OSError, TypeError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
