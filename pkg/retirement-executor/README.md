# PostgreSQL retirement executor

The executor runs as a one-shot Job. The continuity worker publishes status.
Installing the worker does not grant deletion permissions or start an executor.

## Install

Install the [continuity worker](../continuity-worker/README.md) first. Build the
executor with a checksum-verified Linux `kubectl` for the image architecture:

```sh
IMAGE=localhost/hyops-retirement-executor:dev
bash pkg/retirement-executor/build.sh "$IMAGE" "$KUBECTL" "$KUBECTL_SHA256"
kind load docker-image "$IMAGE" --name "$CLUSTER"
```

Use separate target, request and record namespaces. The record namespace must
have a writable PVC for retained data. Restrict write access to that namespace
and to the approved configuration. Do not give request submitters access to
executor credentials, protected records, or direct deletion of the source. The
Job may delete one StatefulSet name and requires its approved UID.

The administrator's approval JSON binds the resource names and UIDs of the
source and replacement StatefulSets and client Pod, PostgreSQL system
identifiers, the dedicated client login, and the digest of one table. Use the
[approval example](../../adapters/postgresql-retirement/approval.example.json)
as a template and replace its sample identities and digest with observed values.
This executor targets single-replica StatefulSets and a client with its normal
database connection configured. The database pods need `psql` and `pg_dump`
and a role that can read and lock the table. The approved table must be an
ordinary table without partitions or inheritance. Keep its schema and other
dependencies available for a table-only restore. The client needs `psql`, read
access to the table and permission to run `pg_control_system()`. Use separate
executor and client logins. Approvals without a client login must be regenerated.

Run the same read-only query against both databases using your normal
connection settings:

```sh
export PYTHONPATH="$PWD"
RENDER=adapters/postgresql-retirement/render.py
python3 "$RENDER" observe-sql --schema "$SCHEMA" --table "$TABLE" |
  psql -XAt -v ON_ERROR_STOP=1
```

The result is `[system_identifier, state_digest]`. The database identifiers
must differ and the table digests must match. Obtain the resource UIDs from
`kubectl get -o jsonpath='{.metadata.uid}'` for each approved resource.

## Request and execute

Move the approved client to the replacement. Disable its login on the **source
only** (`ALTER ROLE <client_login> NOLOGIN;`) and drain its existing sessions.
Keep that login disabled and leave the replacement route in place until the
outcome is confirmed. The executor checks the client's normal connection,
the source login fence, and remaining source sessions for that login. It
does not change routes, disable logins, or terminate sessions.

Set `APPROVAL` to the approved JSON file, `REQUEST` to a new contract name, and
`STATE_CLAIM` to the record namespace's PVC:

```sh
python3 "$RENDER" guard --approval "$APPROVAL" |
  kubectl --context "$CONTEXT" create -f -
python3 "$RENDER" contract --approval "$APPROVAL" --request "$REQUEST" |
  kubectl --context "$CONTEXT" create -f -
python3 "$RENDER" job --approval "$APPROVAL" --request "$REQUEST" \
  --image "$IMAGE" --local-image --state-claim "$STATE_CLAIM" |
  kubectl --context "$CONTEXT" create -f -
```

An administrator creates the guard once per source UID and creates the Job.
Use the submitter identity for the contract. Restrict modification of the guard
to the scoped executor and administrators. For a registry image, use its digest
and omit `--local-image`.

Use `kubectl describe continuitycontract "$REQUEST" -n "$REQUEST_NAMESPACE"` to
read status. Check `RetirementBlocked` or the linked terminal evidence for the
authority refusal reason.
After correcting a handoff blocked before a delete attempt, submit a new
request. Before sending a delete, the executor claims the source guard. The
claim prevents a second contract from sending another delete for that UID.
The executor checks that the StatefulSet and pod are gone, even if the
response was lost, then verifies access through the declared client again.

The Job log and the PVC's `*.retirement.json` record distinguish confirmed
source removal from an unresolved delete. A failed client check leaves the
operation failed even if source removal is confirmed. Keep the guard and
evidence PVC. Reconcile an unresolved attempt before clearing the guard or
lifting the source fence.
