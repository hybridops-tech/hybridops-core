"""Process transport checks with a disposable local peer."""

import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from hyops.authority.models import AuthorityProviderIdentity, AuthorityReceipt
from hyops.continuity import AdapterRequest, EvidenceIdentity, RecoveryRequest
from hyops.controller.process_adapter import AdapterProcessError, open_process_adapter


PEER = dedent(r"""
    import json
    import os
    import sys
    import time
    from pathlib import Path

    fault, trace = sys.argv[1], Path(sys.argv[2])
    for line in sys.stdin:
        req = json.loads(line)
        method = req["method"]
        with trace.open("a", encoding="ascii") as stream:
            stream.write(json.dumps([method, os.getpid()]) + "\n")
        if method == "describe":
            result = {
                "identity": {
                    "name": "other" if fault == "identity" else "recorder",
                    "distribution": "recorder",
                    "version": "1.2.3",
                    "revision": "fixture",
                    "contract_version": "2" if fault == "contract" else "1",
                },
                "operations": ["record", "clear"],
                "destructive_operations": [],
                "owned_cleanup": [["record", "clear"]],
            }
        elif method == "admit":
            result = {"allowed": True, "reason_code": ""}
        elif method == "recover":
            result = {
                "succeeded": req["params"]["recovery_operation"] == "clear",
                "reason_code": "",
            }
        else:
            if fault == "exit":
                print("private-diagnostic", file=sys.stderr, flush=True)
                sys.exit(2)
            if fault == "oversize":
                print(" " * (1024 * 1024), flush=True)
                break
            if fault == "trickle":
                for _ in range(100):
                    print(" ", end="", flush=True)
                    time.sleep(0.03)
                break
            if fault == "silent":
                time.sleep(10)
            if fault == "malformed":
                print("private-diagnostic", flush=True)
                break
            if fault == "duplicate":
                print('{"id":2,"id":2,"version":1,"result":{}}', flush=True)
                break
            result = {
                "outputs": {
                    "args": req["params"],
                    "inherited": os.getenv("HYOPS_TEST_ADAPTER_SECRET"),
                },
                "evidence": [{
                    "name": "record", "role": "report", "digest": "sha256:" + "a" * 64
                }],
            }
        version = 2 if fault == "wire" else 1
        sequence = req["id"] + 1 if fault == "sequence" and method != "describe" else req["id"]
        print(json.dumps({"version": version, "id": sequence, "result": result}), flush=True)
""")


@unittest.skipUnless(os.name == "posix", "process adapter transport requires POSIX")
class ProcessAdapterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.trace = self.root / "requests"
        self.request = AdapterRequest("op-1", "prepare", "record", {"value": [1, 2]})

    def open(self, fault="", *, timeout=3):
        return open_process_adapter(
            "recorder",
            (sys.executable, "-I", "-c", PEER, fault, str(self.trace)),
            timeout=timeout,
        )

    def assert_stopped(self, methods):
        events = [json.loads(line) for line in self.trace.read_text().splitlines()]
        self.assertEqual([method for method, _ in events], methods)
        (pid,) = {pid for _, pid in events}
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    def test_uses_one_process_and_preserves_typed_results(self):
        authority = AuthorityReceipt(
            "scope",
            "preserve",
            "test",
            AuthorityProviderIdentity("direct", "test", "1", "test:gate"),
            "ready",
            "fixture",
        )
        request = AdapterRequest(
            "op-1", "prepare", "record", {"value": [1, 2]}, authority
        )
        with (
            patch.dict(os.environ, {"HYOPS_TEST_ADAPTER_SECRET": "parent-only"}),
            self.open() as adapter,
        ):
            self.assertEqual(adapter.identity.version, "1.2.3")
            self.assertEqual(adapter.operations, {"record", "clear"})
            self.assertEqual(adapter.owned_cleanup, {("record", "clear")})
            self.assertTrue(adapter.admit(request).allowed)
            result = adapter.execute(request)
            self.assertEqual(result.outputs["args"]["inputs"]["value"], (1, 2))
            self.assertEqual(
                result.outputs["args"]["authority_receipt"], authority.to_evidence()
            )
            self.assertIsNone(result.outputs["inherited"])
            self.assertEqual(
                result.evidence,
                (EvidenceIdentity("record", "report", "sha256:" + "a" * 64),),
            )
            self.assertTrue(
                adapter.recover(
                    RecoveryRequest("op-1", "prepare", "record", "clear", {}, {})
                ).succeeded
            )
        with self.assertRaisesRegex(
            AdapterProcessError, "^adapter_process_unavailable$"
        ):
            adapter.admit(request)
        self.assert_stopped(["describe", "admit", "execute", "recover"])

    def test_incompatible_descriptions_cannot_open(self):
        for fault, reason in (
            ("identity", "adapter_identity_mismatch"),
            ("contract", "unsupported_adapter_contract"),
            ("wire", "unsupported_adapter_wire_version"),
        ):
            with self.subTest(fault=fault):
                self.trace.unlink(missing_ok=True)
                with self.assertRaisesRegex(AdapterProcessError, f"^{reason}$"):
                    with self.open(fault):
                        self.fail("incompatible peer was opened")
                self.assert_stopped(["describe"])

    def test_invalid_replies_close_the_process(self):
        for fault, reason in (
            ("exit", "adapter_process_exited"),
            ("oversize", "adapter_reply_too_large"),
            ("malformed", "adapter_invalid_message"),
            ("duplicate", "adapter_invalid_message"),
            ("sequence", "adapter_invalid_reply"),
        ):
            with self.subTest(fault=fault):
                self.trace.unlink(missing_ok=True)
                with self.open(fault) as adapter:
                    with self.assertRaisesRegex(AdapterProcessError, f"^{reason}$"):
                        adapter.execute(self.request)
                    with self.assertRaisesRegex(
                        AdapterProcessError, "^adapter_process_unavailable$"
                    ):
                        adapter.execute(self.request)
                self.assert_stopped(["describe", "execute"])

    def test_trickling_reply_hits_deadline_without_replay(self):
        with self.open("trickle", timeout=0.75) as adapter:
            with self.assertRaisesRegex(
                AdapterProcessError, "^adapter_request_timeout$"
            ):
                adapter.execute(self.request)
            self.assert_stopped(["describe", "execute"])
            with self.assertRaisesRegex(
                AdapterProcessError, "^adapter_process_unavailable$"
            ):
                adapter.execute(self.request)

    def test_context_exit_cancels_a_silent_exchange(self):
        with ThreadPoolExecutor(max_workers=1) as executor:
            with self.open("silent", timeout=15) as adapter:
                active = executor.submit(adapter.execute, self.request)
                deadline = monotonic() + 3
                while len(self.trace.read_text().splitlines()) < 2:
                    if monotonic() >= deadline:
                        self.fail("peer did not receive execute")
                    sleep(0.01)
                with self.assertRaisesRegex(
                    AdapterProcessError, "^adapter_process_busy$"
                ):
                    adapter.admit(self.request)
                closing = monotonic()
            self.assertLess(monotonic() - closing, 3)
            with self.assertRaisesRegex(
                AdapterProcessError, "^adapter_process_unavailable$"
            ):
                active.result(timeout=3)
        self.assert_stopped(["describe", "execute"])

    def check_deferred_reap(self, *, interrupted):
        waiting, release, reaped = Event(), Event(), Event()
        original_wait = subprocess.Popen.wait

        def delayed_wait(process):
            waiting.set()
            release.wait(5)
            code = original_wait(process)
            reaped.set()
            return code

        with (
            patch.object(subprocess.Popen, "wait", delayed_wait),
            patch("hyops.controller.process_adapter._SHUTDOWN_TIMEOUT", 0.1),
            patch(
                "hyops.controller.process_adapter.os.killpg", wraps=os.killpg
            ) as kill,
        ):
            scope = self.open()
            adapter = scope.__enter__()
            try:
                if interrupted:

                    def interrupt(_timeout):
                        self.assertTrue(waiting.wait(3))
                        raise KeyboardInterrupt

                    with (
                        patch.object(
                            adapter._owner._finished, "wait", side_effect=interrupt
                        ),
                        self.assertRaises(KeyboardInterrupt),
                    ):
                        scope.__exit__(None, None, None)
                else:
                    with self.assertRaisesRegex(
                        AdapterProcessError, "^adapter_shutdown_timeout$"
                    ):
                        scope.__exit__(None, None, None)
                self.assertTrue(waiting.wait(3))
                self.assertFalse(reaped.is_set())
                with self.assertRaisesRegex(
                    AdapterProcessError, "^adapter_process_unavailable$"
                ):
                    adapter.execute(self.request)
            finally:
                release.set()
            self.assertTrue(reaped.wait(3))
            adapter.close()
            kill.assert_called_once()
        self.assert_stopped(["describe"])

    def test_shutdown_timeout_preserves_reaping(self):
        self.check_deferred_reap(interrupted=False)

    def test_interrupted_shutdown_preserves_reaping(self):
        self.check_deferred_reap(interrupted=True)

    def test_timed_out_start_reaps_late_child(self):
        release, reaped = Event(), Event()
        original_spawn = subprocess.Popen
        original_wait = original_spawn.wait
        pids = []

        def delayed_spawn(*args, **kwargs):
            release.wait(5)
            child = original_spawn(*args, **kwargs)
            pids.append(child.pid)
            return child

        def observed_wait(process):
            code = original_wait(process)
            reaped.set()
            return code

        with (
            patch.object(original_spawn, "wait", observed_wait),
            patch("hyops.controller.process_adapter.subprocess.Popen", delayed_spawn),
            patch("hyops.controller.process_adapter._SHUTDOWN_TIMEOUT", 0.1),
        ):
            try:
                with self.assertRaisesRegex(
                    AdapterProcessError, "^adapter_start_timeout$"
                ):
                    with self.open(timeout=0.5):
                        self.fail("delayed child was opened")
            finally:
                release.set()
            self.assertTrue(reaped.wait(3))
        (pid,) = pids
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        self.assertFalse(self.trace.exists())

    def test_oversized_request_never_reaches_the_peer(self):
        request = AdapterRequest("op-1", "prepare", "record", {"data": "x" * 1048576})
        with self.open() as adapter:
            with self.assertRaisesRegex(
                AdapterProcessError, "^adapter_request_too_large$"
            ):
                adapter.execute(request)
        self.assert_stopped(["describe"])

    def test_interrupted_exchange_cannot_reuse_the_process(self):
        with self.open() as adapter:
            receive = adapter._read_frame

            def interrupted(deadline):
                receive(deadline)
                raise KeyboardInterrupt

            with (
                patch.object(adapter, "_read_frame", side_effect=interrupted),
                self.assertRaises(KeyboardInterrupt),
            ):
                adapter.execute(self.request)
            with self.assertRaisesRegex(
                AdapterProcessError, "^adapter_process_unavailable$"
            ):
                adapter.execute(self.request)
        self.assert_stopped(["describe", "execute"])

    def test_unavailable_executable_reports_a_classified_failure(self):
        with self.assertRaisesRegex(AdapterProcessError, "^adapter_start_failed$"):
            with open_process_adapter("recorder", (str(self.root / "not-installed"),)):
                self.fail("missing executable was opened")
