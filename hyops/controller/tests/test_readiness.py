import unittest
from contextlib import closing
from http.client import HTTPConnection
from socket import AF_INET6, SOCK_STREAM, create_connection, has_ipv6, socket
from threading import Event
from unittest.mock import patch

from hyops.controller.readiness import readiness_server


class ReadinessTests(unittest.TestCase):
    def test_probe_tracks_discovery_without_returning_workload_data(self):
        ready = Event()
        with readiness_server(0, ready) as port:

            def request(path, method="GET"):
                with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                    conn.request(method, path)
                    with conn.getresponse() as response:
                        return response.status, response.read()

            self.assertEqual(request("/readyz"), (503, b""))
            ready.set()
            self.assertEqual(request("/readyz"), (200, b""))
            self.assertEqual(request("/"), (404, b""))
            self.assertEqual(request("/readyz", "POST"), (501, b""))
            ready.clear()
            self.assertEqual(request("/readyz"), (503, b""))

        with self.assertRaises(ConnectionError):
            request("/readyz")

    def test_disabled_probe_does_not_bind(self):
        with patch("hyops.controller.readiness.HTTPServer") as server:
            with readiness_server(None, Event()) as port:
                self.assertIsNone(port)
            server.assert_not_called()

    def test_default_bind_is_loopback_only(self):
        with readiness_server(0, Event()) as port:
            with self.assertRaises(OSError):
                with create_connection(("127.0.0.2", port), timeout=1):
                    pass

    def test_rejects_names_and_unspecified_addresses(self):
        for host in ("localhost", "0.0.0.0", "::"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                with readiness_server(0, Event(), host=host):
                    self.fail("bound unexpected address")

    @unittest.skipUnless(has_ipv6, "IPv6 not available")
    def test_ipv6_loopback(self):
        with socket(AF_INET6, SOCK_STREAM) as check:
            try:
                check.bind(("::1", 0))
            except OSError:
                self.skipTest("IPv6 loopback is unavailable")
        with readiness_server(0, Event(), host="::1") as port:
            with closing(HTTPConnection("::1", port, timeout=2)) as conn:
                conn.request("GET", "/readyz")
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 503)

    def test_incomplete_request_is_closed(self):
        with readiness_server(0, Event()) as port:
            with create_connection(("127.0.0.1", port), timeout=5) as pending:
                pending.sendall(b"GET /readyz HTTP/1.1\r\n")
                self.assertEqual(pending.recv(1), b"")
