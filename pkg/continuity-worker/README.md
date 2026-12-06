# Install the continuity worker from source

Minimum Kubernetes version: 1.35. The worker image runs the reconciler.
The [installation manifests](../../config/kustomization.yaml) include the
CRD, two namespaces, the service account, its roles and the Deployment.

From the repository root, build and load the image into a dedicated kind
cluster. The CRD is cluster-scoped. Set `CLUSTER` to the cluster name.

```sh
CLUSTER=continuity
IMAGE=localhost/hyops-continuity-worker:dev
bash pkg/continuity-worker/build.sh "$IMAGE"
kind load docker-image "$IMAGE" --name "$CLUSTER"
kubectl --context "kind-$CLUSTER" apply --server-side -k config
kubectl --context "kind-$CLUSTER" wait --for=condition=Established --timeout=90s crd/continuitycontracts.continuity.hyopsproject.github.io
kubectl --context "kind-$CLUSTER" -n hyops-records rollout status deployment/hyops-controller --timeout=120s
```

The Deployment uses the image loaded on the node; it does not pull a public
image. If you rebuild and reload the same tag, run
`kubectl --context "kind-$CLUSTER" -n hyops-records rollout restart deployment/hyops-controller`
to replace the running pod.

Pod readiness reports whether the worker could list contracts in
`hyops-workloads`, even when the namespace is empty. If the pod stays
NotReady, check the worker's [discovery log and permissions](../../hyops/controller/README.md#worker-readiness).

Check reconciliation with the sample contract:

```sh
kubectl --context "kind-$CLUSTER" -n hyops-workloads create -f config/samples/continuity_v1alpha1_contract.yaml
kubectl --context "kind-$CLUSTER" -n hyops-workloads wait --for=condition=ContractValid --timeout=90s continuitycontract/conformance-workload
```

`ContractValid=True` confirms the worker validated the specification. It
does not grant dispatch authority or run the workload.

Use the separate [PostgreSQL retirement executor](../retirement-executor/README.md)
to dispatch an approved retirement request.

To stop the worker while retaining contracts and evidence, scale the
Deployment to zero. Do not remove the namespaces or CRD to stop reconciliation.

```sh
kubectl --context "kind-$CLUSTER" -n hyops-records scale deployment/hyops-controller --replicas=0
```
