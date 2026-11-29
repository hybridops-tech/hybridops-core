"""Run a namespaced ContinuityContract status reconciler."""

import argparse
import logging
import os
import signal
from http.client import HTTPException
from pathlib import Path
from threading import Event

from .binding import require_separate_store
from .client import ApiRequestError, ContractClient, StatusConflict, valid_namespace
from .readiness import readiness_server
from .reconcile import reconcile
from .references import ReferenceBindingError
from .request_deadline import TransportFailure, worker_client


LOG = logging.getLogger(__name__)
_FAILURES = (ValueError, RuntimeError, StatusConflict, HTTPException, OSError)


def _reason(error: Exception) -> str:
    if isinstance(error, ApiRequestError):
        return f"HTTP{error.status}"
    if isinstance(error, ReferenceBindingError):
        return error.reason
    if isinstance(error, TransportFailure):
        return str(error)
    return type(error).__name__


def _scan(
    client: ContractClient, namespace: str, records: str, stop: Event, ready: Event
) -> None:
    cursor = ""
    seen = set()
    pending = {}
    # Finish discovery before slower per-contract reads can expire the list snapshot.
    while not stop.is_set():
        names, following = client.contract_page(namespace, cursor)
        if following and following in seen:
            raise ValueError("repeated contract list cursor")
        pending.update(dict.fromkeys(names))
        if not following:
            if not stop.is_set():
                ready.set()
            break
        seen.add(following)
        cursor = following
    for name in pending:
        if stop.is_set():
            return
        try:
            if reconcile(client, namespace, name, record_namespace=records):
                LOG.info("reconciled namespace=%s contract=%s", namespace, name)
        except _FAILURES as error:
            if stop.is_set():
                return
            LOG.warning(
                "reconcile failed namespace=%s contract=%s reason=%s",
                namespace,
                name,
                _reason(error),
            )


def run(
    client: ContractClient,
    namespace: str,
    records: str,
    interval: int,
    stop: Event,
    *,
    ready: Event | None = None,
) -> None:
    if ready is None:
        ready = Event()
    ready.clear()
    for value in (namespace, records):
        if not valid_namespace(value):
            raise ValueError("expected a Kubernetes namespace name")
    require_separate_store(records, namespace)
    if not 1 <= interval <= 3600:
        raise ValueError("resync interval must be between 1 and 3600 seconds")
    try:
        while not stop.is_set():
            try:
                _scan(client, namespace, records, stop, ready)
            except _FAILURES as error:
                if stop.is_set():
                    break
                ready.clear()
                LOG.warning(
                    "discovery failed namespace=%s reason=%s", namespace, _reason(error)
                )
            stop.wait(interval)
    finally:
        ready.clear()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--record-namespace", required=True)
    parser.add_argument("--resync-seconds", type=int, default=30)
    parser.add_argument(
        "--readiness-port", type=int, help="serve GET /readyz on this port"
    )
    parser.add_argument("--api-server", default="https://kubernetes.default.svc")
    parser.add_argument(
        "--service-account-dir",
        type=Path,
        default=Path("/var/run/secrets/kubernetes.io/serviceaccount"),
    )
    args = parser.parse_args(argv)
    if args.readiness_port is not None and not 1 <= args.readiness_port <= 65535:
        parser.error("--readiness-port must be between 1 and 65535")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = Event()
    ready = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        with (
            worker_client(args.api_server, args.service_account_dir, stop) as client,
            readiness_server(
                args.readiness_port,
                ready,
                host=os.environ.get("HYOPS_POD_IP", "127.0.0.1"),
            ),
        ):
            run(
                client,
                args.namespace,
                args.record_namespace,
                args.resync_seconds,
                stop,
                ready=ready,
            )
    except (ValueError, OSError) as error:
        if stop.is_set() and isinstance(error, InterruptedError):
            return 0
        parser.exit(2, f"worker startup failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
