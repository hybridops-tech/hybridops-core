from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import yaml

from hyops.runtime.module_resolve import resolve_module, resolve_module_execution


REPO_ROOT = Path(__file__).resolve().parents[3]


class ModuleExecutionTest(TestCase):
    def test_operation_prerequisites_are_resolved(self) -> None:
        execution = resolve_module_execution(
            "platform/onprem/postgresql-core",
            REPO_ROOT / "modules",
        )

        self.assertEqual(
            execution["required_collections"],
            ["community.general", "community.postgresql"],
        )
        self.assertEqual(
            execution["required_roles"],
            ["geerlingguy.postgresql"],
        )

    def test_resolve_rejects_invalid_spec_identity(self) -> None:
        ref = "core/local/quickstart"
        payload = yaml.safe_load((REPO_ROOT / "modules" / ref / "spec.yml").read_text())
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / ref / "spec.yml"
            path.parent.mkdir(parents=True)
            for field, invalid in (
                ("api_version", "hybridops/v2"),
                ("kind", "BlueprintSpec"),
                ("module_ref", "core/local/other"),
            ):
                with self.subTest(field=field):
                    path.write_text(yaml.safe_dump({**payload, field: invalid}), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, f"^{field}: expected"):
                        resolve_module(ref, root, None)

    def test_resolve_rejects_falsy_non_mapping_input(self) -> None:
        with TemporaryDirectory() as temp:
            path = Path(temp) / "inputs.yml"
            for value in ("false", "0", "[]"):
                with self.subTest(value=value):
                    path.write_text(value, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "invalid YAML object"):
                        resolve_module("core/local/quickstart", REPO_ROOT / "modules", path)

    def test_transitive_operation_prerequisites_are_declared(self) -> None:
        execution = resolve_module_execution(
            "platform/onprem/rke2-cluster",
            REPO_ROOT / "modules",
        )

        self.assertEqual(
            execution["required_collections"],
            ["rancherfederal.rke2_ansible", "ansible.utils"],
        )
