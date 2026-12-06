"""Interruptible Kubernetes exchanges for the single-consumer status worker."""

from __future__ import annotations

import math
import multiprocessing
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from http.client import HTTPException
from multiprocessing.connection import Connection
from pathlib import Path
from threading import Event
from time import monotonic

from .client import ContractClient
from .transport import service_account_client


class TransportFailure(OSError):
    """A classified failure from the HTTPS process."""


def _serve(channel: Connection, server: str, directory: Path) -> None:
    with channel:
        client = None
        while True:
            try:
                request = channel.recv()
            except EOFError:
                return
            if client is None:
                try:
                    client = service_account_client(server, directory)
                except ValueError as exc:
                    channel.send((0, str(exc)))
                    continue
                except OSError as exc:
                    channel.send(
                        (0, f"cannot load service account CA: {type(exc).__name__}")
                    )
                    continue
            if request is None:
                channel.send(None)
                continue
            try:
                reply = client._exchange(*request)
            except (HTTPException, OSError, ValueError) as exc:
                # Only local classifications cross the pipe, never exception payloads.
                reply = (0, type(exc).__name__)
            channel.send(reply)


def _call(channel, request):
    channel.send(request)
    return channel.recv()


class _WorkerClient(ContractClient):
    def __init__(self, server, directory, stop, timeout, io):
        self.server = server
        self.directory = directory
        self.stop = stop
        self.timeout = timeout
        self.io = io
        self.peer = None

    def _open(self):
        # Spawn, not fork: the readiness listener can already be serving requests.
        ctx = multiprocessing.get_context("spawn")
        channel, remote = ctx.Pipe()
        with remote:
            process = ctx.Process(
                target=_serve, args=(remote, self.server, self.directory), daemon=True
            )
            try:
                process.start()
            except BaseException:
                channel.close()
                raise
        self.peer = process, channel
        return self.peer

    def close(self, call=None):
        if self.peer is not None:
            process, channel = self.peer
            self.peer = None
            try:
                process.kill()
                process.join()
                # The peer is gone: a partial send or receive now terminates on EOF.
                if call is not None:
                    wait((call,))
                process.close()
            finally:
                channel.close()

    def _remaining(self, deadline):
        if self.stop.is_set():
            raise InterruptedError("worker is stopping")
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Kubernetes API request deadline exceeded")
        return remaining

    def _exchange(self, method, path, body, headers, read_statuses):
        return self._invoke((method, path, body, headers, read_statuses))

    def _invoke(self, request):
        deadline = monotonic() + self.timeout
        self._remaining(deadline)
        call = None
        try:
            _, channel = self.peer or self._open()
            self._remaining(deadline)
            # A reply may span multiple pipe writes. Keep partial frames interruptible.
            call = self.io.submit(_call, channel, request)
            while not call.done():
                wait((call,), timeout=min(0.1, self._remaining(deadline)))
            self._remaining(deadline)
            result = call.result()
        except (OSError, EOFError) as exc:
            self.close(call)
            if isinstance(exc, EOFError):
                raise ConnectionError(
                    "Kubernetes transport exited without a reply"
                ) from None
            raise
        if result is not None and not result[0]:
            raise TransportFailure(result[1])
        return result


@contextmanager
def worker_client(server: str, directory: Path, stop: Event, *, timeout: float = 10.0):
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("expected a finite positive request deadline")
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="kubernetes-pipe") as io:
        client = _WorkerClient(server, directory, stop, timeout, io)
        try:
            client._invoke(None)  # Validate origin and CA before entering discovery.
            yield client
        finally:
            client.close()
