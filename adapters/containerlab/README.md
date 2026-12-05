# Containerlab adapter

Captures and restores a named Linux lab from its declared source tree.
Use literal topology values, node-to-node links in `endpoints` form, and
relative bind sources, environment files and startup configurations inside
the tree. Host environment expansion and host-interface links are refused.

## Install

From the controller integration checkout, build both wheels and install them
together in a clean virtual environment:

```sh
python -m pip wheel --no-deps --wheel-dir dist/containerlab . ./adapters/containerlab
python -m pip install dist/containerlab/*.whl
```

Released Core 0.1.7 lacks bound capture. Use the Core wheel from the same
revision as the adapter, even if the version numbers match a prior build.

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
tree. Capture uses the source VM's local Docker socket and DMI product UUID;
a remote `DOCKER_HOST` is refused. Use `--become` when the account needs
passwordless sudo. Save required state within the source tree and pause
writes before capture. Write the archive to an existing, operator-owned
directory off the source host.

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
`archive_sha256` and `node_count` only when the running containers match
the declared node set exactly. Verify workload-specific state separately.
An existing destination or lab is refused. Inspect the destination and
runtime after a failed dispatch; the adapter does not automatically retry or
clean up.

## Rehearse before retirement

Stage the retained archive on a separate disposable Linux VM with an empty
local Docker runtime. Use its digest as both the workload digest and
`--archive-digest`. Rehearsal compares the target VM's DMI identity with the
source identity recorded in the archive. Rebooting the source does not change
this check. Recapture archives without a recorded source identity before
rehearsing. Configure the executor to start the installed process with
the operation ID from its binding receipt:

```sh
hyops-containerlab-adapter rehearse --operation-id "$OPERATION_ID" \
  --archive "$ARCHIVE" --archive-digest "$ARCHIVE_DIGEST" \
  --destination "$DESTINATION" --containerlab "$CONTAINERLAB" \
  --probe-node clab-recovery-lab-edge --probe-interface eth1 \
  --probe-address 198.51.100.1
```

Pick a Linux node with `ping` and an address that depends on the saved
configuration. The probe uses the specified interface inside that node.
A running lab that cannot reach the address does not produce recovery evidence.

The [example contract](examples/rehearsed-retirement.yaml) makes retirement
depend on the rehearsal and its archive. Replace the sample digest and
configure the trusted executor with the source authority, a compute adapter
scoped to that source, and a reader for the retained archive. Verify the
published rehearsal identity against the intended VM before retiring compute.
Keep source writes quiesced until retirement. The source authority must refuse
a changed source or saved revision. The kernel checks the retained archive
again before dispatch. Use the same archive with `restore` on fresh compute.
