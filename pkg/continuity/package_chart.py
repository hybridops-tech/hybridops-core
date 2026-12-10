"""Package the published install manifest as a Helm chart."""

import argparse
import json
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = Path(__file__).with_name("chart")
CRD = "continuitycontracts.continuity.hyopsproject.github.io"
NAMESPACES = {"hyops-records", "hyops-workloads"}


def stage(bundle: Path, chart: Path) -> None:
    images = json.loads((bundle / "images.json").read_text())
    with (bundle / "install.yaml").open() as manifest:
        resources = list(yaml.safe_load_all(manifest))
    crds = [item for item in resources if item["kind"] == "CustomResourceDefinition"]
    namespaces = [item for item in resources if item["kind"] == "Namespace"]
    deployments = [item for item in resources if item["kind"] == "Deployment"]
    if (
        [item["metadata"]["name"] for item in crds] != [CRD]
        or sorted(item["metadata"]["name"] for item in namespaces) != sorted(NAMESPACES)
        or len(deployments) != 1
        or not all(
            item["kind"]
            in {
                "Namespace",
                "CustomResourceDefinition",
                "Deployment",
                "Role",
                "RoleBinding",
                "ServiceAccount",
            }
            for item in resources
        )
    ):
        raise ValueError("unexpected objects in the controller install manifest")
    (deployment,) = deployments
    containers = deployment["spec"]["template"]["spec"]["containers"]
    if [item["image"] for item in containers] != [images["worker"]]:
        raise ValueError("controller image does not match the bundle")

    shutil.copytree(CHART, chart)
    for name in ("LICENSE", "NOTICE"):
        shutil.copyfile(ROOT / name, chart / name)
    (chart / "crds").mkdir()
    (chart / "crds/continuitycontracts.yaml").write_text(yaml.safe_dump(crds[0]))
    metadata = yaml.safe_load((chart / "Chart.yaml").read_text())
    metadata["annotations"] = {"org.opencontainers.image.revision": images["revision"]}
    (chart / "Chart.yaml").write_text(yaml.safe_dump(metadata))

    managed = []
    for item in resources:
        if item["kind"] == "CustomResourceDefinition":
            continue
        if item["kind"] == "Namespace":
            namespace = item["metadata"]
            if namespace["name"] == "hyops-records":
                continue  # Helm creates the release namespace outside the chart.
            namespace.setdefault("annotations", {})["helm.sh/resource-policy"] = "keep"
        managed.append(item)
    (chart / "controller.yaml").write_text(yaml.safe_dump_all(managed))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("version")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if (args.output / f"hyops-{args.version}.tgz").exists():
        parser.error("chart archive already exists")
    with TemporaryDirectory(prefix="hyops-chart-") as directory:
        chart = Path(directory) / "hyops"
        stage(args.bundle, chart)
        subprocess.run(
            ["helm", "lint", chart, "--namespace", "hyops-records"], check=True
        )
        subprocess.run(
            [
                "helm",
                "package",
                chart,
                "--version",
                args.version,
                "--app-version",
                args.version,
                "--destination",
                args.output,
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
