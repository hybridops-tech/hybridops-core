"""Run a namespaced ContinuityContract status reconciler."""

import argparse
import logging
import signal
from http.client import HTTPException
from pathlib import Path
from threading import Event

from .binding import require_separate_store
from .client import ApiRequestError, ContractClient, StatusConflict, valid_namespace
from .reconcile import reconcile
from .references import ReferenceBindingError
from .transport import service_account_client


LOG = logging.getLogger(__name__)
_FAILURES = (ValueError, RuntimeError, StatusConflict, HTTPException, OSError)


def _reason(error: Exception) -> str:
    if isinstance(error, ApiRequestError):
        return f"HTTP{error.status}"
    if isinstance(error, ReferenceBindingError):
        return error.reason
    return type(error).__name__


def _scan(client: ContractClient, namespace: str, records: str, stop: Event) -> None:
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
            LOG.warning(
                "reconcile failed namespace=%s contract=%s reason=%s",
                namespace,
                name,
                _reason(error),
            )


def run(
    client: ContractClient, namespace: str, records: str, interval: int, stop: Event
) -> None:
    for value in (namespace, records):
        if not valid_namespace(value):
            raise ValueError("expected a Kubernetes namespace name")
    require_separate_store(records, namespace)
    if not 1 <= interval <= 3600:
        raise ValueError("resync interval must be between 1 and 3600 seconds")
    while not stop.is_set():
        try:
            _scan(client, namespace, records, stop)
        except _FAILURES as error:
            LOG.warning(
                "discovery failed namespace=%s reason=%s", namespace, _reason(error)
            )
        stop.wait(interval)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--record-namespace", required=True)
    parser.add_argument("--resync-seconds", type=int, default=30)
    parser.add_argument("--api-server", default="https://kubernetes.default.svc")
    parser.add_argument(
        "--service-account-dir",
        type=Path,
        default=Path("/var/run/secrets/kubernetes.io/serviceaccount"),
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        client = service_account_client(args.api_server, args.service_account_dir)
        run(client, args.namespace, args.record_namespace, args.resync_seconds, stop)
    except (ValueError, OSError) as error:
        parser.exit(2, f"worker startup failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
