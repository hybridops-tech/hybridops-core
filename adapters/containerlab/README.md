# Containerlab adapter

Captures a declared Linux lab source tree and restores it from a verified
Containerlab rebuild archive. Source files and relative bind files belong in
that tree. Native saved-config overlays, lab directories and snapshots are
outside this adapter's recovery set.

## Install

With Core from the same integration revision installed, build and install the
adapter wheel independently:

```sh
python -m pip wheel --no-deps --wheel-dir dist ./adapters/containerlab
python -m pip install dist/hyops_containerlab_adapter-*.whl
```

The adapter uses Core's archive writer and inspector and the native
Containerlab CLI. It does not require Galaxy. Existing blueprint operations
still use their installed collections.

## Capture

The trusted executor checks that the contract's workload digest identifies
the authoritative topology file. Use that digest and the binding receipt's
operation ID when starting the installed process:

```sh
hyops-containerlab-adapter capture --operation-id "$OPERATION_ID" \
  --source-host "$SOURCE_ALIAS" --ssh-config "$SSH_CONFIG" \
  --source-root "$SOURCE_TREE" --topology-digest "$TOPOLOGY_DIGEST" \
  --source-labdir-base "$SOURCE_RUNTIME_DIR" \
  --archive "$OFF_HOST_ARCHIVE"
```

The SSH config must pin the source host key and provide non-interactive
access. The source runtime directory must be outside the declared source
tree. Use `--become` only when the configured account needs
passwordless sudo. Save all required state within the source tree and pause
writes before capture. Use an absolute archive path in an existing,
operator-owned directory outside the source host.

Capture emits `containerlab-archive` recovery evidence with a SHA-256 and no
host or file path. A separate retirement stage must depend on this evidence
and have authority for the source. The executor provides a retained-evidence
reader for the off-host archive. The Containerlab adapter cannot retire a host.

## Restore

Use an inline workload identity whose digest is the retained archive's
SHA-256 identity. Before claiming the operation, the trusted executor checks
that identity against the archive it selected. Open the installed executable
as the `containerlab` [process adapter](../../hyops/controller/README.md#process-adapters):

```sh
hyops-containerlab-adapter restore --operation-id "$OPERATION_ID" \
  --archive "$ARCHIVE" --archive-digest "$ARCHIVE_DIGEST" \
  --destination "$DESTINATION" --containerlab "$CONTAINERLAB"
```

The target must be an empty, exclusive Docker runtime with the referenced
images available. Use absolute paths and a new destination below an
operator-owned parent. Only restore trusted workloads; Containerlab executes
their topology, including host mounts and startup actions.

The `restore` operation takes no stage inputs. It publishes
`archive_sha256` and `node_count` after native inspection reports the
restored containers running. Verify workload-specific state separately.
An existing destination or lab is refused. Inspect the destination and
runtime after a failed dispatch; the adapter does not automatically retry or
clean up.
