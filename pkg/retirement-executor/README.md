# PostgreSQL retirement executor

The executor runs as a one-shot Job. It retains the approved table and
checks the client handoff before retiring the source StatefulSet. Installing
the controller does not start a Job or grant workload deletion permissions.

## Install

Install the [continuity controller](../continuity/README.md). Set `IMAGE` to
the `postgresql_executor` reference in the bundle's `images.json`. Run the
renderer with Python 3 from the Core source snapshot at that file's `revision`.

The packaged controller watches requests in `hyops-workloads` and records in
`hyops-records`. Use a separate namespace for the target workload. Create a
writable PVC in `hyops-records` for retained data. Only the executor and
administrators should be able to write records or change the approved configuration.

Bind the `hyops-submitter` Role in `hyops-workloads` to the identity used by
`SUBMITTER_CONTEXT`. Verify the grant before submitting a contract:

```sh
kubectl --context "$SUBMITTER_CONTEXT" -n hyops-workloads auth can-i create continuitycontracts.continuity.hyopsproject.github.io
```

This role does not grant access to executor credentials, records or workload
deletion. The Job may delete only the approved StatefulSet name and UID.

The administrator's approval JSON binds the resource names and UIDs of the
source and replacement StatefulSets, client Pod and source PVCs, PostgreSQL
system identifiers, the dedicated client login, and the digest of one table. Use the
[approval example](../../adapters/postgresql-retirement/approval.example.json)
as a template and replace its sample identities and digest with observed values.
This executor targets single-replica StatefulSets and a client with its normal
database connection configured. The database pods need `psql` and `pg_dump`
and a role that can read and lock the table. The approved table must be an
ordinary local table on both databases, without partitions or inheritance.
Use a replacement StatefulSet without owners and a client Pod that is either
unowned or controlled solely by that StatefulSet. Set the source's PVC
retention policy to `whenDeleted: Retain` (the default). In `source_claims`,
list every PVC attached to the source Pod by name and UID, or use `[]` if
none are attached. Claims must be bound and unowned; generic ephemeral
volumes are refused. Keep the source Pod and claim ownership unchanged during
the operation. Keep the table schema and other dependencies available for a
table-only restore. The client needs `psql`, read access to the table, and
permission to run `pg_control_system()`. Use separate
executor and client logins. The source needs an available prepared transaction
slot (`max_prepared_transactions`); the executor does not change this setting.
Regenerate earlier approval formats from fresh observations.

Run the same read-only query against both databases using your normal
connection settings:

```sh
export PYTHONPATH="$PWD"
RENDER=adapters/postgresql-retirement/render.py
python3 "$RENDER" observe-sql --schema "$SCHEMA" --table "$TABLE" |
  psql -XAt -v ON_ERROR_STOP=1
```

The result is `[system_identifier, state_digest]`. The digest covers rows and
ordered column names, schema-qualified types and type modifiers. The database
identifiers must differ and the digests must match. Obtain the resource UIDs from
`kubectl get -o jsonpath='{.metadata.uid}'` for each approved resource.

## Request and execute

Move the approved client to the replacement. Disable its login on the **source
only** (`ALTER ROLE <client_login> NOLOGIN;`) and drain its existing sessions.
Keep that login disabled and leave the replacement route in place until the
outcome is confirmed. The executor checks the client's normal connection,
the source login fence, and remaining source sessions for that login. It
does not change routes, disable logins, or terminate sessions.

Set `APPROVAL` to the approved JSON file, `REQUEST` to a new contract name, and
`STATE_CLAIM` to the record namespace's PVC. Use the administrator's
`CONTEXT` for the guard and Job and the submitter's `SUBMITTER_CONTEXT` for
the contract.

```sh
python3 "$RENDER" guard --approval "$APPROVAL" |
  kubectl --context "$CONTEXT" create -f -
REQUEST_UID=$(python3 "$RENDER" contract --approval "$APPROVAL" --request "$REQUEST" |
  kubectl --context "$SUBMITTER_CONTEXT" create -f - -o jsonpath='{.metadata.uid}')
JOB_MANIFEST="retire-$REQUEST_UID.json"
python3 "$RENDER" job --approval "$APPROVAL" --request "$REQUEST" \
  --request-uid "$REQUEST_UID" --image "$IMAGE" \
  --state-claim "$STATE_CLAIM" > "$JOB_MANIFEST" &&
  kubectl --context "$CONTEXT" create -f "$JOB_MANIFEST"
```

Create the guard once per source UID. Only the executor and administrators may
modify it. The Job can patch only its own binding in the record namespace.
ConfigMap creation remains namespace-wide; use dedicated request and record
namespaces.

Read the contract status with the submitter's context:

```sh
kubectl --context "$SUBMITTER_CONTEXT" -n hyops-workloads get continuitycontract "$REQUEST" -o yaml
```

Check `RetirementBlocked` or the linked run record for the refusal reason.
After correcting a handoff refused before the guard was claimed, submit a new
request. The executor checks for a free prepared-transaction slot before
claiming the guard. The claim prevents a second contract from sending another
DELETE for that UID.
The executor checks that the StatefulSet and pod are gone, even if the
response was lost, then verifies access through the declared client again.

The executor holds a PostgreSQL table lock in a prepared transaction named
`hyops-<operation-id>`. The lock survives a disconnect or database restart.
The PVC's `*.retirement.json` records `claimed` or `not_sent` before a DELETE,
`rejected` for a refused DELETE, `confirmed` for observed removal, and
`pending` or `unconfirmed` when delivery is uncertain. A failed client check
after confirmed removal fails the operation.

Keep the guard and the retained-state PVC. A `_fence_unconfirmed` suffix means the
source lock needs inspection; it does not change whether a DELETE was sent.
Reconcile any claimed guard before opening a new request. Do not resend an
uncertain DELETE. Check the source UID and Pod before releasing its fence.
If the source volume is brought back into service, or the Job stopped during
preparation, inspect `pg_prepared_xacts` on the approved source database.
After reconciliation, the transaction owner can release the recorded lock with
`ROLLBACK PREPARED 'hyops-<operation-id>'`. Do not clear unrelated transactions.

After the Job finishes and the terminal record is published, remove its Job,
service account, RBAC grants and approval copy using the saved manifest:

```sh
kubectl --context "$CONTEXT" delete --ignore-not-found -f "$JOB_MANIFEST"
```

The contract, source guard, run records and retained-state PVC remain.
