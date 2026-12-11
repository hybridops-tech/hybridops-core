#!/usr/bin/env python3
"""Check that shipped blueprint contracts load, match their directory path, and resolve step modules."""

from __future__ import annotations

import sys
from pathlib import Path

repo_root = Path(__file__).resolve().parents[2]
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from hyops.blueprint.schema import load_blueprint, validate_blueprint, validate_blueprint_module_specs


def check_blueprint_catalog(repo_root: Path) -> tuple[list[str], int]:
    blueprints_root = repo_root / "blueprints"
    modules_root = repo_root / "modules"
    failures: list[str] = []

    blueprint_paths = sorted(blueprints_root.rglob("blueprint.yml")) + sorted(
        blueprints_root.rglob("blueprint.yaml")
    )

    if not blueprint_paths:
        return ["blueprints: no blueprint.yml files found"], 0

    for path in blueprint_paths:
        rel_path = path.relative_to(repo_root)

        try:
            raw_payload = load_blueprint(path)
            spec = validate_blueprint(raw_payload, path)
        except Exception as exc:
            failures.append(f"{rel_path}: {exc}")
            continue

        # Confirm blueprint_ref matches its path under blueprints/
        expected_ref = path.parent.relative_to(blueprints_root).as_posix()
        blueprint_ref = spec.get("blueprint_ref", "")
        if blueprint_ref != expected_ref:
            failures.append(
                f"{rel_path}: blueprint_ref mismatch: expected {expected_ref!r}, got {blueprint_ref!r}"
            )

        try:
            validate_blueprint_module_specs(spec, modules_root)
        except ValueError as exc:
            failures.append(f"{rel_path}: {exc}")

    return failures, len(blueprint_paths)


def main() -> int:
    repo_root = Path(__file__).resolve().parents[2]
    failures, blueprint_count = check_blueprint_catalog(repo_root)
    if failures:
        for failure in failures:
            print(f"ERR: {failure}", file=sys.stderr)
        return 1

    print(f"blueprint catalog: ok ({blueprint_count} blueprints)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
