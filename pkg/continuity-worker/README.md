# Install the continuity worker from source

Minimum Kubernetes version: 1.35. The worker image runs the reconciler.
The [installation manifests](../../config/kustomization.yaml) include the
CRD, two namespaces, the service account, its roles and the Deployment.

Use the [local Kubernetes quickstart](https://docs.hybridops.tech/guides/getting-started/kubernetes-local/)
to build, load and validate the worker in a dedicated kind cluster. Skip the
clone step and run the remaining commands from the checkout you want to test.

The source Deployment uses the image loaded on the node. After rebuilding
and reloading the same tag, restart the `hyops-controller` Deployment in
`hyops-records` to replace the running pod.

Pod readiness reports whether the worker could list contracts in
`hyops-workloads`, even when the namespace is empty. If the pod stays
NotReady, check the worker's [discovery log and permissions](../../hyops/controller/README.md#worker-readiness).

Scale the Deployment to zero to stop reconciliation while retaining contracts
and run records.
