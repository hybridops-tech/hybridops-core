import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hyops.continuity.api.v1alpha1 import API_VERSION_VALUE
from hyops.controller import client as transport
from hyops.controller.tests import test_client


def page(*names, cursor=""):
    return {
        "apiVersion": "meta.k8s.io/v1",
        "kind": "PartialObjectMetadataList",
        "metadata": {"resourceVersion": "41", "continue": cursor},
        "items": [
            {
                "apiVersion": "meta.k8s.io/v1",
                "kind": "PartialObjectMetadata",
                "metadata": {"namespace": "workloads", "name": name},
            }
            for name in names
        ],
    }


class DiscoveryTests(unittest.TestCase):
    response = test_client.ContractClientTests.response

    def test_only_requests_one_namespaced_metadata_page(self):
        token = "opaque+%=/&limit=0"
        name = "a" * 64 + ".prod"
        client, conn = self.response(200, page(name, "b", cursor="next"))
        self.assertEqual(
            client.contract_page("workloads", token), ((name, "b"), "next")
        )
        method, path = conn.request.call_args.args
        self.assertEqual(method, "GET")
        self.assertEqual(
            urlsplit(path).path,
            f"/apis/{API_VERSION_VALUE}/namespaces/workloads/continuitycontracts",
        )
        self.assertEqual(
            parse_qs(urlsplit(path).query), {"limit": ["32"], "continue": [token]}
        )
        self.assertEqual(
            conn.request.call_args.kwargs["headers"]["Accept"],
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
        )
        conn.close.assert_called_once()

    def test_empty_page_including_apiserver_null_items(self):
        for items in ([], None):
            client, conn = self.response(
                200, {**page(), "items": items, "metadata": {"resourceVersion": "1"}}
            )
            self.assertEqual(client.contract_page("workloads"), ((), ""))
            self.assertNotIn("continue=", conn.request.call_args.args[1])

    def test_refuses_unusable_metadata_or_repeated_cursor(self):
        item = page("lab")["items"][0]
        for obj in (
            {**page(), "kind": "ContinuityContractList"},
            {**page(), "metadata": {}},
            {**page(), "metadata": {"resourceVersion": "1", "continue": 9}},
            {**page(), "items": [{**item, "spec": {}}]},
            {
                **page(),
                "items": [{**item, "metadata": {"namespace": "other", "name": "lab"}}],
            },
            page("not/a/name"),
            page("a..b"),
            page("x" * 254),
            page("lab", "lab"),
            page(*(f"lab-{i}" for i in range(33))),
            page(cursor="repeat"),
        ):
            with self.subTest(obj=obj):
                client, _ = self.response(200, obj)
                with self.assertRaises(ValueError):
                    client.contract_page("workloads", "repeat")

    def test_checks_namespace_and_cursor_before_connecting(self):
        client, conn = self.response(200, page())
        for namespace, cursor in (
            ("a/b", ""),
            ("bad.", ""),
            ("n" * 64, ""),
            ("ok", "x" * 8193),
        ):
            with self.assertRaises(ValueError):
                client.contract_page(namespace, cursor)
        conn.request.assert_not_called()

    def test_errors_carry_http_status_without_the_response_body(self):
        for status in (403, 404, 410, 503):
            client, _ = self.response(status, {"message": "server details"})
            with self.assertRaises(transport.ApiRequestError) as caught:
                client.contract_page("workloads")
            self.assertEqual(caught.exception.status, status)
            self.assertNotIn("server details", str(caught.exception))

    def test_discovery_uses_transport_response_and_timeout_limits(self):
        client, conn = self.response(200, page("lab"))
        with patch.object(
            transport, "_RESPONSE_LIMIT", len(json.dumps(page()).encode())
        ):
            with self.assertRaisesRegex(ValueError, "size limit"):
                client.contract_page("workloads")
        conn.timeout = None
        with self.assertRaisesRegex(ValueError, "positive socket timeout"):
            client.contract_page("workloads")
