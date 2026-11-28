import unittest
from threading import Event
from unittest.mock import Mock, call, patch

from hyops.controller.references import ReferenceBindingError
from hyops.controller.worker import run


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.stop = Event()
        self.reconcile = self.enterContext(patch("hyops.controller.worker.reconcile"))

    def passes(self, count=1):
        def pause(_interval):
            nonlocal count
            count -= 1
            if count == 0:
                self.stop.set()

        with patch.object(self.stop, "wait", side_effect=pause) as wait:
            run(self.client, "labs", "records", 30, self.stop)
        return wait.call_args_list

    def test_unresolved_contract_does_not_starve_next_page(self):
        self.client.contract_page.side_effect = [
            (("blocked", "valid"), "next"),
            (("later",), ""),
        ]
        self.reconcile.side_effect = [
            ReferenceBindingError("DispatchClaimMissing"),
            False,
            True,
        ]
        with self.assertLogs("hyops.controller.worker", level="INFO") as logs:
            self.assertEqual(self.passes(), [call(30)])
        self.assertEqual(
            self.reconcile.call_args_list,
            [
                call(self.client, "labs", name, record_namespace="records")
                for name in ("blocked", "valid", "later")
            ],
        )
        self.assertIn("DispatchClaimMissing", logs.output[0])
        self.assertEqual(len(logs.output), 2)

    def test_list_failure_waits_and_restarts_from_first_page(self):
        self.client.contract_page.side_effect = [
            ((), "expired"),
            OSError("private detail"),
            (("new",), ""),
        ]
        with self.assertLogs("hyops.controller.worker", level="WARNING") as logs:
            self.assertEqual(self.passes(2), [call(30), call(30)])
        self.assertEqual(
            self.client.contract_page.call_args_list,
            [
                call("labs", ""),
                call("labs", "expired"),
                call("labs", ""),
            ],
        )
        self.reconcile.assert_called_once_with(
            self.client, "labs", "new", record_namespace="records"
        )
        self.assertNotIn("private detail", str(logs.output))

    def test_cursor_cycle_stops_pass(self):
        self.client.contract_page.side_effect = [((), "a"), ((), "b"), ((), "a")]
        with self.assertLogs("hyops.controller.worker", level="WARNING"):
            self.assertEqual(self.passes(), [call(30)])
        self.assertEqual(self.client.contract_page.call_count, 3)

    def test_stop_does_not_start_next_item(self):
        self.client.contract_page.return_value = (("first", "second"), "")
        self.reconcile.side_effect = lambda *_args, **_kwargs: self.stop.set()
        run(self.client, "labs", "records", 30, self.stop)
        self.reconcile.assert_called_once()
        self.client.contract_page.assert_called_once_with("labs", "")

    def test_drains_snapshot_before_slow_reconciliation(self):
        self.client.contract_page.side_effect = [(("first",), "next"), (("last",), "")]

        def reconcile_after_list(*_args, **_kwargs):
            self.assertEqual(self.client.contract_page.call_count, 2)

        self.reconcile.side_effect = reconcile_after_list
        self.passes()
        self.assertEqual(self.reconcile.call_count, 2)

    def test_invalid_configuration_makes_no_api_request(self):
        for namespace, records, interval in [
            ("labs", "labs", 30),
            ("labs/prod", "records", 30),
            ("labs", "bad_ns", 30),
            ("labs", "records", 0),
            ("labs", "records", 3601),
        ]:
            with self.subTest(namespace=namespace, records=records, interval=interval):
                with self.assertRaises(ValueError):
                    run(self.client, namespace, records, interval, self.stop)
        self.client.contract_page.assert_not_called()
