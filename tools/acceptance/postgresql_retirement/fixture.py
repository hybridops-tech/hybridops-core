"""Synthetic workload for the packaged retirement replay."""

from secrets import token_hex

POSTGRES = (
    "docker.io/library/postgres@sha256:"
    "f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73"
)
NAMESPACE = "retirement-replay"
DATABASE = "replay"
SCHEMA = "workload"
TABLE = "items"
AUDITOR = "auditor"
READER = "reader"
SOURCE = "source"
REPLACEMENT = "replacement"
CLIENT = "reader"
SERVICE = "database"
SOURCE_CLAIM = f"data-{SOURCE}-0"


def resource(kind, name, namespace=None, *, api="v1", **fields):
    metadata = {"name": name}
    if namespace:
        metadata["namespace"] = namespace
    return {"apiVersion": api, "kind": kind, "metadata": metadata, **fields}


def claim_spec():
    return {
        "accessModes": ["ReadWriteOnce"],
        "resources": {"requests": {"storage": "96Mi"}},
    }


def selector(name):
    return {"database": name}


def container(**env):
    return {
        "name": "postgresql",
        "image": POSTGRES,
        "env": [{"name": name, "value": value} for name, value in env.items()],
    }


def database(name, admin_password, auditor_password):
    labels = selector(name)
    postgres = container(
        POSTGRES_USER="postgres",
        POSTGRES_DB=DATABASE,
        POSTGRES_PASSWORD=admin_password,
        PGPASSWORD=auditor_password,
    )
    postgres.update(
        args=[
            "postgres",
            "-c",
            "max_prepared_transactions=4",
            "-c",
            "shared_buffers=24MB",
        ],
        readinessProbe={"exec": {"command": ["pg_isready", "-h", "127.0.0.1"]}},
        volumeMounts=[{"name": "data", "mountPath": "/var/lib/postgresql/data"}],
    )
    return resource(
        "StatefulSet",
        name,
        NAMESPACE,
        api="apps/v1",
        spec={
            "replicas": 1,
            "serviceName": SERVICE,
            "selector": {"matchLabels": labels},
            "volumeClaimTemplates": [
                {"metadata": {"name": "data"}, "spec": claim_spec()}
            ],
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "automountServiceAccountToken": False,
                    "containers": [postgres],
                },
            },
        },
    )


def workload():
    admin, auditor, reader = (token_hex(24) for _ in range(3))
    client = container(
        PGHOST=SERVICE,
        PGUSER=READER,
        PGPASSWORD=reader,
        PGDATABASE=DATABASE,
        PGCONNECT_TIMEOUT="3",
    )
    client["command"] = ["sleep", "3600"]
    resources = [
        resource("Namespace", NAMESPACE),
        resource(
            "Service",
            SERVICE,
            NAMESPACE,
            spec={"selector": selector(SOURCE), "ports": [{"port": 5432}]},
        ),
        database(SOURCE, admin, auditor),
        database(REPLACEMENT, admin, auditor),
        resource(
            "Pod",
            CLIENT,
            NAMESPACE,
            spec={"automountServiceAccountToken": False, "containers": [client]},
        ),
    ]
    seed = f"""CREATE SCHEMA {SCHEMA};
    CREATE TABLE {SCHEMA}.{TABLE} (id integer PRIMARY KEY, value text NOT NULL);
    INSERT INTO {SCHEMA}.{TABLE} VALUES (1, 'first'), (2, 'second');
    CREATE ROLE {READER} LOGIN PASSWORD '{reader}';
    CREATE ROLE {AUDITOR} LOGIN PASSWORD '{auditor}';
    GRANT USAGE ON SCHEMA {SCHEMA} TO {READER}, {AUDITOR};
    GRANT SELECT ON {SCHEMA}.{TABLE} TO {READER};
    GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO {READER}, {AUDITOR};
    ALTER TABLE {SCHEMA}.{TABLE} OWNER TO {AUDITOR};"""
    return resources, seed
