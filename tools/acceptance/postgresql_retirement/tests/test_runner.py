import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.acceptance.postgresql_retirement import fixture, runner


class BundleTest(unittest.TestCase):
    def test_revision_and_digests_must_match(self):
        revision = "a" * 40
        digest = "sha256:" + "b" * 64
        images = {
            "revision": revision,
            "platform": "linux/amd64",
            "worker": f"registry.example/hyops/worker@{digest}",
            "postgresql_executor": f"registry.example/hyops/executor@{digest}",
        }
        with TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "install.yaml").touch()
            runner.save(bundle / "images.json", images)
            self.assertEqual(runner.read_bundle(bundle, revision), images)
            with self.assertRaisesRegex(RuntimeError, "revision does not match"):
                runner.read_bundle(bundle, "c" * 40)
            for key in ("worker", "postgresql_executor"):
                runner.save(
                    bundle / "images.json",
                    {**images, key: f"registry.example/{key}:latest"},
                )
                with (
                    self.subTest(key=key),
                    self.assertRaisesRegex(RuntimeError, "not digest-pinned"),
                ):
                    runner.read_bundle(bundle, revision)


class ClusterTest(unittest.TestCase):
    def setUp(self):
        self.cluster = runner.Cluster(Path("/disposable"))

    @patch.object(runner, "run")
    def test_kubectl_uses_only_disposable_context(self, invoke):
        self.cluster.kube("get", "pods")
        invoke.assert_called_once_with(
            "kubectl",
            "--kubeconfig",
            self.cluster.config,
            "--context",
            self.cluster.context,
            "--request-timeout=30s",
            "get",
            "pods",
        )

    @patch.object(runner, "run")
    def test_cleanup_requires_matching_cluster_identity(self, invoke):
        self.cluster.ca = "expected-ca"
        invoke.side_effect = (self.cluster.name, "kubeconfig", "different-ca")
        with self.assertRaisesRegex(RuntimeError, "cluster identity changed"):
            self.cluster.close()
        self.assertEqual(invoke.call_count, 3)
        self.assertNotIn("delete", [call.args[1] for call in invoke.call_args_list])

    @patch.object(runner, "run")
    def test_cleanup_does_not_delete_unowned_cluster(self, invoke):
        invoke.return_value = self.cluster.name
        with self.assertRaisesRegex(RuntimeError, "cannot confirm ownership"):
            self.cluster.close()
        invoke.assert_called_once_with("kind", "get", "clusters")

    @patch.object(runner, "run")
    def test_cleanup_removes_only_owned_name(self, invoke):
        self.cluster.ca = "expected-ca"
        invoke.side_effect = (
            f"other\n{self.cluster.name}",
            "kubeconfig",
            "expected-ca",
            "",
        )
        self.cluster.close()
        invoke.assert_called_with(
            "kind",
            "delete",
            "cluster",
            "--name",
            self.cluster.name,
            "--kubeconfig",
            self.cluster.config,
            timeout=120,
        )

    @patch.object(runner, "run")
    def test_kind_registry_requires_matching_loopback_port(self, invoke):
        self.cluster.ca = "expected-ca"
        invoke.return_value = "127.0.0.1:40001"
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            self.cluster.connect_registry(
                "a" * 64,
                {
                    "worker": "localhost:40001/worker",
                    "postgresql_executor": "registry.example/executor",
                },
            )
        invoke.assert_called_once_with("docker", "port", "a" * 64, "5000/tcp")

    @patch.object(runner, "run")
    def test_kind_registry_is_configured_on_the_new_node(self, invoke):
        self.cluster.ca = "expected-ca"
        ref = "localhost:40001/hyops"
        node = f"{self.cluster.name}-control-plane"
        invoke.side_effect = ("127.0.0.1:40001", node, "", "172.18.0.3", "", "")
        self.cluster.connect_registry(
            "a" * 64,
            {
                "worker": f"{ref}/worker",
                "postgresql_executor": f"{ref}/executor",
            },
        )
        invoke.assert_called_with(
            "docker",
            "exec",
            "-i",
            node,
            "tee",
            "/etc/containerd/certs.d/localhost:40001/hosts.toml",
            data='[host."http://172.18.0.3:5000"]\n  capabilities = ["pull", "resolve"]\n',
        )


class RecordTest(unittest.TestCase):
    def test_checks_payload_integrity_and_packaged_revision(self):
        revision = "a" * 40
        record = {"controller": {"revision": revision + "+context." + "b" * 64}}
        raw = json.dumps(record)
        digest = f"sha256:{hashlib.sha256(raw.encode()).hexdigest()}"
        self.assertEqual(runner.verified_record(raw, digest, revision), record)
        with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
            runner.verified_record(raw + "\n", digest, revision)
        with self.assertRaisesRegex(RuntimeError, "bundle revision"):
            runner.verified_record(raw, digest, "c" * 40)


class WorkloadTest(unittest.TestCase):
    def test_fixture_is_disposable_and_does_not_embed_approval(self):
        resources, seed = fixture.workload()
        another, _ = fixture.workload()
        self.assertNotEqual(resources, another)
        self.assertNotIn('"uid"', json.dumps(resources))
        self.assertNotIn("sha256:", seed)
        for resource in resources:
            if resource["kind"] != "Namespace":
                self.assertEqual(resource["metadata"]["namespace"], fixture.NAMESPACE)
