from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import yaml

from hyops.runtime.module_resolve import resolve_module, resolve_module_execution, validate_static_module_inputs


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

    def test_resolution_requires_an_input_schema(self) -> None:
        ref = "core/local/quickstart"
        payload = yaml.safe_load((REPO_ROOT / "modules" / ref / "spec.yml").read_text())
        del payload["inputs"]["schema"]
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / ref / "spec.yml"
            path.parent.mkdir(parents=True)
            path.write_text(yaml.safe_dump(payload), encoding="utf-8")
            for resolve in (resolve_module_execution, lambda ref, root: resolve_module(ref, root, None)):
                with self.assertRaisesRegex(ValueError, r"spec\.inputs\.schema is required"):
                    resolve(ref, root)

    def test_resolve_rejects_falsy_non_mapping_input(self) -> None:
        with TemporaryDirectory() as temp:
            path = Path(temp) / "inputs.yml"
            for value in ("false", "0", "[]"):
                with self.subTest(value=value):
                    path.write_text(value, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "invalid YAML object"):
                        resolve_module("core/local/quickstart", REPO_ROOT / "modules", path)

    def test_invalid_environment_override_blocks_before_state_resolution(self) -> None:
        with (
            patch.dict("os.environ", {"HYOPS_INPUT_OPERATION_ID": "false"}, clear=True),
            patch("hyops.runtime.module_resolve._resolve_dependencies") as read_state,
        ):
            with self.assertRaisesRegex(ValueError, r"inputs\.operation_id must be string"):
                resolve_module("core/local/quickstart", REPO_ROOT / "modules", None)
        read_state.assert_not_called()

    def test_operator_can_select_a_declared_preset(self) -> None:
        spec = {
            "module_ref": "core/test/presets",
            "inputs": {"defaults": {"count": 1}, "presets": {"large": {"count": 2}}, "schema": {}},
        }
        validate_static_module_inputs(spec, {"preset_ref": "large"})
        with self.assertRaisesRegex(ValueError, "unknown inputs.preset_ref"):
            validate_static_module_inputs(spec, {"preset_ref": "absent"})

    def test_required_input_is_checked_after_dependency_imports(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            ref = "core/test/input-schema"
            path = root / ref / "spec.yml"
            path.parent.mkdir(parents=True)
            path.write_text(
                yaml.safe_dump(
                    {
                        "api_version": "hybridops/v1",
                        "kind": "ModuleSpec",
                        "module_ref": ref,
                        "requirements": {"credentials": []},
                        "execution": {
                            "driver": "local/artifact",
                            "profile": "local@v1.0",
                            "pack_ref": {"id": "core/00-quickstart@v1.0"},
                        },
                        "inputs": {"schema": {"fields": {"count": "integer"}, "required": ["count"]}},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "missing required inputs: count"):
                resolve_module(ref, root, None)
            with patch(
                "hyops.runtime.module_resolve._resolve_dependencies",
                return_value=({"count": 2}, [], []),
            ):
                self.assertEqual(resolve_module(ref, root, None).inputs, {"count": 2})
            with patch(
                "hyops.runtime.module_resolve._resolve_dependencies",
                return_value=({"count": True}, [], []),
            ):
                with self.assertRaisesRegex(ValueError, r"inputs\.count must be integer"):
                    resolve_module(ref, root, None)

    def test_transitive_operation_prerequisites_are_declared(self) -> None:
        execution = resolve_module_execution(
            "platform/onprem/rke2-cluster",
            REPO_ROOT / "modules",
        )

        self.assertEqual(
            execution["required_collections"],
            ["rancherfederal.rke2_ansible", "ansible.utils"],
        )
