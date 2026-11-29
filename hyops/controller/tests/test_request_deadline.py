import errno
import os
import ssl
import subprocess
import sys
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from hyops.controller.request_deadline import worker_client


class WorkerRequestDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=controller-test",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(self.directory / "server.key"),
                "-out",
                str(self.directory / "ca.crt"),
            ],
            check=True,
            capture_output=True,
        )
        self.token = self.directory / "token"
        self.token.write_text("first.token")

    def serve(self, handle):
        class Api(BaseHTTPRequestHandler):
            def do_GET(self):
                handle(self)

            do_PATCH = do_GET

            def log_message(self, *_):
                pass

        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(self.directory / "ca.crt", self.directory / "server.key")
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Api))
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"https://127.0.0.1:{server.server_port}"

    def test_progressing_response_expires_and_next_contract_is_read(self):
        requests = []
        progressed = Event()
        release = Event()
        self.addCleanup(release.set)

        def handle(request):
            requests.append(
                (request.path.rsplit("/", 1)[-1], request.headers["Authorization"])
            )
            request.send_response(200)
            request.end_headers()
            if requests[-1][0] == "slow":
                try:
                    for _ in range(100):
                        request.wfile.write(b" ")
                        if release.wait(0.05):
                            return
                        progressed.set()
                except OSError:
                    return
            request.wfile.write(b'{"ready":true}')

        with worker_client(
            self.serve(handle), self.directory, Event(), timeout=1.5
        ) as client:
            with self.assertRaises(TimeoutError):
                client.read("default", "slow")
            self.assertTrue(progressed.is_set())
            release.set()
            self.token.write_text("second.token")
            self.assertEqual(client.read("default", "healthy"), {"ready": True})
        self.assertEqual(
            requests,
            [("slow", "Bearer first.token"), ("healthy", "Bearer second.token")],
        )

    def test_stop_during_unacknowledged_write_prevents_further_requests(self):
        stop, release = Event(), Event()
        requests = []

        def handle(request):
            request.rfile.read(int(request.headers.get("Content-Length", "0")))
            requests.append(request.command)
            stop.set()
            release.wait(5)

        with worker_client(
            self.serve(handle), self.directory, stop, timeout=10
        ) as client:
            try:
                with self.assertRaises(InterruptedError):
                    client.replace_finalizers("default", "pending", "uid", "1", [])
                with self.assertRaises(InterruptedError):
                    client.read("default", "pending")
            finally:
                release.set()
        self.assertEqual(requests, ["PATCH"])

    def worker_command(self):
        return [
            sys.executable,
            "-m",
            "hyops.controller.worker",
            "--namespace",
            "workloads",
            "--record-namespace",
            "records",
            "--service-account-dir",
            str(self.directory),
            "--api-server",
            "https://127.0.0.1:1",
        ]

    def test_invalid_ca_fails_startup(self):
        (self.directory / "ca.crt").write_text("invalid-ca-marker")
        result = subprocess.run(
            self.worker_command(), capture_output=True, timeout=5, check=False
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"worker startup failed", result.stderr)
        self.assertRegex(result.stderr, rb"(?i)\b(CA|TLS|certificate|SSLError)\b")
        self.assertNotIn(b"invalid-ca-marker", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)

    def assert_interrupts_read(self, path):
        if not hasattr(os, "mkfifo"):
            self.skipTest("worker signal test requires POSIX")
        path.unlink()
        os.mkfifo(path)
        with subprocess.Popen(self.worker_command(), stderr=subprocess.PIPE) as worker:
            try:
                end = time.monotonic() + 5
                while True:
                    try:
                        writer = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                        break
                    except OSError as error:
                        if error.errno != errno.ENXIO or time.monotonic() >= end:
                            raise
                        time.sleep(0.02)
                with os.fdopen(writer, "wb"):
                    worker.terminate()
                    _, stderr = worker.communicate(timeout=3)
                    self.assertEqual(worker.returncode, 0, stderr)
                    self.assertEqual(stderr, b"")
            finally:
                if worker.poll() is None:
                    worker.kill()

    def test_sigterm_interrupts_projected_token_read(self):
        self.assert_interrupts_read(self.token)

    def test_sigterm_interrupts_projected_ca_read(self):
        self.assert_interrupts_read(self.directory / "ca.crt")
