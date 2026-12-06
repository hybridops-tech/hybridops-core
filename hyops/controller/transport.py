"""Direct HTTPS transport using a projected Kubernetes service account."""

from __future__ import annotations

import re
import ssl
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit

from .client import ContractClient

_ORIGIN = re.compile(r"https://(?:[A-Za-z0-9.-]+|\[[A-Fa-f0-9:.]+\])(?::[0-9]+)?/?")
_TOKEN = re.compile(rb"[A-Za-z0-9._~+/-]+=*")
_TOKEN_LIMIT = 64 * 1024


class _BearerConnection(HTTPSConnection):
    def __init__(self, host: str, port: int, context: ssl.SSLContext, token: bytes):
        super().__init__(host, port, context=context, timeout=10)
        self._authorization = b"Bearer " + token

    def putrequest(self, *args, **kwargs):
        super().putrequest(*args, **kwargs)
        self.putheader("Authorization", self._authorization)


def service_account_client(
    api_server: str, service_account_dir: Path
) -> ContractClient:
    if not _ORIGIN.fullmatch(api_server):
        raise ValueError("expected a Kubernetes HTTPS API origin")
    try:
        endpoint = urlsplit(api_server)
        port = endpoint.port if endpoint.port is not None else 443
    except ValueError:
        raise ValueError("invalid Kubernetes API origin") from None
    if not endpoint.hostname or not port:
        raise ValueError("invalid Kubernetes API origin")
    host = endpoint.hostname
    directory = Path(service_account_dir)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=directory / "ca.crt")

    def connect() -> HTTPSConnection:
        with (directory / "token").open("rb") as stream:
            raw = stream.read(_TOKEN_LIMIT + 1)
        token = raw.removesuffix(b"\n")
        if len(raw) > _TOKEN_LIMIT or not _TOKEN.fullmatch(token):
            raise ValueError("invalid projected service account token")
        return _BearerConnection(host, port, context, token)

    return ContractClient(connect)
