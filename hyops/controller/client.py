"""Namespaced Kubernetes transport for contracts, references and binding records."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPResponse
from typing import Any
from urllib.parse import urlencode

from hyops.continuity.api import API_GROUP, API_KIND, RecoverySetSpec
from hyops.continuity.api.v1alpha1 import (
    API_VERSION_VALUE,
    ApiValidationError,
    decode_status,
)

_METADATA_ACCEPT = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
_LIST_ACCEPT = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
_PAGE_SIZE = 32
_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
_IDENTITY_FIELDS = ("namespace", "name", "uid", "resourceVersion")
_RESPONSE_LIMIT = 16 * 1024 * 1024
DISPATCH_ANNOTATION = f"{API_GROUP}/dispatch"
TERMINAL_ANNOTATION = f"{API_GROUP}/terminal-witness"
TERMINAL_FINALIZER = f"{API_GROUP}/terminal-evidence"


class StatusConflict(Exception):
    """The resource changed before a conditional write."""


class ApiRequestError(RuntimeError):
    def __init__(self, label: str, method: str, status: int) -> None:
        self.status = status
        super().__init__(f"{label} {method} failed: HTTP {status}")


def valid_namespace(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 63
        and re.fullmatch(_LABEL, value) is not None
    )


def _cursor(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 8192
        or (value and not value.isascii())
    ):
        raise ValueError("invalid contract list continuation")
    return value


def _contract_names(obj: dict | None, namespace: str) -> tuple[tuple[str, ...], str]:
    if not (
        obj
        and obj.keys() == {"apiVersion", "kind", "metadata", "items"}
        and (obj["apiVersion"], obj["kind"])
        == ("meta.k8s.io/v1", "PartialObjectMetadataList")
        and isinstance(obj["metadata"], dict)
        and isinstance(obj["metadata"].get("resourceVersion"), str)
        and obj["metadata"]["resourceVersion"].strip()
    ):
        raise ValueError("invalid contract metadata list")
    items = [] if obj["items"] is None else obj["items"]
    if not isinstance(items, list) or len(items) > _PAGE_SIZE:
        raise ValueError("invalid contract metadata page")
    names = []
    for item in items:
        if not (
            isinstance(item, dict)
            and item.keys() == {"apiVersion", "kind", "metadata"}
            and (item["apiVersion"], item["kind"])
            == ("meta.k8s.io/v1", "PartialObjectMetadata")
            and isinstance(item["metadata"], dict)
            and item["metadata"].get("namespace") == namespace
            and isinstance(name := item["metadata"].get("name"), str)
            and len(name) <= 253
            and re.fullmatch(rf"{_LABEL}(?:\.{_LABEL})*", name)
            and name not in names
        ):
            raise ValueError("invalid contract metadata item")
        names.append(name)
    return tuple(names), _cursor(obj["metadata"].get("continue", ""))


def _confirmed_metadata(
    obj: dict | None, namespace: str, name: str, uid: str, deleting: bool
) -> dict | None:
    meta = obj.get("metadata") if obj else None
    if not (
        obj
        and (obj.get("apiVersion"), obj.get("kind")) == (API_VERSION_VALUE, API_KIND)
        and isinstance(meta, dict)
        and (meta.get("namespace"), meta.get("name"), meta.get("uid"))
        == (namespace, name, uid)
        and isinstance(meta.get("resourceVersion"), str)
        and meta["resourceVersion"].strip()
    ):
        return None
    stamp = meta.get("deletionTimestamp")
    if deleting:
        return meta if isinstance(stamp, str) and stamp.strip() else None
    return meta if stamp is None else None


def _response_object(response: HTTPResponse) -> dict[str, Any] | None:
    body = response.read(_RESPONSE_LIMIT + 1)
    if len(body) > _RESPONSE_LIMIT:
        raise ValueError("Kubernetes API response exceeds the size limit")
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _validation_condition(status: dict[str, Any]) -> dict[str, Any] | None:
    generation = status.get("observedGeneration")
    conditions = status.get("conditions")
    if (
        type(generation) is not int
        or generation < 1
        or not isinstance(conditions, list)
    ):
        return None
    owned = [
        c
        for c in conditions
        if isinstance(c, dict) and c.get("type") == "ContractValid"
    ]
    if len(owned) != 1:
        return None
    condition_generation = owned[0].get("observedGeneration")
    if type(condition_generation) is not int or condition_generation != generation:
        return None
    return owned[0]


def _record(obj: dict, namespace: str, name: str, key: str) -> dict:
    meta, data = obj.get("metadata"), obj.get("data")
    if not (
        (obj.get("apiVersion"), obj.get("kind")) == ("v1", "ConfigMap")
        and isinstance(meta, dict)
        and (meta.get("namespace"), meta.get("name")) == (namespace, name)
        and all(
            isinstance(meta.get(k), str) and meta[k] and meta[k] == meta[k].strip()
            for k in ("uid", "resourceVersion")
        )
        and meta.get("deletionTimestamp") is None
        and meta.get("ownerReferences", []) == []
        and obj.get("immutable") is True
        and obj.get("binaryData", {}) == {}
        and isinstance(data, dict)
        and data.keys() == {key}
        and isinstance(data[key], str)
    ):
        raise ValueError(f"invalid {key.removesuffix('.json')} ConfigMap")
    return obj


class ContractClient:
    def __init__(self, connect: Callable[[], HTTPConnection]) -> None:
        self.connect = connect

    def read(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self._request("GET", namespace, name)

    def contract_page(
        self, namespace: str, continuation: str = ""
    ) -> tuple[tuple[str, ...], str]:
        if not valid_namespace(namespace):
            raise ValueError("invalid contract namespace")
        query = {"limit": str(_PAGE_SIZE)}
        if _cursor(continuation):
            query["continue"] = continuation
        path = f"/apis/{API_VERSION_VALUE}/namespaces/{namespace}/continuitycontracts"
        with self._connection() as connection:
            connection.request(
                "GET", f"{path}?{urlencode(query)}", headers={"Accept": _LIST_ACCEPT}
            )
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ApiRequestError("ContinuityContract", "LIST", response.status)
                names, cursor = _contract_names(_response_object(response), namespace)
        if cursor and cursor == continuation:
            raise ValueError("contract list continuation did not advance")
        return names, cursor

    def replace_finalizers(
        self,
        namespace: str,
        name: str,
        uid: str,
        resource_version: str,
        finalizers: list[str],
        *,
        deleting: bool = False,
    ) -> None:
        if not all(
            isinstance(v, str) and v.strip() == v and v for v in (uid, resource_version)
        ):
            raise ValueError("a finalizer write requires UID and resourceVersion")
        if not isinstance(finalizers, list) or not all(
            isinstance(v, str) and v.strip() == v and v for v in finalizers
        ):
            raise ValueError("finalizers must be a list of names")
        obj = self._request(
            "PATCH",
            namespace,
            name,
            {
                "metadata": {
                    "uid": uid,
                    "resourceVersion": resource_version,
                    "finalizers": finalizers,
                }
            },
        )
        meta = _confirmed_metadata(obj, namespace, name, uid, deleting)
        observed = meta.get("finalizers", []) if meta is not None else None
        if not (
            isinstance(observed, list)
            and all(isinstance(v, str) for v in observed)
            and sorted(observed) == sorted(finalizers)
        ):
            raise RuntimeError("ContinuityContract finalizer write was not confirmed")

    def read_reference(
        self, namespace: str, kind: str, name: str
    ) -> dict[str, Any] | None:
        if kind == "ConfigMap":
            obj = self._request("GET", namespace, name, resource="configmaps")
            if obj is not None and (obj.get("apiVersion"), obj.get("kind")) != (
                "v1",
                "ConfigMap",
            ):
                raise ValueError("invalid ConfigMap response")
            return obj
        if kind != "Secret":
            raise ValueError("unsupported reference kind")
        obj = self._request(
            "GET", namespace, name, resource="secrets", accept=_METADATA_ACCEPT
        )
        if obj is None:
            return None
        meta = obj.get("metadata")
        if not (
            obj.keys() == {"apiVersion", "kind", "metadata"}
            and (obj["apiVersion"], obj["kind"])
            == ("meta.k8s.io/v1", "PartialObjectMetadata")
            and isinstance(meta, dict)
            and all(isinstance(meta.get(k), str) for k in _IDENTITY_FIELDS)
            and (
                meta.get("deletionTimestamp") is None
                or isinstance(meta["deletionTimestamp"], str)
            )
        ):
            raise ValueError("invalid Secret metadata response")
        return {
            **obj,
            "metadata": {
                k: meta[k]
                for k in (*_IDENTITY_FIELDS, "deletionTimestamp")
                if k in meta
            },
        }

    def read_binding(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self._read_record(namespace, name, "binding.json")

    def read_terminal_evidence(
        self, namespace: str, name: str
    ) -> dict[str, Any] | None:
        return self._read_record(namespace, name, "terminal.json")

    def _read_record(
        self, namespace: str, name: str, key: str
    ) -> dict[str, Any] | None:
        obj = self.read_reference(namespace, "ConfigMap", name)
        return None if obj is None else _record(obj, namespace, name, key)

    def create_binding(
        self, namespace: str, name: str, record: dict[str, Any]
    ) -> dict[str, Any]:
        content = json.dumps(
            record,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return self._create_record(namespace, name, "binding.json", content)

    def create_terminal_evidence(
        self, namespace: str, name: str, content: str
    ) -> dict[str, Any]:
        return self._create_record(namespace, name, "terminal.json", content)

    def _create_record(
        self, namespace: str, name: str, key: str, content: str
    ) -> dict[str, Any]:
        if not isinstance(content, str):
            raise ValueError(f"{key} must be text")
        data = {key: content}
        payload = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"namespace": namespace, "name": name},
            "immutable": True,
            "data": data,
        }
        obj = self._request("POST", namespace, name, payload, resource="configmaps")
        if obj is None or _record(obj, namespace, name, key)["data"] != data:
            raise RuntimeError(
                f"{key.removesuffix('.json')} ConfigMap creation was not confirmed"
            )
        return obj

    def mark_dispatch(
        self,
        namespace: str,
        name: str,
        uid: str,
        resource_version: str,
        operation_id: str,
    ) -> None:
        if not uid or not resource_version or not operation_id:
            raise ValueError(
                "a dispatch claim requires an object identity and operation ID"
            )
        self._mark_binding(
            namespace, name, uid, resource_version, DISPATCH_ANNOTATION, operation_id
        )

    def pin_terminal_witness(
        self,
        namespace: str,
        name: str,
        uid: str,
        resource_version: str,
        witness_uid: str,
    ) -> None:
        if not uid or not resource_version or not witness_uid:
            raise ValueError(
                "pinning a terminal witness requires both identities and a resource version"
            )
        self._mark_binding(
            namespace, name, uid, resource_version, TERMINAL_ANNOTATION, witness_uid
        )

    def _mark_binding(
        self,
        namespace: str,
        name: str,
        uid: str,
        resource_version: str,
        key: str,
        value: str,
    ) -> None:
        obj = self._request(
            "PATCH",
            namespace,
            name,
            {
                "metadata": {
                    "uid": uid,
                    "resourceVersion": resource_version,
                    "annotations": {key: value},
                }
            },
            resource="configmaps",
        )
        if obj is not None:
            meta = _record(obj, namespace, name, "binding.json")["metadata"]
            if (
                meta["uid"] == uid
                and isinstance(meta.get("annotations"), dict)
                and meta["annotations"].get(key) == value
            ):
                return
        label = (
            "dispatch claim" if key == DISPATCH_ANNOTATION else "terminal witness pin"
        )
        raise RuntimeError(f"{label} was not confirmed")

    def replace_status(
        self,
        namespace: str,
        name: str,
        uid: str,
        resource_version: str,
        status: dict[str, Any],
    ) -> None:
        expected = _validation_condition(status)
        if expected is None:
            raise ValueError(
                "expected one ContractValid condition for the observed generation"
            )
        observed = self._write_status(namespace, name, uid, resource_version, status)
        if _validation_condition(observed) != expected:
            raise RuntimeError("ContinuityContract status write was not confirmed")

    def replace_terminal_status(
        self,
        namespace: str,
        name: str,
        uid: str,
        resource_version: str,
        status: dict[str, Any],
        *,
        recovery_sets: tuple[RecoverySetSpec, ...] = (),
        deleting: bool = False,
    ) -> None:
        generation = status.get("observedGeneration")
        expected = decode_status(status, generation, recovery_sets)
        if expected.terminal_evidence is None:
            raise ValueError("expected terminal status with an evidence reference")
        observed = self._write_status(
            namespace, name, uid, resource_version, status, deleting=deleting
        )
        try:
            confirmed = decode_status(observed, generation, recovery_sets) == expected
        except ApiValidationError:
            confirmed = False
        if not confirmed:
            raise RuntimeError(
                "ContinuityContract terminal status write was not confirmed"
            )

    def _write_status(
        self,
        namespace: str,
        name: str,
        uid: str,
        resource_version: str,
        status: dict[str, Any],
        *,
        deleting: bool = False,
    ) -> dict[str, Any]:
        if not uid or not resource_version:
            raise ValueError("a status write requires UID and resourceVersion")
        result = self._request(
            "PUT",
            namespace,
            name,
            {
                "apiVersion": API_VERSION_VALUE,
                "kind": API_KIND,
                "metadata": {
                    "namespace": namespace,
                    "name": name,
                    "uid": uid,
                    "resourceVersion": resource_version,
                },
                "status": status,
            },
        )
        metadata = _confirmed_metadata(result, namespace, name, uid, deleting)
        observed = result.get("status") if result else None
        if not (
            metadata is not None
            and type(metadata.get("generation")) is int
            and metadata["generation"]
            == status["observedGeneration"] + (1 if deleting else 0)
            and isinstance(observed, dict)
            and observed.get("phase", "Pending") == status.get("phase", "Pending")
        ):
            raise RuntimeError("ContinuityContract status write was not confirmed")
        return observed

    def _request(
        self,
        method: str,
        namespace: str,
        name: str,
        payload: dict[str, Any] | None = None,
        *,
        resource: str = "continuitycontracts",
        accept: str = "application/json",
    ) -> dict[str, Any] | None:
        for segment in (namespace, name):
            if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", segment):
                raise ValueError("invalid contract resource key")
        contract = resource == "continuitycontracts"
        api = f"/apis/{API_VERSION_VALUE}" if contract else "/api/v1"
        label = "ContinuityContract" if contract else resource
        path = f"{api}/namespaces/{namespace}/{resource}"
        if method != "POST":
            path += f"/{name}"
        if method == "PUT":
            path += "/status"
        headers = {"Accept": accept}
        body = None
        if payload is not None:
            body = json.dumps(payload, allow_nan=False).encode()
            headers["Content-Type"] = (
                "application/merge-patch+json"
                if method == "PATCH"
                else "application/json"
            )
        with self._connection() as connection:
            connection.request(method, path, body=body, headers=headers)
            with connection.getresponse() as response:
                if response.status == (201 if method == "POST" else 200):
                    obj = _response_object(response)
                    if obj is None:
                        raise ValueError(f"{label} {method} returned an invalid object")
                    return obj
                contract_patch = contract and method == "PATCH"
                if (
                    response.status == 409
                    and method in ("PUT", "PATCH")
                    and not contract_patch
                ):
                    raise StatusConflict
                if response.status == 404 or (
                    response.status == 409 and (method == "POST" or contract_patch)
                ):
                    failure = _response_object(response) or {}
                    details = failure.get("details")
                    if (
                        isinstance(details, dict)
                        and details.get("group", "") == (API_GROUP if contract else "")
                        and details.get("name") == name
                        and (
                            (contract and not contract_patch)
                            or details.get("kind") == resource
                        )
                    ):
                        if (
                            response.status == 404
                            and failure.get("reason") == "NotFound"
                        ):
                            if method == "GET":
                                return None
                            if method == "PUT" or contract_patch:
                                raise StatusConflict
                        if (
                            contract_patch
                            and response.status == 409
                            and failure.get("reason") == "Conflict"
                        ):
                            raise StatusConflict
                        if (
                            response.status == 409
                            and method == "POST"
                            and failure.get("reason") == "AlreadyExists"
                        ):
                            raise FileExistsError("binding ConfigMap already exists")
                raise ApiRequestError(label, method, response.status)

    @contextmanager
    def _connection(self) -> Iterator[HTTPConnection]:
        with closing(self.connect()) as connection:
            timeout = connection.timeout
            if (
                type(timeout) not in (float, int)
                or not math.isfinite(timeout)
                or timeout <= 0
            ):
                raise ValueError(
                    "ContinuityContract transport requires a finite positive socket timeout"
                )
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            yield connection
