import subprocess
from dataclasses import replace
from unittest.mock import Mock

from hyops_postgresql_retirement import Refusal
from postgres17_fixture import Postgres17, docker

from hyops.authority.models import AuthorityDenial, AuthorityNotReady


class PreparedFenceTests(Postgres17):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.psql("""
            CREATE ROLE auditor LOGIN;
            CREATE TABLE public.entries (id integer);
            ALTER TABLE public.entries OWNER TO auditor;
            GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO auditor;
        """)
        cls.source_id = cls.psql("SELECT system_identifier FROM pg_control_system()")

    def test_prepared_fence_blocks_writes_after_disconnect_and_database_restart(self):
        pg = self.postgres(
            schema="public", table="entries", source_database_id=self.source_id
        )
        gid = "hyops-dispatch-" + "a" * 54
        pod = "old-0"
        pg.prepare_fence(pod, gid)
        self.addCleanup(pg.release_fence, pod, gid)

        def assert_fenced():
            self.assertTrue(pg.prepared_fence_held(pod, gid))
            with self.assertRaises(subprocess.CalledProcessError) as err:
                self.psql(
                    "SET lock_timeout = '300ms'; INSERT INTO public.entries VALUES (1)"
                )
            self.assertIn("lock timeout", err.exception.stderr)

        assert_fenced()
        docker(
            "exec",
            self.container,
            "pg_ctl",
            "-D",
            self.datadir,
            "-l",
            "/tmp/postgres.log",
            "-m",
            "fast",
            "-w",
            "restart",
        )
        assert_fenced()

        pg.release_fence(pod, gid)
        self.assertFalse(pg.prepared_fence_held(pod, gid))
        self.assertEqual(
            self.psql("INSERT INTO public.entries VALUES (1) RETURNING id"), "1"
        )

    def test_wrong_source_identity_leaves_no_prepared_fence(self):
        pg = self.postgres(
            schema="public", table="entries", source_database_id=self.source_id
        )
        pg.approval = replace(pg.approval, source_database_id="42")
        gid = "hyops-dispatch-" + "b" * 54
        with self.assertRaises(Refusal):
            pg.prepare_fence("old-0", gid)
        self.assertEqual(self.psql("SELECT count(*) FROM pg_prepared_xacts"), "0")

    def test_full_pool_refuses_before_claim_or_delete(self):
        self.psql("CREATE TABLE public.slot_test (id integer)")
        pg = self.postgres(
            schema="public", table="entries", source_database_id=self.source_id
        )
        pg.request = Mock()
        record, verify = Mock(), Mock()
        for slot in range(4):
            self.psql(
                f"BEGIN; INSERT INTO public.slot_test VALUES ({slot}); "
                f"PREPARE TRANSACTION 'slot-{slot}';"
            )
            self.addCleanup(self.psql, f"ROLLBACK PREPARED 'slot-{slot}';")
        with self.assertRaises(AuthorityNotReady) as refusal:
            pg.retire_source("17", "dispatch-" + "c" * 54, record, verify)
        self.assertEqual(
            refusal.exception.denial, AuthorityDenial.SOURCE_FENCE_CAPACITY_UNAVAILABLE
        )
        pg.request.assert_not_called()
        record.assert_not_called()
        verify.assert_not_called()
        self.assertEqual(self.psql("SELECT count(*) FROM pg_prepared_xacts"), "4")
