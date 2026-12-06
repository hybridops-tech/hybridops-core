# Contract validation, binding and dispatch

[ContinuityContract schema](../../config/crd/bases/continuity.hyopsproject.github.io_continuitycontracts.yaml) · [Sample contract](../../config/samples/continuity_v1alpha1_contract.yaml) · [Install the worker](../../pkg/continuity-worker/README.md)

For a pending `ContinuityContract`, reconciliation records a `ContractValid`
condition for the observed generation. `True` means the specification passes
the versioned API checks. It does not grant authority or dispatch a stage.
`False` identifies the validation failure by reason code. If an existing
recovery claim cannot be matched to its declaration and producer, the
reconciler leaves status unchanged.

Status updates use the UID and resource version from a fresh read. If another
writer wins, the reconciler reads again. It checks the returned contract
identity, generation and condition before reporting a successful write.
An unchanged condition needs no write, including after a restart. Validation
skips deleting contracts and contracts past `Pending`.

## Reference binding

`bind_operation` reads the pending contract and resolves its workload and
parameter references in the contract namespace. It records each ConfigMap's
UID, resource version and content digest. For Secrets it requests only
metadata and records the UID and resource version. The declared workload
digest identifies the artifact, not the ConfigMap that describes it.

The binding is an immutable ConfigMap in a separate controller-owned
namespace. An initial bind that finds an existing record verifies it
without overwriting it. Retain the returned receipt before admitting any
workload action. To resume, pass that receipt to `verify_operation`;
do not call `bind_operation` again. A missing or replaced binding, or a
changed reference, stops verification. A contract status update alone
does not invalidate its binding.

## Bound execution

`run_bound_operation` executes a pending contract from its original receipt.
It accepts an inline workload identity, named adapters and authority declarations.
A workload or parameter reference that requires materialisation is refused
before claiming the operation.

Executors share one protected record namespace. Before dispatch, the executor
creates an immutable claim for the contract UID and marks the original binding
using its UID and resource version. An existing claim or dispatch marker
blocks a second execution. Retain both ConfigMaps; only the executor needs
write access to them.
Before each stage or owned cleanup, the executor checks the live contract,
binding and claim again. A failed check leaves that action unexecuted.

An existing claim is never replayed, even from a fresh local operation store.
If an executor stops after claiming an operation, inspect the workload and
operation store. A missing terminal record does not establish whether an
action ran. Status reconciliation does not invoke execution or retry external
actions.

### Process adapters

An executor can open an installed adapter with
`open_process_adapter(name, command, timeout=30)` from
`hyops.controller.process_adapter` and pass the returned adapter to
`ContinuityEngine` under the same name. Keep the context open through
execution. The executor supplies an absolute executable path and arguments;
the contract only selects the name. The executable starts with no inherited
environment on POSIX. It runs as the executor's user and must be trusted.

The process exchanges one UTF-8 JSON object per line on stdin and stdout.
Requests contain `version: 1`, an integer `id`, `method` and `params`.
Replies echo `version` and `id` and contain `result`. Each frame is limited
to 1 MiB including its newline.

- `describe` takes empty parameters. Its result contains `identity` (the
  `AdapterIdentity` fields), `operations`, `destructive_operations`, and
  `owned_cleanup` (pairs of forward and recovery operations).
- `admit` and `execute` take `operation_id`, `stage_id`, `operation`,
  `inputs` and `authority_receipt` (the serialised receipt or `null`).
  Admission returns `allowed` and `reason_code`. Execution returns
  `outputs` and `evidence` (name, role and digest for each item).
- `recover` takes `operation_id`, `stage_id`, `operation`, `inputs`,
  `recovery_operation` and `outputs`. It returns `succeeded` and
  `reason_code`.

The executor checks identity and versions before registering the adapter.
The kernel checks the declared operations before invoking any stage. A
timeout, invalid reply or interrupted exchange closes the process without
replaying the request. Closing the adapter cancels any active exchange; its
process owner still reaps the child if the caller stops waiting. A lost reply
does not undo an effect.

## Terminal status

When publishing terminal status, use `run_and_retain_terminal` **instead of**
`run_bound_operation`. It executes the contract once and retains the kernel's
committed `terminal.json` in an immutable ConfigMap in the contract namespace.
The executor records its UID and SHA-256 alongside the original dispatch
claim and pins that witness to the binding. A record larger than 1 MiB stays
in the operation store; Kubernetes status is not published.
The published status identifies the run record in `status.terminalEvidenceRef`.

Call `publish_terminal_status` with the original binding receipt. It checks
the current contract UID, generation and spec, verifies the stored bytes, and
derives the phase and recovery sets from the kernel record. A status conflict
repeats verification, not execution. After a lost response, use the same call;
it verifies an existing terminal status without rewriting it.

A restarted worker calls `reconcile(client, namespace, name, record_namespace=...)`
with the same protected record namespace used for dispatch. It reads the original
binding identity from the dispatch claim and verifies the pinned result before
publishing status. It does not need the first worker's receipt or operation store.
An undispatched contract follows normal validation; an incomplete dispatch stays
unresolved. Neither path runs the workload.

Retain the binding, dispatch claim, witness and run-record ConfigMaps without
owner references. Kubernetes does not update the record and status atomically.
If execution stops before the witness is pinned, inspect the operation store
and workload; do not dispatch again to recover a missing status.

## Contract deletion

Retained execution claims the operation and attaches
`continuity.hyopsproject.github.io/terminal-evidence` before dispatch. Before
each stage or cleanup call, the executor checks that the contract is live and
the finalizer is still present. Deletion does not cancel a call already in
progress or retire the workload.

On deletion, reconciliation verifies the retained records and confirms terminal
status before removing its own finalizer. Status identifies the generation that
ran, not the generation Kubernetes assigns on deletion. A missing claim, unpinned
result or changed run record keeps the finalizer in place. Inspect the workload
and operation store in that case; do not redispatch. Other finalizers and the
retained records are left intact.

## Run the reconciler

With the CRD and roles installed, run the worker as `hyops-controller`:

```sh
python3 -m hyops.controller.worker --namespace hyops-workloads --record-namespace hyops-records
```

The worker lists contracts in pages and reconciles one at a time. It starts
with existing contracts and scans again 30 seconds after each pass. This
also picks up run records retained between passes without a contract update.
Set `--resync-seconds` to change the interval. One unresolved contract does
not block the next. Restarting the worker reads current state; it does not
dispatch or retry workload actions.

By default the worker connects to `https://kubernetes.default.svc` with the
pod's projected service account credentials. For an external process, set
`--api-server` and `--service-account-dir` (containing `ca.crt` and `token`).
Each API request has a ten-second deadline. Shutdown interrupts an active
request. If a write loses its reply, the next scan reads the contract before
deciding whether another write is needed.

### Worker readiness

The packaged worker serves `GET /readyz` on port 8081. It returns 503 until
the worker has read every page of a contract list, then 200. A later discovery
failure returns it to 503 until the next successful scan. An individual
contract's validation or run-record verification failure does not change pod
readiness.
For a standalone process, `--readiness-port` enables the probe on loopback.

If the log reports `discovery failed` with `reason=HTTP403`, check the
service account's permission in the workload namespace:

```sh
kubectl -n hyops-workloads auth can-i list continuitycontracts.continuity.hyopsproject.github.io \
  --as=system:serviceaccount:hyops-records:hyops-controller
```

## Reconciler permissions

[reconciler.yaml](../../config/rbac/reconciler.yaml) grants the
`hyops-controller` service account in `hyops-records` permission to list, get
and patch contracts and update their status in `hyops-workloads`.
It can read ConfigMaps in both namespaces but cannot
write them or read Secrets. Use dedicated namespaces for workloads and
retained records. Binding and dispatch require a separate identity.

The manifest expects both namespaces to exist. It leaves the `hyops-submitter`
Role unbound. Bound operators can create, read and request deletion of any
contract in `hyops-workloads`. They cannot publish status or change finalizers
on an existing contract. Kubernetes permissions are additive;
keep broader grants out of these identities.

Run the API-server checks with `bash tools/ci/check-continuity-api.sh`.

<a id="recovery-evidence"></a>

## Recovery sets

A recovery set declares its producer stage and the expected artifact name
(`producer.evidence`) and role. Before the stage can succeed, the adapter must
return a valid SHA-256 digest for every declared identity, even if no later
stage uses the set. This checks the returned identity, not the artifact contents.

If a consumer requests a different role for the same artifact,
the kernel rejects the contract before admitting any stage.

## Retirement check

A destructive stage requires authority, a declared predecessor recovery set
and a reader for retained artifacts. After the adapter's read-only admission
check and before execution, the kernel streams every required artifact and
compares its SHA-256 with the producer's recorded digest. It repeats the check
for each destructive stage, then rechecks authority. A refused or changed authority,
or missing, unreadable or changed bytes, blocks dispatch.

The executor's adapter declares its destructive operations in
`destructive_operations`. A contract cannot downgrade a listed operation by
omitting `destructive: true`. The reader resolves artifacts in independently
configured storage, not through a path supplied by a stage. Its open, read and
close operations must respect the supplied deadline. Each digest is checked
when read; storage must retain those versions through restore.

A direct adapter may raise `AuthorityNotReady` with an `AuthorityDenial` if its
last authority check refuses the change before it is sent. After a confirmed
change, `PostconditionFailed` records failed verification, not a refusal.
Neither classification establishes the outcome of an unanswered request.

## Automatic cleanup

A stage's `recoveryOperation` requests cleanup; it does not authorise it.
An adapter may declare `owned_cleanup` as a frozenset of
`(forward_operation, recovery_operation)` pairs. A pair must only clean
up temporary state owned by that operation, preserving the workload and
retained recovery material for every supported input.

The kernel snapshots these capabilities before executing any stage. Without
a matching pair it records `recovery_effect_unverified`, skips that cleanup
and stops rollback of earlier stages. The terminal record keeps the
original failure reason.

Run the credential-free check with a new output directory:

```sh
python3 -m tools.acceptance.continuity_contract.runner --output ./continuity-proof
```

The `retire-restore` case uses separate local directories for source, retained
state and replacement. The missing- and changed-artifact cases leave the source
intact. Results are in `continuity-proof/report.json`.
