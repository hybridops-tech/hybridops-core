"""HTTP readiness probe for the worker's latest contract discovery."""

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from ipaddress import ip_address
from socket import AF_INET, AF_INET6, SHUT_RDWR
from threading import Event, Thread, Timer


@contextmanager
def readiness_server(
    port: int | None, ready: Event, *, host: str = "127.0.0.1"
) -> Iterator[int | None]:
    if port is None:
        yield None
        return
    if not 0 <= port <= 65535:
        raise ValueError("readiness port must be between 0 and 65535")
    try:
        address = ip_address(host)
    except ValueError:
        raise ValueError("expected a numeric readiness address") from None
    if address.is_unspecified or address.is_multicast:
        raise ValueError("expected a unicast readiness address")

    class ProbeServer(HTTPServer):
        address_family = AF_INET if address.version == 4 else AF_INET6

    class Probe(BaseHTTPRequestHandler):
        def handle(self):
            def expire():
                with suppress(OSError):
                    self.connection.shutdown(SHUT_RDWR)

            # A partial request must not monopolise the single listener.
            deadline = Timer(2, expire)
            deadline.start()
            try:
                with suppress(OSError):
                    super().handle()
            finally:
                deadline.cancel()
                deadline.join()

        def do_GET(self):
            if self.path != "/readyz":
                self.send_error(404)
                return
            self._reply(200 if ready.is_set() else 503)

        def send_error(self, code, message=None, explain=None):
            self.close_connection = True
            self._reply(code)

        def _reply(self, status):
            self.send_response_only(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with ProbeServer((str(address), port), Probe) as server:
        thread = Thread(target=server.serve_forever, args=(0.1,), name="readiness")
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
