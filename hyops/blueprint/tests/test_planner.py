from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from hyops.blueprint.planner import _required_env_error, compute_preflight, preflight_step


class RequiredEnvironmentPreflightTest(TestCase):
    def test_missing_secrets_are_reported_before_deferred_driver_checks(self):
        with patch.dict("hyops.blueprint.planner.os.environ", {}, clear=True):
            error = _required_env_error(
                inputs={
                    "required_env": ["EVENG_ROOT_PASSWORD", "EVENG_ADMIN_PASSWORD"],
                    "load_vault_env": True,
                },
                action="deploy",
                env_name="student-lab",
                runtime_root=Path("/tmp/hyops-required-env-test"),
            )

        self.assertIn("EVENG_ADMIN_PASSWORD, EVENG_ROOT_PASSWORD", error)
        self.assertIn(
            "hyops secrets ensure --env student-lab EVENG_ADMIN_PASSWORD EVENG_ROOT_PASSWORD",
            error,
        )

    def test_destroy_does_not_require_deploy_secrets(self):
        error = _required_env_error(
            inputs={
                "required_env": ["EVENG_ROOT_PASSWORD"],
                "required_env_destroy": [],
            },
            action="destroy",
            env_name="student-lab",
            runtime_root=Path("/tmp/hyops-required-env-test"),
        )
        self.assertEqual(error, "")


class PlannedDependencyPreflightTest(TestCase):
    def test_bad_inputs_block_before_live_state_authority_and_driver(self):
        root = Path(__file__).resolve().parents[3]
        step = {
            "id": "quickstart", "module_ref": "core/local/quickstart",
            "action": "apply", "phase": "operations", "inputs": {"operation_id": False},
            "skip_if_state_ok": True, "verify_state_on_skip": True,
        }
        with (
            TemporaryDirectory() as temp,
            patch("hyops.blueprint.planner.module_state_ok", return_value=True),
            patch("hyops.blueprint.planner.explicit_step_inputs_changed", return_value=(False, "")),
            patch("hyops.blueprint.planner.inspect_module_state") as inspect,
            patch("hyops.blueprint.planner.enforce_step_contracts") as authority,
            patch("hyops.blueprint.planner.run_module_driver_preflight") as driver,
        ):
            runtime = Path(temp)
            result = preflight_step(
                step,
                {"blueprint_ref": "test/input-contract@v1"},
                SimpleNamespace(module_root=str(root / "modules")),
                SimpleNamespace(root=runtime, work_dir=runtime / "work", state_dir=runtime / "state"),
            )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["checks"][-1]["name"], "module_resolve")
        self.assertIn("inputs.operation_id must be string", result["checks"][-1]["detail"])
        inspect.assert_not_called()
        authority.assert_not_called()
        driver.assert_not_called()

    @patch("hyops.blueprint.planner.check_driver_controller")
    @patch("hyops.blueprint.planner.module_driver_ref", return_value="config/ansible")
    def test_missing_collections_block_linux_steps(self, _driver_ref, controller_check):
        controller_check.return_value = (
            "missing HybridOps Ansible collections; run: hyops setup galaxy"
        )
        payload = {
            "order": ["config"],
            "steps": [
                {
                    "id": "config",
                    "module_ref": "platform/linux/eve-ng",
                    "action": "deploy",
                    "phase": "operations",
                    "optional": False,
                }
            ],
        }

        results, required_failures, optional_failures = compute_preflight(
            payload,
            SimpleNamespace(),
            SimpleNamespace(state_dir="/tmp/state", root=Path("/tmp/runtime")),
        )

        self.assertEqual(results[0]["status"], "blocked")
        self.assertIn("hyops setup galaxy", results[0]["checks"][0]["detail"])
        self.assertEqual(required_failures, ["ansible_controller"])
        self.assertEqual(optional_failures, [])

    @patch("hyops.blueprint.planner._controller_readiness_failure", return_value=None)
    @patch("hyops.blueprint.planner.preflight_step")
    def test_remote_check_waits_for_configuration(self, preflight_step, _controller):
        payload = {
            "order": ["config", "health"],
            "steps": [
                {
                    "id": "config",
                    "module_ref": "platform/linux/eve-ng",
                    "state_instance": "student_config",
                    "action": "deploy",
                    "phase": "operations",
                    "optional": False,
                },
                {
                    "id": "health",
                    "module_ref": "platform/linux/eve-ng-healthcheck",
                    "state_instance": "student_health",
                    "action": "deploy",
                    "phase": "operations",
                    "optional": False,
                    "requires": ["config"],
                },
            ],
        }
        preflight_step.side_effect = [
            {"id": "config", "status": "ready", "optional": False},
            {"id": "health", "status": "ready", "optional": False},
        ]

        results, required_failures, optional_failures = compute_preflight(
            payload,
            SimpleNamespace(),
            SimpleNamespace(state_dir="/tmp/state", root=Path("/tmp/runtime")),
        )

        self.assertEqual([item["status"] for item in results], ["ready", "ready"])
        self.assertEqual(required_failures, [])
        self.assertEqual(optional_failures, [])
        self.assertEqual(preflight_step.call_count, 2)
        health_call = preflight_step.call_args_list[1]
        self.assertEqual(
            health_call.kwargs["deferred_driver_preflight_refs"],
            {"platform/linux/eve-ng#student_config"},
        )

    @patch("hyops.blueprint.planner.run_module_driver_preflight")
    @patch("hyops.blueprint.planner.resolve_module")
    @patch("hyops.blueprint.planner.resolve_module_root", return_value=Path("/tmp/modules"))
    @patch("hyops.blueprint.planner.enforce_step_contracts")
    @patch(
        "hyops.blueprint.planner.resolved_step_inputs_file",
        return_value=Path("/tmp/images.inputs.yml"),
    )
    def test_local_requirements_block_after_planned_configuration(
        self,
        _inputs_file,
        _contracts,
        _module_root,
        resolve_module,
        driver_preflight,
    ):
        step = {
            "id": "images",
            "module_ref": "platform/linux/eve-ng-images",
            "state_instance": "student_images",
            "action": "deploy",
            "phase": "operations",
            "optional": False,
            "requires": ["config"],
        }
        resolve_module.return_value = SimpleNamespace(
            inputs={"required_env": ["EVENG_IOL_LICENSE"]},
            required_credentials=[],
            outputs_publish=[],
        )

        with patch.dict("hyops.blueprint.planner.os.environ", {}, clear=True):
            result = preflight_step(
                step,
                {"steps": [step]},
                SimpleNamespace(env="student-lab", module_root="modules"),
                SimpleNamespace(
                    state_dir=Path("/tmp/state"),
                    root=Path("/tmp/runtime"),
                    credentials_dir=Path("/tmp/credentials"),
                ),
                assumed_state_ok={"platform/linux/eve-ng#student_config"},
                deferred_driver_preflight_refs={
                    "platform/linux/eve-ng#student_config"
                },
            )

        self.assertEqual(result["status"], "blocked")
        self.assertIn(
            "missing required env vars: EVENG_IOL_LICENSE",
            result["checks"][-1]["detail"],
        )
        driver_preflight.assert_not_called()

    @patch("hyops.blueprint.planner.module_state_ok", return_value=True)
    @patch("hyops.blueprint.planner._controller_readiness_failure", return_value=None)
    @patch("hyops.blueprint.planner.preflight_step")
    def test_changed_upstream_state_defers_downstream_checks(
        self,
        preflight_step,
        _controller,
        _module_state_ok,
    ):
        payload = {
            "order": ["network", "vm"],
            "steps": [
                {
                    "id": "network",
                    "module_ref": "platform/gcp/lab-network",
                    "state_instance": "student_network",
                    "action": "deploy",
                    "phase": "bootstrap",
                    "optional": False,
                },
                {
                    "id": "vm",
                    "module_ref": "platform/gcp/platform-vm",
                    "state_instance": "student_vm",
                    "action": "deploy",
                    "phase": "bootstrap",
                    "optional": False,
                    "requires": ["network"],
                },
            ],
        }
        preflight_step.side_effect = [
            {"id": "network", "status": "ready", "optional": False},
            {"id": "vm", "status": "ready", "optional": False},
        ]

        results, required_failures, optional_failures = compute_preflight(
            payload,
            SimpleNamespace(),
            SimpleNamespace(state_dir="/tmp/state"),
        )

        self.assertEqual([item["status"] for item in results], ["ready", "ready"])
        self.assertEqual(required_failures, [])
        self.assertEqual(optional_failures, [])
        vm_call = preflight_step.call_args_list[1]
        self.assertEqual(
            vm_call.kwargs["deferred_driver_preflight_refs"],
            {"platform/gcp/lab-network#student_network"},
        )

    @patch("hyops.blueprint.planner._controller_readiness_failure", return_value=None)
    @patch("hyops.blueprint.planner.preflight_step")
    def test_upstream_failure_defers_dependency_chain(
        self, preflight_step, _controller
    ):
        payload = {
            "order": ["network", "vm", "config"],
            "steps": [
                {
                    "id": "network",
                    "module_ref": "platform/gcp/lab-network",
                    "state_instance": "student_network",
                    "action": "deploy",
                    "phase": "bootstrap",
                    "optional": False,
                },
                {
                    "id": "vm",
                    "module_ref": "platform/gcp/platform-vm",
                    "state_instance": "student_vm",
                    "action": "deploy",
                    "phase": "bootstrap",
                    "optional": False,
                    "requires": ["network"],
                },
                {
                    "id": "config",
                    "module_ref": "platform/linux/eve-ng",
                    "state_instance": "student_config",
                    "action": "deploy",
                    "phase": "operations",
                    "optional": False,
                    "requires": ["vm"],
                },
            ],
        }
        preflight_step.return_value = {
            "id": "network",
            "status": "blocked",
            "optional": False,
        }

        results, required_failures, optional_failures = compute_preflight(
            payload,
            SimpleNamespace(),
            SimpleNamespace(state_dir="/tmp/state"),
        )

        self.assertEqual([item["status"] for item in results], ["blocked", "deferred", "deferred"])
        self.assertEqual(required_failures, ["network"])
        self.assertEqual(optional_failures, [])
        preflight_step.assert_called_once()
