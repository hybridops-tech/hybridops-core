import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from hyops_postgresql_retirement import (
    AuthorityDenial,
    Handoff,
    KubernetesPostgres,
    state_query,
)
from postgres17_fixture import Postgres17, approval, docker


class HandoffTests(unittest.TestCase):
    def test_source_pod_cannot_be_the_approved_client(self):
        plan = approval()
        with self.assertRaisesRegex(ValueError, "client must survive"):
            replace(plan, client=replace(plan.client, name=f"{plan.source.name}-0"))

    def test_client_owner_must_be_independent_of_source(self):
        plan = approval()
        pg = KubernetesPostgres(None, None, plan)
        replacement = {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "controller": True,
            "name": plan.replacement.name,
            "uid": plan.replacement.uid,
        }
        unrelated = {"kind": "ReplicaSet", "uid": "other"}
        for owners, allowed in (
            ([], True),
            ([replacement], True),
            (
                [{**replacement, "uid": plan.source.uid, "name": plan.source.name}],
                False,
            ),
            ([{"kind": "Pod", "name": f"{plan.source.name}-0"}], False),
            ([unrelated], False),
            ([replacement, unrelated], False),
            ([{**replacement, "controller": False}], False),
        ):
            pod = {"metadata": {"uid": plan.client.uid, "ownerReferences": owners}}
            with (
                self.subTest(owners=owners),
                patch.object(pg, "request", return_value=(200, pod)) as request,
            ):
                self.assertIs(pg.client_survives(), allowed)
                request.assert_called_once_with("GET", f"{pg.pods}/{plan.client.name}")

    def test_unverified_replacement_ownership_blocks_handoff(self):
        plan = approval()
        pg = KubernetesPostgres(None, None, plan)
        obj = {
            "metadata": {
                "uid": plan.replacement.uid,
                "ownerReferences": [{"kind": "Deployment", "uid": "other"}],
            }
        }
        with patch.object(pg, "request", return_value=(200, obj)) as request:
            self.assertEqual(
                Handoff(pg, "test").replacement_live(),
                AuthorityDenial.RESOURCE_IDENTITY_CHANGED,
            )
            request.assert_called_once_with("GET", f"{pg.sets}/{plan.replacement.name}")

    def test_source_volume_auto_deletion_is_not_approved(self):
        plan = approval()
        pg = KubernetesPostgres(None, None, plan)
        resource = {
            "metadata": {
                "uid": plan.source.uid,
                "generation": 1,
                "resourceVersion": "7",
            },
            "spec": {
                "replicas": 1,
                "persistentVolumeClaimRetentionPolicy": {"whenDeleted": "Delete"},
            },
            "status": {"observedGeneration": 1, "replicas": 1, "readyReplicas": 1},
        }
        with patch.object(pg, "request", return_value=(200, resource)) as request:
            self.assertIsNone(pg.statefulset_version(plan.source))
            request.assert_called_once_with("GET", f"{pg.sets}/{plan.source.name}")

    def test_replacement_must_store_the_table_before_rows_are_compared(self):
        plan = approval()
        pg = Mock(spec=KubernetesPostgres)
        pg.approval = plan
        pg.standalone_table.return_value = False
        self.assertEqual(
            Handoff(pg, "test").replacement_live(),
            AuthorityDenial.REPLACEMENT_STATE_MISMATCH,
        )
        pg.standalone_table.assert_called_once_with(f"{plan.replacement.name}-0")
        pg.observe.assert_not_called()
        pg.claim_retirement.assert_not_called()

    def test_source_claims_must_match_the_approved_uids_and_survive(self):
        plan = approval()
        (claim,) = plan.source_claims
        pg = KubernetesPostgres(None, None, plan)
        owner = {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "controller": True,
            "name": plan.source.name,
            "uid": plan.source.uid,
        }
        volume = {"persistentVolumeClaim": {"claimName": claim.name}}
        unowned = {"metadata": {"uid": claim.uid}, "status": {"phase": "Bound"}}
        cases = (
            ([volume], (200, unowned), True),
            ([volume], (404, {}), False),
            ([volume], (403, {}), False),
            ([volume], (200, {**unowned, "metadata": {"uid": "changed"}}), False),
            (
                [volume],
                (
                    200,
                    {
                        **unowned,
                        "metadata": {"uid": claim.uid, "ownerReferences": [owner]},
                    },
                ),
                False,
            ),
            (
                [volume],
                (
                    200,
                    {
                        **unowned,
                        "metadata": {"uid": claim.uid, "deletionTimestamp": "now"},
                    },
                ),
                False,
            ),
            ([volume], (200, {**unowned, "status": {"phase": "Pending"}}), False),
            ([], None, False),
            ([volume, {"ephemeral": {}}], None, False),
            (
                [volume, {"persistentVolumeClaim": {"claimName": "unexpected"}}],
                None,
                False,
            ),
        )
        for volumes, pvc, retained in cases:
            with self.subTest(volumes=volumes, pvc=pvc):
                pod = {
                    "metadata": {"ownerReferences": [owner]},
                    "spec": {"volumes": volumes},
                }
                responses = [(200, pod)]
                if pvc is not None:
                    responses.append(pvc)
                with patch.object(pg, "request", side_effect=responses) as request:
                    self.assertIs(pg.source_storage_retained(), retained)
                    expected = [(("GET", f"{pg.pods}/{plan.source.name}-0"), {})]
                    if pvc is not None:
                        expected.append(
                            (
                                (
                                    "GET",
                                    f"/api/v1/namespaces/{plan.namespace}/persistentvolumeclaims/{claim.name}",
                                ),
                                {},
                            )
                        )
                    self.assertEqual(request.call_args_list, expected)

    def test_unverified_source_storage_refuses_handoff(self):
        plan = approval()
        pg = Mock(spec=KubernetesPostgres)
        pg.approval = plan
        pg.observe.side_effect = [
            (plan.source_database_id, plan.state_digest),
            *((plan.replacement_database_id, plan.state_digest),) * 2,
        ]
        pg.source_client_fence.return_value = "eligible"
        pg.source_storage_retained.return_value = False
        self.assertEqual(
            Handoff(pg, "test").live(), AuthorityDenial.SOURCE_STORAGE_UNVERIFIED
        )
        pg.claim_retirement.assert_not_called()


class PostgresHandoffTests(Postgres17):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.psql("""
            CREATE ROLE reader LOGIN;
            CREATE ROLE auditor LOGIN;
            CREATE SCHEMA billing AUTHORIZATION auditor;
            CREATE TABLE billing.entries (id integer);
            ALTER TABLE billing.entries OWNER TO auditor;
            GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO auditor;
            INSERT INTO billing.entries VALUES (3);
        """)

    def test_session_with_hidden_backend_type_blocks_retirement(self):
        pg = self.postgres(client_login="reader")
        docker(
            "exec",
            "-d",
            self.container,
            "psql",
            "-U",
            "reader",
            "-d",
            "postgres",
            "-c",
            "SELECT pg_sleep(120)",
        )
        for _ in range(40):
            if (
                self.psql(
                    "SELECT count(*) FROM pg_stat_activity WHERE usename='reader' AND backend_type IS NULL",
                    "auditor",
                )
                == "1"
            ):
                break
            time.sleep(0.1)
        else:
            self.fail(
                "restricted auditor did not see the connected reader with masked session details"
            )
        self.psql("ALTER ROLE reader NOLOGIN")
        self.assertEqual(
            pg.source_client_fence("old-0"), AuthorityDenial.SOURCE_CLIENTS_PRESENT
        )
        self.psql(
            "SELECT pg_terminate_backend(pid, 4000) FROM pg_stat_activity WHERE usename='reader'"
        )
        self.assertEqual(pg.source_client_fence("old-0"), "eligible")

    def test_foreign_table_with_matching_rows_is_not_a_local_replacement(self):
        self.psql("""
            CREATE EXTENSION postgres_fdw;
            CREATE SERVER loopback FOREIGN DATA WRAPPER postgres_fdw OPTIONS (host '127.0.0.1', dbname 'postgres');
            CREATE USER MAPPING FOR auditor SERVER loopback OPTIONS (user 'postgres', password_required 'false');
            CREATE SCHEMA replacement AUTHORIZATION auditor;
            CREATE FOREIGN TABLE replacement.entries (id integer)
              SERVER loopback OPTIONS (schema_name 'billing', table_name 'entries');
            GRANT SELECT ON replacement.entries TO auditor;
        """)
        self.assertEqual(
            self.psql(state_query("billing", "entries"), "auditor"),
            self.psql(state_query("replacement", "entries"), "auditor"),
        )
        self.assertFalse(
            self.postgres(schema="replacement", table="entries").standalone_table(
                "new-0"
            )
        )
        self.assertTrue(
            self.postgres(schema="billing", table="entries").standalone_table("old-0")
        )

    def test_empty_table_digest_binds_column_name_type_namespace_and_modifier(self):
        self.psql("""
            CREATE TYPE public.empty_type AS ENUM ('ok');
            CREATE TYPE billing.empty_type AS ENUM ('ok');
            CREATE TABLE billing.empty (code varchar(2));
        """)
        query = state_query("billing", "empty")
        observations = {self.psql(query)}
        for ddl in (
            "RENAME COLUMN code TO label",
            "ALTER COLUMN label TYPE varchar(4)",
            "ALTER COLUMN label TYPE text",
            "ALTER COLUMN label TYPE public.empty_type USING NULL",
            "ALTER COLUMN label TYPE billing.empty_type USING NULL",
        ):
            self.psql(f"ALTER TABLE billing.empty {ddl}")
            observed = self.psql(query)
            self.assertNotIn(observed, observations)
            observations.add(observed)
