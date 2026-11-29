# Containerlab adapter

Restores a verified Containerlab rebuild archive on an empty Docker runtime.
The archive must contain the authoritative lab source tree, including any
relative bind files. Native saved-config overlays, lab directories and
snapshots are rejected. This adapter does not capture or retire a source host.

## Install

With Core from the same integration revision installed, build and install the
adapter wheel independently:

```sh
python -m pip wheel --no-deps --wheel-dir dist ./adapters/containerlab
python -m pip install dist/hyops_containerlab_adapter-*.whl
```

The adapter uses Core's archive inspector and the target's native Containerlab
CLI. It does not require Galaxy. The target must be disposable and reserved
for this operation. Make the topology's referenced images available there.
Only restore archives from a trusted workload: Containerlab executes the
topology, including its host mounts and startup actions.

## Dispatch

Use an inline workload identity whose digest is the retained archive's
SHA-256 identity. Before claiming the operation, the trusted executor checks
that identity against the archive it selected. Open the installed executable
as the `containerlab` [process adapter](../../hyops/controller/README.md#process-adapters)
with `--operation-id` from the binding receipt, `--archive` pointing to the
retained archive, `--archive-digest sha256:…`, `--destination` pointing to a
new directory below an operator-owned parent, and `--containerlab` pointing
to the native executable. Use absolute paths on the adapter host and an
executor timeout that covers archive verification and native deploy.

The `restore` operation takes no stage inputs. It publishes
`archive_sha256` and `node_count` after native inspection reports the
restored containers running. Verify workload-specific state separately.
The adapter does not overwrite an existing destination or redeploy other
labs. A failed dispatch is not retried automatically; inspect the destination
and runtime before cleanup.
