import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import yaml

from hyops.blueprint.contracts import resolved_step_inputs_file, step_state_ref
from hyops.blueprint.schema import load_blueprint, validate_blueprint
from hyops.runtime.module_resolve import resolve_module
from hyops.validators.builtin.register import register_all
from hyops.validators.registry import _REGISTRY


class BlueprintStepContractTest(TestCase):
    def spec(self, **step_fields):
        return {
            "api_version": "hybridops/v1",
            "kind": "BlueprintSpec",
            "blueprint_ref": "test/step-contract@v1",
            "steps": [{
                "id": "shared_control_host",
                "module_ref": "org/hetzner/shared-control-host",
                **step_fields,
            }],
        }

    def test_rejects_misplaced_input_and_names_the_step(self):
        spec = self.spec(inputs={}, firewall_name="example-firewall")
        with self.assertRaisesRegex(
            ValueError,
            r"steps\[1\].*shared_control_host.*unknown keys: firewall_name",
        ):
            validate_blueprint(spec, Path("blueprint.yml"))

    def test_rejects_unsupported_api_version(self):
        spec = self.spec()
        spec["api_version"] = "hybrops/v1"

        with self.assertRaisesRegex(
            ValueError,
            r"api_version must be one of: hybridops/v1",
        ):
            validate_blueprint(spec, Path("blueprint.yml"))

    def test_published_schema_requires_supported_api_version(self):
        schema_path = (
            Path(__file__).resolve().parents[3]
            / "modules"
            / "_shared"
            / "contracts"
            / "blueprint-spec.schema.json"
        )
        schema = json.loads(schema_path.read_text(encoding="utf-8"))

        self.assertEqual(
            schema["properties"]["api_version"]["const"],
            "hybridops/v1",
        )

    def test_reports_all_unknown_keys_in_stable_order(self):
        spec = self.spec(z_option=True, a_option=False, inputs={})
        with self.assertRaisesRegex(
            ValueError,
            r"steps\[1\].*shared_control_host.*unknown keys: a_option, z_option",
        ):
            validate_blueprint(spec, Path("blueprint.yml"))

    def test_rejects_unknown_dependency_and_dependency_cycle(self):
        spec = self.spec(requires=["second"])
        with self.assertRaisesRegex(ValueError, "requires unknown step 'second'"):
            validate_blueprint(spec, Path("blueprint.yml"))

        spec["steps"].append({
            "id": "second",
            "module_ref": "core/local/quickstart",
            "requires": ["shared_control_host"],
        })
        with self.assertRaisesRegex(ValueError, "blueprint dependency cycle detected"):
            validate_blueprint(spec, Path("blueprint.yml"))

    def test_preserves_module_specific_inputs_and_supported_step_fields(self):
        inputs = {"firewall_name": "example-firewall", "custom": {"option": 3}}
        spec = self.spec(
            inputs=inputs,
            inputs_file="host-inputs.yml",
            execution_profile="default",
            state_instance="control_host",
            action="validate",
            phase="operations",
            requires=[],
            with_deps=True,
            skip_if_state_ok=True,
            verify_state_on_skip=True,
            retain_on_destroy=False,
            destroy_gate=False,
            destroy_subsumed_by=None,
            optional=True,
            presentation={"label": "Control host"},
            contracts={"addressing_mode": "static"},
        )
        step = validate_blueprint(spec, Path("blueprint.yml"))["steps"][0]
        self.assertEqual(step["inputs"], inputs)
        self.assertEqual(step["inputs_file"], "host-inputs.yml")
        self.assertEqual(step["presentation"], {"label": "Control host"})
        self.assertTrue(step["optional"])
        self.assertTrue(step["verify_state_on_skip"])

    def test_shipped_control_host_retains_firewall_inputs(self):
        root = Path(__file__).resolve().parents[3]
        path = root / "blueprints/networking/edge-control-plane@v1/blueprint.yml"
        validated = validate_blueprint(load_blueprint(path), path)
        step = next(s for s in validated["steps"] if s["id"] == "shared_control_host")
        inputs = step["inputs"]
        self.assertEqual(inputs.get("firewall_name"), "CHANGE_ME_CONTROL_FIREWALL_NAME")
        self.assertEqual(inputs.get("ssh_source_cidrs"), ["CHANGE_ME_OPERATOR_CIDR"])
        self.assertEqual(inputs.get("firewall_extra_tcp_ports"), [80, 443])

    def test_shipped_containerlab_inputs_resolve_with_declared_schemas(self):
        root = Path(__file__).resolve().parents[3]
        read_text = Path.read_text

        def read_fixture(path, *args, **kwargs):
            if path == Path("/etc/os-release"):
                return "ID=ubuntu\nVERSION_ID=24.04\n"
            return read_text(path, *args, **kwargs)

        with (
            patch.dict(os.environ, {"USER": "opsadmin"}, clear=True),
            patch.dict(_REGISTRY, clear=True),
            patch.object(Path, "read_text", read_fixture),
        ):
            register_all()
            for scope in ("linux", "gcp"):
                with self.subTest(scope=scope), tempfile.TemporaryDirectory() as tmp:
                    paths = SimpleNamespace(work_dir=Path(tmp) / "work", state_dir=Path(tmp) / "state")
                    path = root / f"blueprints/{scope}/containerlab@v1/blueprint.yml"
                    bp = validate_blueprint(load_blueprint(path), path)
                    by_id = {step["id"]: step for step in bp["steps"]}
                    assumed: set[str] = set()
                    checked: set[str] = set()
                    for step_id in bp["order"]:
                        step = by_id[step_id]
                        ref = step["module_ref"]
                        if ref.startswith("platform/linux/containerlab"):
                            resolved = resolve_module(
                                ref,
                                root / "modules",
                                resolved_step_inputs_file(step, bp, paths),
                                state_dir=paths.state_dir,
                                lifecycle_command=step["action"],
                                invocation_command="preflight",
                                assumed_state_ok=assumed,
                            )
                            self.assertIn("schema", resolved.spec["inputs"])
                            checked.add(ref)
                        assumed.add(step_state_ref(step))

                    self.assertEqual(checked, {
                        "platform/linux/containerlab",
                        "platform/linux/containerlab-lab",
                        "platform/linux/containerlab-gui",
                        "platform/linux/containerlab-healthcheck",
                        "platform/linux/containerlab-recovery",
                    })

    def test_materialized_inputs_resolve_controller_user_token(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            payload = {
                "blueprint_ref": "test/step-contract@v1",
                "path": str(root / "blueprint.yml"),
            }
            step = {
                "id": "local_step",
                "inputs": {
                    "operator": "${USER}",
                    "paths": ["/srv/${USER}/lab", "$HOME/remains-literal"],
                },
            }
            paths = SimpleNamespace(work_dir=root / "work")

            with patch.dict(os.environ, {"USER": "operator"}, clear=True):
                inputs_file = resolved_step_inputs_file(step, payload, paths)

            materialized = yaml.safe_load(inputs_file.read_text(encoding="utf-8"))
            self.assertEqual(materialized["operator"], "operator")
            self.assertEqual(materialized["paths"][0], "/srv/operator/lab")
            self.assertEqual(materialized["paths"][1], "$HOME/remains-literal")
