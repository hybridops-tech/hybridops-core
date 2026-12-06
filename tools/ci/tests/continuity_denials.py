"""Authorization checks against the two installed ContinuityContract roles."""

from hyops.continuity.api.v1alpha1 import API_VERSION_VALUE


def check_denials(controller, submitter, contract_obj, receipt):
    meta = contract_obj["metadata"]
    contracts = f"/apis/{API_VERSION_VALUE}/namespaces"
    contract = f"{contracts}/{meta['namespace']}/continuitycontracts/{meta['name']}"
    records = "/api/v1/namespaces/hyops-records/configmaps"
    record = f"{records}/{receipt.record_name}"
    workload_api = f"/api/v1/namespaces/{meta['namespace']}"
    evidence = f"{workload_api}/configmaps/{receipt.terminal_name}"
    other = f"{contracts}/default/continuitycontracts/default-policy"
    annotation = {"metadata": {"annotations": {"permission-check": "denied"}}}
    create_record = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "permission-check"},
    }
    for actor, method, path, payload in (
        (submitter, "GET", contract.rsplit("/", 1)[0], None),
        (controller, "GET", other.rsplit("/", 1)[0], None),
        (controller, "GET", records, None),
        (submitter, "PUT", f"{contract}/status", contract_obj),
        (submitter, "PATCH", f"{contract}/status", {"status": {}}),
        (submitter, "PATCH", contract, {"metadata": {"finalizers": []}}),
        (submitter, "PUT", contract, contract_obj),
        (submitter, "GET", record, None),
        (submitter, "POST", records, create_record),
        (submitter, "PATCH", record, annotation),
        (submitter, "DELETE", record, None),
        (submitter, "PATCH", evidence, annotation),
        (submitter, "DELETE", evidence, None),
        (controller, "POST", records, create_record),
        (controller, "PATCH", record, annotation),
        (controller, "DELETE", record, None),
        (controller, "POST", f"{workload_api}/configmaps", create_record),
        (controller, "PATCH", evidence, annotation),
        (controller, "DELETE", evidence, None),
        (controller, "DELETE", contract, None),
        (controller, "PUT", f"{other}/status", contract_obj),
        (controller, "PATCH", other, annotation),
        (submitter, "DELETE", other, None),
        (controller, "GET", f"{workload_api}/secrets/permission-check", None),
    ):
        media = (
            "application/merge-patch+json" if method == "PATCH" else "application/json"
        )
        code, body = actor.request(method, path, payload, content_type=media)
        if (code, body.get("reason")) != (403, "Forbidden"):
            raise AssertionError(f"expected Forbidden for {method} {path}, got {code}")
