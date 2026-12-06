import ssl
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hyops.controller.transport import service_account_client


class ProjectedTransportTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    def client(self, server):
        with patch.object(ssl.SSLContext, "load_verify_locations") as load:
            client = service_account_client(server, self.directory)
        load.assert_called_once_with(cafile=self.directory / "ca.crt")
        return client

    def test_rotated_token_is_used_on_next_connection(self):
        token = self.directory / "token"
        client = self.client("https://[::1]:6443/")
        for value in (b"first.token", b"new.token"):
            new_file = self.directory / "updated"
            new_file.write_bytes(value + b"\n")
            new_file.replace(token)
            connection = client.connect()
            self.assertEqual((connection.host, connection.port), ("::1", 6443))
            self.assertEqual(connection.timeout, 10)
            self.assertTrue(connection._context.check_hostname)
            self.assertEqual(connection._context.verify_mode, ssl.CERT_REQUIRED)
            self.assertFalse(connection._context.get_ca_certs())
            with patch.object(connection, "send") as send:
                connection.request("GET", "/version")
            self.assertIn(
                b"Authorization: Bearer " + value, send.call_args.args[0].split(b"\r\n")
            )

    def test_invalid_token_is_rejected_without_echoing_its_bytes(self):
        client = self.client("https://kubernetes.default.svc")
        for value in (b"", b"secret\r\nX: x", b" secret", b"\xff", b"a" * 65537):
            with self.subTest(length=len(value)):
                (self.directory / "token").write_bytes(value)
                with self.assertRaisesRegex(
                    ValueError, "^invalid projected service account token$"
                ):
                    client.connect()

    def test_invalid_endpoint_never_reads_credentials(self):
        for server in (
            "http://api",
            "https://",
            "https://user:password@api",
            "https://api/path",
            "https://api?token=secret",
            "https://api#fragment",
            "https://api\n",
            "https://api:65536",
            "https://api:0",
            "https://[bad::face::]",
        ):
            with (
                self.subTest(server=server),
                self.assertRaisesRegex(ValueError, "Kubernetes"),
            ):
                service_account_client(server, self.directory)

    def test_missing_or_invalid_ca_has_no_fallback(self):
        with self.assertRaises(FileNotFoundError):
            service_account_client("https://kubernetes.default.svc", self.directory)
        (self.directory / "ca.crt").write_bytes(b"not a certificate")
        with self.assertRaises(ssl.SSLError):
            service_account_client("https://kubernetes.default.svc", self.directory)
