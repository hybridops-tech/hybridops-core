"""Token-authenticated clients for the disposable kind API server."""

import base64
import json
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from continuity_cluster import kubectl
from hyops.controller.transport import service_account_client


class _Identity:
    def __init__(self, server, directory):
        self.server = server
        self._client = service_account_client(server, directory)

    def client(self):
        return self._client

    def request(self, method, path, payload=None, *, content_type="application/json"):
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = content_type
        with closing(self._client.connect()) as connection:
            connection.request(method, path, body=body, headers=headers)
            with connection.getresponse() as response:
                return response.status, json.load(response)


def identity(namespace, name, directory):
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
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise ValueError("expected a private service account fixture directory")
    with (directory / "ca.crt").open("xb") as trust:
        trust.write(base64.b64decode(ca, validate=True))
    token = kubectl(namespace, "create", "token", name, "--duration=10m").strip()
    with (directory / "token").open("x", encoding="ascii") as credential:
        credential.write(token)
    return _Identity(server, directory)
