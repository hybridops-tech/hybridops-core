"""Token-authenticated clients for the disposable kind API server."""

import base64
import json
import ssl
from contextlib import closing
from http.client import HTTPSConnection
from urllib.parse import urlsplit

from continuity_cluster import kubectl
from hyops.controller.client import ContractClient


class _BearerConnection(HTTPSConnection):
    def __init__(self, endpoint, context, token):
        super().__init__(endpoint.hostname, endpoint.port, context=context, timeout=10)
        self._token = token

    def putrequest(self, *args, **kwargs):
        super().putrequest(*args, **kwargs)
        self.putheader("Authorization", f"Bearer {self._token}")


class _Identity:
    def __init__(self, connect):
        self._connect = connect

    def client(self):
        return ContractClient(self._connect)

    def request(self, method, path, payload=None, *, content_type="application/json"):
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = content_type
        with closing(self._connect()) as connection:
            connection.request(method, path, body=body, headers=headers)
            with connection.getresponse() as response:
                return response.status, json.load(response)


def identity(namespace, name):
    cluster = ".clusters[0].cluster"
    server, ca = kubectl(
        namespace,
        "config",
        "view",
        "--minify",
        "--raw",
        "-o",
        f'jsonpath={{{cluster}.server}}{{"\\n"}}{{{cluster}.certificate-authority-data}}',
    ).splitlines()
    endpoint = urlsplit(server)
    if endpoint.scheme != "https" or endpoint.hostname not in {
        "127.0.0.1",
        "::1",
        "localhost",
    }:
        raise ValueError("expected the disposable cluster's local HTTPS endpoint")
    pem = base64.b64decode(ca, validate=True).decode("ascii")
    context = ssl.create_default_context(cadata=pem)
    token = kubectl(namespace, "create", "token", name, "--duration=10m").strip()
    return _Identity(lambda: _BearerConnection(endpoint, context, token))
