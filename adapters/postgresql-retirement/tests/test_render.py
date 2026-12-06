import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hyops_postgresql_retirement import (
    Approval,
    KubernetesPostgres,
    Resource,
    state_query,
)
from render import job_resources, source_guard

from hyops.controller.binding import record_names


class RetirementJobTests(unittest.TestCase):
    def setUp(self):
        self.uid = "10000000-0000-0000-0000-000000000004"
        self.plan = Approval(
            "targets",
            "requests",
            "records",
            Resource("old", "10000000-0000-0000-0000-000000000001"),
            Resource("new", "10000000-0000-0000-0000-000000000002"),
            Resource("consumer", "10000000-0000-0000-0000-000000000003"),
            "data",
            "reader",
            "public",
            "entries",
            "100",
            "101",
            "sha256:" + "a" * 64,
            "workload",
            (),
        )

    def test_job_uses_approved_permissions_and_persistent_storage(self):
        items = job_resources(
            self.plan,
            "move",
            "executor:local",
            "evidence",
            request_uid=self.uid,
            local_image=True,
        )["items"]
        target_role = next(
            obj
            for obj in items
            if obj["kind"] == "Role" and obj["metadata"]["namespace"] == "targets"
        )
        deletes = [rule for rule in target_role["rules"] if "delete" in rule["verbs"]]
        self.assertEqual(
            deletes,
            [
                {
                    "resources": ["statefulsets"],
                    "apiGroups": ["apps"],
                    "verbs": ["delete"],
                    "resourceNames": ["old"],
                }
            ],
        )
        guard = source_guard(self.plan)
        self.assertEqual(guard["data"], self.plan.guard_data())
        self.assertIn(
            {
                "resources": ["configmaps"],
                "apiGroups": [""],
                "verbs": ["get", "patch"],
                "resourceNames": [guard["metadata"]["name"]],
            },
            target_role["rules"],
        )
        requests = next(
            obj
            for obj in items
            if obj["kind"] == "Role" and obj["metadata"]["namespace"] == "requests"
        )
        self.assertEqual(requests["rules"][0]["resourceNames"], ["move"])
        keys = record_names(self.uid)
        reads_and_patches = {
            (item["metadata"]["namespace"], verb): {
                name
                for rule in item["rules"]
                if rule["resources"] == ["configmaps"] and verb in rule["verbs"]
                for name in rule.get("resourceNames", ["*"])
            }
            for item in items
            if item["kind"] == "Role"
            for verb in ("get", "patch")
        }
        self.assertEqual(reads_and_patches["records", "get"], set(keys))
        self.assertEqual(reads_and_patches["records", "patch"], {keys.binding})
        self.assertEqual(reads_and_patches["requests", "get"], {keys.terminal})
        self.assertEqual(reads_and_patches["requests", "patch"], set())
        self.assertNotIn("continuitycontracts/status", str(items))
        config, job = items[-2:]
        self.assertTrue(config["immutable"])
        spec = job["spec"]
        self.assertEqual(spec["backoffLimit"], 0)
        pod = spec["template"]["spec"]
        args = pod["containers"][0]["args"]
        self.assertEqual(args[args.index("--request-uid") + 1], self.uid)
        self.assertEqual(pod["restartPolicy"], "Never")
        self.assertNotIn("nodeSelector", pod)
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertTrue(
            pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"]
        )
        self.assertEqual(
            pod["volumes"][1]["persistentVolumeClaim"]["claimName"], "evidence"
        )

    def test_source_claim_reads_are_scoped_to_the_approved_names(self):
        claim = Resource("data.old", "10000000-0000-0000-0000-000000000005")
        for claims in ((), (claim,)):
            with self.subTest(claims=claims):
                plan = replace(self.plan, source_claims=claims)
                job = job_resources(
                    plan,
                    "move",
                    "executor:local",
                    "evidence",
                    request_uid=self.uid,
                    local_image=True,
                )
                rules = [
                    rule
                    for role in job["items"]
                    if role["kind"] == "Role"
                    for rule in role["rules"]
                    if rule["resources"] == ["persistentvolumeclaims"]
                ]
                self.assertEqual(
                    rules,
                    [
                        {
                            "apiGroups": [""],
                            "resources": ["persistentvolumeclaims"],
                            "verbs": ["get"],
                            "resourceNames": [claim.name],
                        }
                    ]
                    if claims
                    else [],
                )
        plan = replace(self.plan, source_claims=(claim,))
        self.assertNotEqual(self.plan.digest, plan.digest)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "approval.json"
            path.write_text(json.dumps(plan.to_document()))
            self.assertEqual(Approval.read(path), plan)
            document = plan.to_document()
            del document["source_claims"]
            path.write_text(json.dumps(document))
            with self.assertRaisesRegex(ValueError, "source_claims"):
                Approval.read(path)
        with self.assertRaisesRegex(ValueError, "claims must have distinct"):
            replace(plan, source_claims=(claim, claim))

    def test_remote_images_require_digest(self):
        with self.assertRaisesRegex(ValueError, "digest-pinned"):
            job_resources(
                self.plan, "move", "executor:latest", "evidence", request_uid=self.uid
            )
        items = job_resources(
            self.plan,
            "move",
            "registry.example/executor@sha256:" + "a" * 64,
            "evidence",
            request_uid=self.uid,
        )["items"]
        pod = items[-1]["spec"]["template"]["spec"]
        self.assertEqual(pod["containers"][0]["imagePullPolicy"], "IfNotPresent")
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64"})

    def test_cleanup_manifest_contains_only_resources_owned_by_one_request(self):
        def identities(uid):
            items = job_resources(
                self.plan,
                "move",
                "executor",
                "evidence",
                request_uid=uid,
                local_image=True,
            )["items"]
            return {
                (item["kind"], item["metadata"]["namespace"], item["metadata"]["name"])
                for item in items
            }

        owned = identities(self.uid)
        names = {name for _, _, name in owned}
        self.assertEqual(len(names), 1)
        self.assertTrue(
            names.isdisjoint((*record_names(self.uid), self.plan.guard_name))
        )
        self.assertEqual(
            {(kind, ns) for kind, ns, _ in owned},
            {
                (kind, ns)
                for kind in ("Role", "RoleBinding")
                for ns in ("targets", "requests", "records")
            }
            | {
                ("Job", "records"),
                ("ServiceAccount", "records"),
                ("ConfigMap", "records"),
            },
        )
        self.assertTrue(
            owned.isdisjoint(identities("10000000-0000-0000-0000-000000000005"))
        )

    def test_approval_requires_and_binds_a_separate_client_login(self):
        self.assertNotEqual(
            self.plan.digest,
            replace(self.plan, client_login="another_client").digest,
        )
        with self.assertRaisesRegex(ValueError, "separate login"):
            replace(self.plan, client_login=self.plan.database_user)

        approval = self.plan.to_document()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "approval.json"
            path.write_text(json.dumps(approval))
            self.assertEqual(Approval.read(path), self.plan)
            with self.assertRaisesRegex(ValueError, "schema version"):
                path.write_text(json.dumps({**approval, "version": 1}))
                Approval.read(path)
            del approval["client_login"]
            with self.assertRaises(TypeError):
                path.write_text(json.dumps(approval))
                Approval.read(path)

    def test_stateful_source_requires_one_replica_and_the_expected_pod_owner(self):
        client = KubernetesPostgres(None, None, self.plan)
        source = self.plan.source
        workload = {
            "metadata": {"uid": source.uid, "resourceVersion": "17", "generation": 2},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 2, "replicas": 1, "readyReplicas": 1},
        }
        owner = {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "name": source.name,
            "uid": source.uid,
            "controller": True,
        }
        for replicas, status_changes, controller, expected in (
            (1, {}, owner, "17"),
            (2, {}, owner, None),
            (1, {"observedGeneration": 1}, owner, None),
            (1, {"replicas": 2}, owner, None),
            (1, {"readyReplicas": 0}, owner, None),
            (1, {}, {**owner, "uid": self.plan.replacement.uid}, None),
        ):
            with self.subTest(replicas=replicas, controller=controller):
                set_value = {
                    **workload,
                    "spec": {"replicas": replicas},
                    "status": {**workload["status"], **status_changes},
                }
                pod = {"metadata": {"ownerReferences": [controller]}}
                with patch.object(
                    client, "request", side_effect=[(200, set_value), (200, pod)]
                ):
                    self.assertEqual(client.statefulset_version(source), expected)

    def test_client_observation_checks_database_without_forcing_connection_target(self):
        client = KubernetesPostgres(None, None, self.plan)
        statement = state_query("public", "entries", database="data", login="workload")
        self.assertIn("WHERE pg_catalog.current_database() = 'data'", statement)
        self.assertIn("AND SESSION_USER = 'workload'", statement)
        with (
            patch.object(client, "sql", return_value="") as query,
            self.assertRaises(ValueError),
        ):
            client.observe("consumer", among_clients=True)
        query.assert_called_once_with("consumer", statement, among_clients=True)
        with self.assertRaises(ValueError):
            state_query("public", "entries", database="data' OR true")
