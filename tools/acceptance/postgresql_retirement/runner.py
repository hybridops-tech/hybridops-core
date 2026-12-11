"""Replay refusal and retirement using a packaged controller and executor."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

from . import fixture as f

ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / "adapters/postgresql-retirement"
WORKLOADS = "hyops-workloads"
RECORDS = "hyops-records"
RETAINED = "retirement-records"
SUBMITTER = "retirement-replay"
IMAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]*@sha256:[0-9a-f]{64}")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, data=None, quiet=False, timeout=45, **kwargs):
    result = subprocess.run(
        args,
        check=False,
        input=data,
        capture_output=True,
        text=True,
        timeout=timeout,
        **kwargs,
    )
    if result.returncode:
        command = str(args[0]) if quiet else " ".join(map(str, args))
        detail = "" if quiet else f": {result.stderr.strip()}"
        raise RuntimeError(f"{command} failed ({result.returncode}){detail}")
    return result.stdout.strip()


def read_bundle(bundle, revision):
    images = json.loads((bundle / "images.json").read_text())
    require(images["revision"] == revision, "bundle revision does not match checkout")
    require(images["platform"] == "linux/amd64", "expected a Linux amd64 bundle")
    for key in ("worker", "postgresql_executor"):
        require(IMAGE.fullmatch(images[key]), f"{key} image is not digest-pinned")
    require((bundle / "install.yaml").is_file(), "bundle install.yaml is missing")
    return images


def kind_image():
    lock = (ROOT / "tools/setup/requirements/toolchain.lock").read_text()
    image = re.search(r"^KIND_NODE_IMAGE=(\S+)$", lock, flags=re.MULTILINE)
    require(image and IMAGE.fullmatch(image[1]), "kind node image is not digest-pinned")
    return image[1]


def wait_for(check, description, timeout=120):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        result = check()
        if result:
            return result
        sleep(1)
    raise RuntimeError(f"timed out waiting for {description}")


class Cluster:
    def __init__(self, directory):
        self.name = f"hyops-retirement-{uuid4().hex[:16]}"
        self.context = f"kind-{self.name}"
        self.config = directory / "kubeconfig"
        self.ca = None

    def kube(self, *args, **kwargs):
        return run(
            "kubectl",
            "--kubeconfig",
            self.config,
            "--context",
            self.context,
            "--request-timeout=30s",
            *args,
            **kwargs,
        )

    def helm(self, *args):
        return run(
            "helm",
            "--kubeconfig",
            self.config,
            "--kube-context",
            self.context,
            "--namespace",
            RECORDS,
            *args,
            timeout=200,
        )

    def _ca(self, config, **kwargs):
        return run(
            "kubectl",
            "--kubeconfig",
            config,
            "--context",
            self.context,
            "config",
            "view",
            "--minify",
            "--raw",
            "-o",
            "jsonpath={.clusters[0].cluster.certificate-authority-data}",
            **kwargs,
        )

    def create(self):
        image = kind_image()
        require(
            self.name not in run("kind", "get", "clusters").splitlines(),
            "disposable cluster name already exists",
        )
        print(f"Creating {self.name}", flush=True)
        run(
            "kind",
            "create",
            "cluster",
            "--name",
            self.name,
            "--image",
            image,
            "--kubeconfig",
            self.config,
            "--wait",
            "120s",
            timeout=420,
        )
        self.ca = self._ca(self.config)
        require(self.ca, "disposable cluster certificate is missing")

    def close(self):
        if self.name not in run("kind", "get", "clusters").splitlines():
            return
        require(self.ca, f"cannot confirm ownership of {self.name}; not deleting")
        config = run("kind", "get", "kubeconfig", "--name", self.name)
        require(
            self._ca("/dev/stdin", data=config) == self.ca,
            f"cluster identity changed for {self.name}; not deleting",
        )
        run(
            "kind",
            "delete",
            "cluster",
            "--name",
            self.name,
            "--kubeconfig",
            self.config,
            timeout=120,
        )

    def get(self, namespace, resource, *, optional=False):
        flags = ("--ignore-not-found",) if optional else ()
        raw = self.kube("-n", namespace, "get", resource, "-o", "json", *flags)
        return json.loads(raw) if raw else None

    def connect_registry(self, container, images):
        require(
            self.ca and re.fullmatch(r"[0-9a-f]{64}", container),
            "expected a disposable registry container ID",
        )
        address = run("docker", "port", container, "5000/tcp")
        port = re.fullmatch(r"127\.0\.0\.1:([0-9]+)", address)
        require(port, "test registry must publish only to loopback")
        endpoint = f"localhost:{port[1]}"
        require(
            all(
                images[key].startswith(endpoint + "/")
                for key in ("worker", "postgresql_executor")
            ),
            "bundle does not match the test registry port",
        )
        (node,) = run("kind", "get", "nodes", "--name", self.name).splitlines()
        run("docker", "network", "connect", "kind", container)
        host = IPv4Address(
            run(
                "docker",
                "inspect",
                "--format",
                '{{(index .NetworkSettings.Networks "kind").IPAddress}}',
                container,
            )
        )
        config = f"/etc/containerd/certs.d/{endpoint}"
        run("docker", "exec", node, "mkdir", "-p", config)
        run(
            "docker",
            "exec",
            "-i",
            node,
            "tee",
            f"{config}/hosts.toml",
            data=f'[host."http://{host}:5000"]\n  capabilities = ["pull", "resolve"]\n',
        )

    def put(self, document, *args, quiet=False):
        return self.kube(
            "create", "-f", "-", *args, data=json.dumps(document), quiet=quiet
        )

    def sql(self, target, statement):
        admin = target != f.CLIENT
        pod = f"{target}-0" if admin else target
        connection = ("-h", "/var/run/postgresql", "-U", "postgres", "-d", f.DATABASE)
        return self.kube(
            "-n",
            f.NAMESPACE,
            "exec",
            "-i",
            pod,
            "--",
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            *(connection if admin else ()),
            "--file=-",
            data=statement,
            quiet=True,
        )


def render(*args):
    return run(
        sys.executable,
        ADAPTER / "render.py",
        *args,
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )


def save(path, document):
    path.write_text(json.dumps(document, indent=2) + "\n")


def identity(item):
    return {key: item["metadata"][key] for key in ("name", "uid")}


def verified_record(raw, digest, revision):
    require(
        f"sha256:{hashlib.sha256(raw.encode()).hexdigest()}" == digest,
        "run record digest mismatch",
    )
    record = json.loads(raw)
    require(
        re.fullmatch(
            rf"{re.escape(revision)}\+context\.[0-9a-f]{{64}}",
            record["controller"]["revision"],
        ),
        "run record was not produced by the bundle revision",
    )
    return record


def run_request(cluster, approval, name, images, expected_phase, output):
    request = json.loads(render("contract", "--approval", approval, "--request", name))
    group = request["apiVersion"].split("/")[0]
    ref = f"continuitycontracts.{group}/{name}"
    submitted = json.loads(
        cluster.put(
            request,
            "--as",
            f"system:serviceaccount:{WORKLOADS}:{SUBMITTER}",
            "-o",
            "json",
        )
    )
    cluster.kube(
        "-n",
        WORKLOADS,
        "wait",
        "--for=condition=ContractValid",
        "--timeout=90s",
        ref,
        timeout=100,
    )
    job = json.loads(
        render(
            "job",
            "--approval",
            approval,
            "--request",
            name,
            "--request-uid",
            submitted["metadata"]["uid"],
            "--image",
            images["postgresql_executor"],
            "--state-claim",
            RETAINED,
        )
    )
    cluster.put(job)
    (job_name,) = (
        item["metadata"]["name"] for item in job["items"] if item["kind"] == "Job"
    )

    def terminal_status():
        status = cluster.get(WORKLOADS, ref).get("status", {})
        return status if status.get("phase") in {"Succeeded", "Failed"} else None

    status = wait_for(terminal_status, f"{name} terminal status", timeout=330)
    witness = status["terminalEvidenceRef"]
    config = cluster.get(WORKLOADS, f"configmap/{witness['name']}")
    record = verified_record(
        config["data"]["terminal.json"], witness["digest"], images["revision"]
    )

    def job_finished():
        status = cluster.get(RECORDS, f"job/{job_name}").get("status", {})
        return any(
            c["status"] == "True" and c["type"] in {"Complete", "Failed"}
            for c in status.get("conditions", [])
        )

    wait_for(job_finished, f"{job_name} exit", timeout=60)
    log = json.loads(cluster.kube("-n", RECORDS, "logs", f"job/{job_name}"))
    save(
        output / f"{name}.json",
        {"status": status, "run": record, "executor": log},
    )
    require(
        status["phase"] == expected_phase,
        f"{name}: expected {expected_phase}, see run record",
    )
    return log


def install_worker(cluster, bundle, chart):
    if chart is None:
        cluster.kube("apply", "--server-side", "-f", bundle / "install.yaml")
    else:
        cluster.helm(
            "install",
            "hyops",
            chart,
            "--create-namespace",
            "--wait",
            "--timeout",
            "180s",
        )


def verify_chart_lifecycle(cluster, chart, revision):
    crd = "crd/continuitycontracts.continuity.hyopsproject.github.io"

    def snapshot():
        objects = [
            cluster.get(RECORDS, f"namespace/{namespace}")
            for namespace in (WORKLOADS, RECORDS)
        ]
        objects.append(cluster.get(RECORDS, crd))
        claim = cluster.get(RECORDS, f"pvc/{RETAINED}")
        require(claim["status"]["phase"] == "Bound", "record claim is not bound")
        objects.extend(
            (claim, cluster.get(RECORDS, f"pv/{claim['spec']['volumeName']}"))
        )
        digests = {}
        for name in ("old-route", "retire-source"):
            contract = cluster.get(WORKLOADS, f"continuitycontract/{name}")
            witness = contract["status"]["terminalEvidenceRef"]
            record = cluster.get(WORKLOADS, f"configmap/{witness['name']}")
            verified_record(
                record["data"]["terminal.json"], witness["digest"], revision
            )
            digests[name] = witness["digest"]
            objects.extend((contract, record))
        return {"resources": [identity(item) for item in objects], "records": digests}

    retained = snapshot()
    upgrade = ("upgrade", "hyops", chart, "--wait", "--timeout", "180s")
    history = cluster.helm("history", "hyops", "-o", "json")
    field = "/spec/versions/0/schema/openAPIV3Schema/properties/helmReplayProbe"
    cluster.kube(
        "patch",
        crd,
        "--type=json",
        "-p",
        json.dumps([{"op": "add", "path": field, "value": {"type": "string"}}]),
    )
    try:
        cluster.helm(*upgrade)
    except RuntimeError as exc:
        require("Installed ContinuityContract CRD does not match" in str(exc), str(exc))
    else:
        raise RuntimeError("Helm upgraded against a different CRD schema")
    require(
        cluster.helm("history", "hyops", "-o", "json") == history
        and snapshot() == retained,
        "refused Helm upgrade changed the release or retained state",
    )
    cluster.kube(
        "patch", crd, "--type=json", "-p", json.dumps([{"op": "remove", "path": field}])
    )
    cluster.helm(*upgrade)
    require(snapshot() == retained, "Helm upgrade replaced retained objects")
    cluster.helm("uninstall", "hyops", "--wait", "--timeout", "180s")
    require(
        cluster.get(RECORDS, "deployment/hyops-controller", optional=True) is None
        and snapshot() == retained,
        "Helm uninstall did not remove the controller while retaining state",
    )
    install_worker(cluster, None, chart)
    require(snapshot() == retained, "Helm reinstall replaced retained objects")
    print(
        "Helm refused schema drift; upgrade, uninstall and reinstall preserved retained state",
        flush=True,
    )
    return retained


def replay(cluster, bundle, images, scratch, output, chart=None):
    install_worker(cluster, bundle, chart)
    cluster.kube(
        "-n",
        RECORDS,
        "rollout",
        "status",
        "deployment/hyops-controller",
        "--timeout=120s",
        timeout=130,
    )
    worker = cluster.get(RECORDS, "deployment/hyops-controller")
    containers = worker["spec"]["template"]["spec"]["containers"]
    require(
        any(
            c["name"] == "controller" and c["image"] == images["worker"]
            for c in containers
        ),
        "installed worker image does not match bundle",
    )

    resources, seed = f.workload()
    resources.extend(
        (
            f.resource("PersistentVolumeClaim", RETAINED, RECORDS, spec=f.claim_spec()),
            f.resource("ServiceAccount", SUBMITTER, WORKLOADS),
            f.resource(
                "RoleBinding",
                SUBMITTER,
                WORKLOADS,
                api="rbac.authorization.k8s.io/v1",
                subjects=[
                    {
                        "kind": "ServiceAccount",
                        "name": SUBMITTER,
                        "namespace": WORKLOADS,
                    }
                ],
                roleRef={
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "Role",
                    "name": "hyops-submitter",
                },
            ),
        )
    )
    cluster.put({"apiVersion": "v1", "kind": "List", "items": resources}, quiet=True)
    for target in (f.SOURCE, f.REPLACEMENT):
        cluster.kube(
            "-n",
            f.NAMESPACE,
            "rollout",
            "status",
            f"statefulset/{target}",
            "--timeout=120s",
            timeout=130,
        )
        cluster.sql(target, seed)
    cluster.kube(
        "-n",
        f.NAMESPACE,
        "wait",
        "--for=condition=Ready",
        f"pod/{f.CLIENT}",
        "--timeout=90s",
        timeout=100,
    )

    query = render("observe-sql", "--schema", f.SCHEMA, "--table", f.TABLE)

    def observe(target):
        return json.loads(cluster.sql(target, query))

    def client_at(expected):
        try:
            return observe(f.CLIENT) == expected
        except RuntimeError:
            return False

    source, replacement = observe(f.SOURCE), observe(f.REPLACEMENT)
    require(
        source[0] != replacement[0] and source[1] == replacement[1],
        "fixture needs distinct databases with matching table state",
    )
    wait_for(lambda: client_at(source), "client on source")
    source_ref = f"statefulset/{f.SOURCE}"
    claim_ref = f"pvc/{f.SOURCE_CLAIM}"
    source_id = identity(cluster.get(f.NAMESPACE, source_ref))
    source_claim = identity(cluster.get(f.NAMESPACE, claim_ref))
    version = json.loads((ADAPTER / "approval.example.json").read_text())["version"]
    approval = scratch / "approval.json"
    save(
        approval,
        {
            "version": version,
            "namespace": f.NAMESPACE,
            "contract_namespace": WORKLOADS,
            "record_namespace": RECORDS,
            "source": source_id,
            "source_claims": [source_claim],
            "replacement": identity(
                cluster.get(f.NAMESPACE, f"statefulset/{f.REPLACEMENT}")
            ),
            "client": identity(cluster.get(f.NAMESPACE, f"pod/{f.CLIENT}")),
            "database": f.DATABASE,
            "database_user": f.AUDITOR,
            "client_login": f.READER,
            "schema": f.SCHEMA,
            "table": f.TABLE,
            "source_database_id": source[0],
            "replacement_database_id": replacement[0],
            "state_digest": source[1],
        },
    )
    cluster.put(json.loads(render("guard", "--approval", approval)))
    refused = run_request(cluster, approval, "old-route", images, "Failed", output)
    require(
        refused["authority"] == "client_not_on_replacement"
        and refused["retirement"] == "not_attempted",
        "old route was not refused as expected",
    )
    require(
        identity(cluster.get(f.NAMESPACE, source_ref)) == source_id
        and client_at(source),
        "refused retirement changed the source",
    )
    print("Old route refused; source remains reachable", flush=True)

    cluster.kube(
        "-n",
        f.NAMESPACE,
        "patch",
        f"service/{f.SERVICE}",
        "--type=merge",
        "-p",
        json.dumps({"spec": {"selector": f.selector(f.REPLACEMENT)}}),
    )
    wait_for(lambda: client_at(replacement), "client on replacement")
    cluster.sql(f.SOURCE, f"ALTER ROLE {f.READER} NOLOGIN;")
    retired = run_request(
        cluster, approval, "retire-source", images, "Succeeded", output
    )
    require(
        retired["retirement"] == "confirmed"
        and retired["authority"] == "eligible"
        and retired["artifact"],
        "executor did not confirm retirement",
    )
    wait_for(
        lambda: all(
            cluster.get(f.NAMESPACE, ref, optional=True) is None
            for ref in (source_ref, f"pod/{f.SOURCE}-0")
        ),
        "source compute removal",
    )
    claim = cluster.get(f.NAMESPACE, claim_ref)
    require(
        identity(claim) == source_claim
        and claim["status"]["phase"] == "Bound"
        and "deletionTimestamp" not in claim["metadata"],
        "source claim was not retained",
    )
    require(
        client_at(replacement),
        "replacement did not serve the approved state after retirement",
    )
    print(
        "Source retired; claim retained and replacement serves matching state",
        flush=True,
    )
    result = {
        "bundle": images,
        "source_removed": source_id,
        "claim_retained": source_claim,
        "client_state": replacement,
    }
    if chart is not None:
        result["helm_retained"] = verify_chart_lifecycle(
            cluster, chart, images["revision"]
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument(
        "--chart", type=Path, help="replay using the packaged Helm chart"
    )
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--registry-container", help="disposable loopback registry for CI"
    )
    opts = parser.parse_args()
    try:
        revision = run("git", "rev-parse", "--verify", "HEAD", cwd=ROOT)
        images = read_bundle(opts.bundle, revision)
        run(
            "git",
            "diff",
            "--quiet",
            "HEAD",
            "--",
            "adapters/postgresql-retirement",
            "hyops",
            cwd=ROOT,
        )
        opts.output.mkdir(mode=0o700)
        with TemporaryDirectory(prefix="hyops-retirement-") as directory:
            scratch = Path(directory)
            cluster = Cluster(scratch)
            try:
                cluster.create()
                if opts.registry_container:
                    cluster.connect_registry(opts.registry_container, images)
                result = replay(
                    cluster, opts.bundle, images, scratch, opts.output, opts.chart
                )
            finally:
                cluster.close()
            save(
                opts.output / "result.json", {**result, "cluster_removed": cluster.name}
            )
    except (
        KeyboardInterrupt,
        KeyError,
        OSError,
        RuntimeError,
        subprocess.TimeoutExpired,
        ValueError,
    ) as exc:
        parser.exit(1, f"ERR: {exc or 'interrupted'}\n")


if __name__ == "__main__":
    main()
