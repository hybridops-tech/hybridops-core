"""Regression tests for offline blueprint inspection."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
BLUEPRINT_REF = "onprem/authoritative-foundation@v1"


def _run(command: str, *blueprint_args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["HYOPS_CORE_ROOT"] = str(REPO_ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("HYOPS_ENV", None)
    env.pop("HYOPS_RUNTIME_ROOT", None)
    with tempfile.TemporaryDirectory() as home:
        env["HOME"] = home
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "hyops.cli",
                "blueprint",
                command,
                *(blueprint_args or ("--ref", BLUEPRINT_REF)),
                "--json",
            ],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )


class OfflineBlueprintInspectionTests(unittest.TestCase):
    def test_validate_and_plan_do_not_ask_for_runtime_state(self) -> None:
        plan_payload = None
        for command in ("validate", "plan"):
            with self.subTest(command=command):
                result = _run(command)
                rendered = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, rendered)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["blueprint_ref"], BLUEPRINT_REF)
                self.assertNotIn("requires explicit runtime selection", rendered)
                if command == "plan":
                    plan_payload = payload

        self.assertIsNotNone(plan_payload)
        assert plan_payload is not None
        self.assertGreaterEqual(len(plan_payload["order"]), 1)
        self.assertEqual(plan_payload["order"][0], "network_sdn")
        self.assertIn("steps", plan_payload)

    def test_bad_module_version_blocks_before_runtime_checks(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            blueprint = root / "config" / "blueprints" / "blueprint.yml"
            blueprint.parent.mkdir(parents=True)
            blueprint.write_text(
                "api_version: hybridops/v1\n"
                "kind: BlueprintSpec\n"
                "blueprint_ref: test/validation@v1\n"
                "steps:\n"
                "  - id: sample\n"
                "    module_ref: core/local/quickstart\n",
                encoding="utf-8",
            )
            module_root = root / "modules"
            module = module_root / "core/local/quickstart"
            module.mkdir(parents=True)
            (module / "spec.yml").write_text(
                "api_version: hybridops/v2\nkind: ModuleSpec\nmodule_ref: core/local/quickstart\n",
                encoding="utf-8",
            )

            for command in ("validate", "plan", "preflight"):
                with self.subTest(command=command):
                    result = _run(
                        command, "--root", str(root), "--file", str(blueprint), "--module-root", str(module_root)
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(
                        "api_version: expected 'hybridops/v1', found 'hybridops/v2'",
                        result.stdout,
                    )

    def test_declared_schema_checks_static_input_file_and_inline_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            blueprint = root / "config" / "blueprints" / "blueprint.yml"
            blueprint.parent.mkdir(parents=True)
            source = blueprint.with_name("inputs.yml")
            source.write_text("operation_id: false\n", encoding="utf-8")
            manifest = (
                "api_version: hybridops/v1\n"
                "kind: BlueprintSpec\n"
                "blueprint_ref: test/validation@v1\n"
                "steps:\n"
                "  - id: sample\n"
                "    module_ref: core/local/quickstart\n"
                "    inputs_file: inputs.yml\n"
            )
            blueprint.write_text(manifest, encoding="utf-8")
            for command in ("validate", "plan", "preflight"):
                with self.subTest(command=command):
                    result = _run(command, "--root", str(root), "--file", str(blueprint))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("inputs.operation_id must be string", result.stdout)

            blueprint.write_text(
                manifest + "    inputs:\n      operation_id: revised\n", encoding="utf-8"
            )
            result = _run("plan", "--file", str(blueprint))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            outside = root / "outside.yml"
            outside.write_text(manifest, encoding="utf-8")
            result = _run("preflight", "--root", str(root), "--file", str(outside))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires --file to live under", result.stdout)


if __name__ == "__main__":
    unittest.main()
