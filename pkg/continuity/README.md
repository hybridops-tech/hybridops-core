# Package the continuity controller

From a clean Linux amd64 checkout, use Docker and the checksum-pinned
`kubectl` from the [toolchain lock](../../tools/setup/requirements/toolchain.lock).
Choose a registry where you can push images. The command builds both images
from a snapshot of the current commit. It writes the install manifest and
image references to a new directory after both pushes succeed.

```sh
bash pkg/continuity/package.sh registry.example.com/hyops /path/to/new-bundle
```

## Install from the bundle

This bundle is tested on Kubernetes 1.35. Choose the target context before
running the install from the bundle directory:

```sh
kubectl --context "$CONTEXT" apply --server-side -f install.yaml
kubectl --context "$CONTEXT" wait --for=condition=Established --timeout=90s \
  crd/continuitycontracts.continuity.hyopsproject.github.io
kubectl --context "$CONTEXT" -n hyops-records rollout status \
  deployment/hyops-controller --timeout=120s
```

The install does not create an executor Job or grant workload deletion
permissions. For [PostgreSQL retirement](../retirement-executor/README.md),
skip the source build and use `postgresql_executor` from `images.json` as
`IMAGE`. Use the renderer from the listed source revision and omit
`--local-image` when rendering the Job.
