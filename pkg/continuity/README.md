# Install the continuity controller

Use a Kubernetes 1.35 cluster with a schedulable Linux amd64 node that can
pull the bundle images. Set `CONTEXT` to a kubeconfig context with permission to
apply the CRD, namespaces, RBAC and Deployment. Run from the extracted bundle:

```sh
kubectl --context "$CONTEXT" apply --server-side -f install.yaml
kubectl --context "$CONTEXT" wait --for=condition=Established --timeout=90s \
  crd/continuitycontracts.continuity.hyopsproject.github.io
kubectl --context "$CONTEXT" -n hyops-records rollout status \
  deployment/hyops-controller --timeout=120s
```

The rollout confirms that the controller is ready to reconcile contracts.
Installing it does not start an executor or grant workload deletion permissions.

## Choose an adapter

- [Containerlab](../../adapters/containerlab/README.md): capture lab state, rehearse recovery on separate compute, and restore from the retained archive.
- [PostgreSQL](../retirement-executor/README.md): retain the approved table, verify the client handoff, and retire the approved source StatefulSet.

Use the adapter guide from the revision listed in `images.json`.

[Build and test the bundle](../../pkg/continuity/CONTRIBUTING.md)
