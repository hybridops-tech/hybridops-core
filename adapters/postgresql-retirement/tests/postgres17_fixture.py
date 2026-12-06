import os
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from hyops_postgresql_retirement import Approval, KubernetesPostgres


def approval():
    return Approval.read(Path(__file__).resolve().parents[1] / "approval.example.json")


def docker(*args, data=None):
    return subprocess.run(
        ["docker", *args],
        input=data,
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout.strip()


@unittest.skipUnless(
    os.environ.get("HYOPS_TEST_POSTGRES17") == "1",
    "requires local postgres:17-alpine image",
)
class Postgres17(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.container = docker(
            "run",
            "--pull=never",
            "--rm",
            "-d",
            "--network=none",
            "--log-driver=none",
            "--tmpfs",
            "/var/lib/postgresql/data:size=192m,mode=1777",
            "--user",
            "postgres",
            "--entrypoint",
            "sleep",
            os.environ.get("HYOPS_TEST_POSTGRES17_IMAGE", "postgres:17-alpine"),
            "infinity",
        )
        cls.addClassCleanup(docker, "rm", "-f", cls.container)
        cls.datadir = "/var/lib/postgresql/data/pgdata"
        docker("exec", cls.container, "initdb", "-A", "trust", "-D", cls.datadir)
        docker(
            "exec",
            cls.container,
            "pg_ctl",
            "-D",
            cls.datadir,
            "-w",
            "-l",
            "/tmp/postgres.log",
            "-o",
            "-c max_prepared_transactions=4",
            "start",
        )

    @classmethod
    def psql(cls, statement, user="postgres"):
        return docker(
            "exec",
            "-i",
            cls.container,
            "psql",
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            "127.0.0.1",
            "-U",
            user,
            "-d",
            "postgres",
            "--file=-",
            data=statement,
        )

    def postgres(self, **fields):
        plan = replace(
            approval(), database="postgres", database_user="auditor", **fields
        )
        pg = KubernetesPostgres(None, None, plan)

        def command(pod, *args, stdin=False):
            return ["docker", "exec", *(["-i"] if stdin else []), self.container, *args]

        self.enterContext(patch.object(pg, "_command", side_effect=command))
        return pg
