import json
import unittest
from http.client import RemoteDisconnected
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyops_postgresql_retirement import KubernetesPostgres, RecoveryArtifact, Refusal
from hyops.authority.models import AuthorityDenial, AuthorityNotReady


OP = "dispatch-" + "a" * 54


class SourceDeleteTests(unittest.TestCase):
    def setUp(self):
        approval = SimpleNamespace(
            namespace="isolated",
            source=SimpleNamespace(name="source", uid="old-uid"),
            guard_name="guard",
            guard_data=lambda operation="": {
                "sourceUID": "old-uid",
                "operation": operation,
            },
        )
        self.pg = KubernetesPostgres(None, None, approval)
        self.pg.sql = Mock(return_value="t")
        self.pg.prepare_fence = Mock()
        self.pg.prepared_fence_held = Mock(return_value=True)
        self.pg.release_fence = Mock()
        self.verify = Mock()

    def run_case(self, responses, failure=None):
        request = Mock(side_effect=responses)
        record = Mock()
        with (
            patch.object(self.pg, "claim_retirement") as claim,
            patch.object(self.pg, "request", request),
            patch("hyops_postgresql_retirement.time.sleep"),
            patch("hyops_postgresql_retirement.time.monotonic", side_effect=[0, 0, 46]),
        ):
            if failure:
                with self.assertRaisesRegex(Refusal, failure):
                    self.pg.retire_source("17", OP, record, self.verify)
            else:
                self.pg.retire_source("17", OP, record, self.verify)
            claim.assert_called_once_with(OP)
        self.verify.assert_called_once_with()
        self.pg.prepare_fence.assert_called_once_with("source-0", "hyops-" + OP)
        if responses[0] == (409, {}):
            self.pg.release_fence.assert_called_once()
        else:
            self.pg.release_fence.assert_not_called()
        delete, *checks = request.call_args_list
        self.assertEqual(delete.args[:2], ("DELETE", self.pg.sets + "/source"))
        self.assertEqual(
            delete.args[2]["preconditions"], {"uid": "old-uid", "resourceVersion": "17"}
        )
        self.assertTrue(all(check.args[0] == "GET" for check in checks))
        return [call.args[0] for call in record.call_args_list]

    def test_lost_response_checks_both_resources_without_resending_delete(self):
        self.assertEqual(
            self.run_case([RemoteDisconnected(), (404, {}), (404, {})]),
            ["claimed", "pending", "confirmed"],
        )

    def test_pending_pod_does_not_confirm_retirement(self):
        self.assertEqual(
            self.run_case([(202, {}), (404, {}), (200, {})], "could not be confirmed"),
            ["claimed", "pending", "unconfirmed"],
        )

    def test_lookup_failure_does_not_confirm_retirement(self):
        self.assertEqual(
            self.run_case([TimeoutError(), TimeoutError()], "could not be confirmed"),
            ["claimed", "pending", "unconfirmed"],
        )

    def test_recreated_source_does_not_confirm_retirement(self):
        self.assertEqual(
            self.run_case(
                [
                    RemoteDisconnected(),
                    (200, {"metadata": {"uid": "new-uid"}}),
                    (404, {}),
                ],
                "could not be confirmed",
            ),
            ["claimed", "pending", "unconfirmed"],
        )

    def test_conflict_is_rejected(self):
        self.assertEqual(
            self.run_case([(409, {})], "refused retirement"),
            ["claimed", "pending", "rejected"],
        )

    def test_existing_attempt_is_never_replaced_by_a_second_send(self):
        with TemporaryDirectory() as directory:
            retained = RecoveryArtifact(Path(directory), "operation", None)
            retained.record_retirement("claimed")
            retained.record_retirement("pending")
            with (
                patch.object(self.pg, "request") as request,
                patch.object(self.pg, "claim_retirement"),
            ):
                with self.assertRaises(FileExistsError):
                    self.pg.retire_source(
                        "17", OP, retained.record_retirement, self.verify
                    )
                request.assert_not_called()
            retained.record_retirement("unconfirmed")
            self.assertEqual(
                json.loads(retained.attempt_path.read_text()), {"state": "unconfirmed"}
            )

    def test_unresolved_guard_blocks_another_operation_before_delete(self):
        record = Mock()
        with patch.object(
            self.pg,
            "request",
            return_value=(200, {"data": self.pg.approval.guard_data("previous")}),
        ) as request:
            with self.assertRaisesRegex(Refusal, "already claimed"):
                self.pg.retire_source("17", OP, record, self.verify)
            request.assert_called_once_with(
                "GET", "/api/v1/namespaces/isolated/configmaps/guard"
            )
            record.assert_not_called()

    def test_losing_the_guard_compare_and_swap_does_not_send_delete(self):
        guard = {
            "data": self.pg.approval.guard_data(),
            "metadata": {"uid": "guard-uid", "resourceVersion": "24"},
        }
        record = Mock()
        with (
            patch.object(
                self.pg, "request", side_effect=[(200, guard), (409, {})]
            ) as request,
            self.assertRaisesRegex(Refusal, "was not acquired"),
        ):
            self.pg.retire_source("17", OP, record, self.verify)
        self.assertEqual(
            [call.args[0] for call in request.call_args_list], ["GET", "PATCH"]
        )
        self.assertEqual(
            request.call_args.args[2],
            [
                {"op": "test", "path": "/metadata/uid", "value": "guard-uid"},
                {"op": "test", "path": "/metadata/resourceVersion", "value": "24"},
                {"op": "test", "path": "/data", "value": guard["data"]},
                {"op": "replace", "path": "/data/operation", "value": OP},
            ],
        )
        record.assert_not_called()

    def test_no_prepared_transactions_does_not_claim_or_send(self):
        self.pg.sql.return_value = "f"
        with (
            patch.object(self.pg, "request") as request,
            self.assertRaises(AuthorityNotReady),
        ):
            self.pg.retire_source("17", OP, Mock(), self.verify)
        request.assert_not_called()
        self.pg.prepare_fence.assert_not_called()

    def test_loss_during_pending_write_is_durably_not_sent(self):
        with TemporaryDirectory() as directory:
            artifact = RecoveryArtifact(Path(directory), OP, None)

            def record(state):
                artifact.record_retirement(state)
                if state == "pending":
                    self.pg.prepared_fence_held.return_value = False

            with (
                patch.object(self.pg, "claim_retirement"),
                patch.object(self.pg, "request") as request,
            ):
                with self.assertRaises(AuthorityNotReady):
                    self.pg.retire_source("17", OP, record, self.verify)
                request.assert_not_called()
            self.verify.assert_called_once_with()
            self.assertEqual(
                json.loads(artifact.attempt_path.read_text()), {"state": "not_sent"}
            )

    def test_final_handoff_change_releases_fence_without_delete(self):
        self.verify.side_effect = AuthorityNotReady(
            "changed", AuthorityDenial.CLIENT_NOT_ON_REPLACEMENT
        )
        record = Mock()
        with (
            patch.object(self.pg, "claim_retirement"),
            patch.object(self.pg, "request") as request,
        ):
            with self.assertRaises(AuthorityNotReady) as refused:
                self.pg.retire_source("17", OP, record, self.verify)
        self.assertEqual(
            refused.exception.denial, AuthorityDenial.CLIENT_NOT_ON_REPLACEMENT
        )
        self.assertEqual(
            [c.args[0] for c in record.call_args_list],
            ["claimed", "pending", "not_sent"],
        )
        self.pg.release_fence.assert_called_once_with("source-0", "hyops-" + OP)
        request.assert_not_called()

    def test_prepare_or_rollback_reply_lost_is_not_an_unknown_delete(self):
        for failure in ("prepare", "rollback"):
            with self.subTest(failure=failure):
                self.pg.prepare_fence.side_effect = (
                    TimeoutError() if failure == "prepare" else None
                )
                self.pg.release_fence.side_effect = TimeoutError()
                self.verify.side_effect = AuthorityNotReady(
                    "changed", AuthorityDenial.CLIENT_NOT_ON_REPLACEMENT
                )
                record = Mock()
                with (
                    patch.object(self.pg, "claim_retirement"),
                    patch.object(self.pg, "request") as request,
                ):
                    with self.assertRaises(
                        TimeoutError if failure == "prepare" else AuthorityNotReady
                    ):
                        self.pg.retire_source("17", OP, record, self.verify)
                    request.assert_not_called()
                self.assertEqual(record.call_args.args, ("not_sent_fence_unconfirmed",))
