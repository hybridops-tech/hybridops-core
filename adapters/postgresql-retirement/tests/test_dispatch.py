import json
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from hyops_postgresql_retirement import dispatch, retirement_contract
from postgres17_fixture import approval

from hyops.controller.binding import record_names
from hyops.controller.tests.test_terminal import TerminalFixture


class RetirementReportTests(TerminalFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.plan = approval()
        self.obj = retirement_contract("run", self.plan)
        self.uid = str(uuid4())
        self.obj["metadata"].update(uid=self.uid, generation=1, resourceVersion="1")
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.pg = self.enterContext(
            patch("hyops_postgresql_retirement.KubernetesPostgres", autospec=True)
        ).return_value
        self.pg.approval = self.plan
        self.pg.statefulset_version.return_value = "17"
        self.pg.fence.return_value = nullcontext(lambda: True)
        self.pg.standalone_table.return_value = True
        self.pg.source_client_fence.return_value = "eligible"
        self.pg.source_storage_retained.return_value = True
        self.pg.execute.return_value = "fixture table dump"

        def observe(pod, **kwargs):
            system = (
                self.plan.source_database_id
                if pod == self.plan.source.name + "-0"
                else self.plan.replacement_database_id
            )
            return system, self.plan.state_digest

        self.pg.observe.side_effect = observe

    def run_job(self):
        return dispatch(
            self.client,
            None,
            self.plan,
            "run",
            self.root,
            "revision",
            request_uid=self.uid,
        )

    def test_capture_failure_does_not_advertise_an_archive(self):
        self.pg.standalone_table.return_value = False
        report = self.run_job()
        self.assertEqual(report["status"], "failed")
        self.assertIsNone(report["artifact"])
        self.assertEqual(list(self.root.glob("*.sql")), [])
        self.pg.retire_source.assert_not_called()

    def test_success_identifies_the_published_file_and_authority(self):
        report = self.run_job()
        self.assertEqual(report["status"], "succeeded")
        self.assertEqual(
            (self.root / report["artifact"]).read_text(), "fixture table dump"
        )
        terminal = self.objects[
            self.plan.contract_namespace, record_names(self.uid).terminal
        ]
        stage = json.loads(terminal["data"]["terminal.json"])["stages"][-1]
        identity = stage["authority_receipt"]["provider_identity"]
        self.assertEqual(identity["distribution"], "hyops-postgresql-retirement")
        self.assertEqual(identity["version"], stage["adapter"]["version"])
        self.assertEqual(identity["entry_point"], "hyops_postgresql_retirement:Handoff")
