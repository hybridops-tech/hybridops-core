# Build and test the continuity bundle

From a clean Linux amd64 checkout, use Docker and the checksum-pinned
`kubectl` from the [toolchain lock](../../tools/setup/requirements/toolchain.lock).
Choose a registry where you can push images. The packager builds both images
from the same commit and writes the install manifest, image references and
operator guide after both pushes succeed.

```sh
bash pkg/continuity/package.sh registry.example.com/hyops /path/to/new-bundle
```

## Release

The workflow packages the Helm chart from the bundle's `install.yaml` and
replays retirement with the chart. It verifies that Helm upgrade, uninstall
and reinstall retain the CRD, contracts and records. The chart rejects an
installed CRD with different version definitions. Apply required schema
updates separately before upgrading. Continue to use `install.yaml` for
manifest-managed installations.

The workflow checks anonymous pulls before publishing the release. On first
publication, make the controller, executor and chart packages public in GHCR.
The chart and release images must match the verified artifacts; publication
refuses to replace an existing version with different content.

If publication fails after the replay passes, rerun the failed job to reuse
the verified bundle and chart.

## PostgreSQL acceptance replay

Check out the bundle's `revision`. Use Python 3, Docker, and the `kind` and
`kubectl` versions in the toolchain lock. The node must be able to pull the
bundle images.

```sh
python3 -m tools.acceptance.postgresql_retirement.runner \
  --bundle /path/to/bundle --output /path/to/new-results
```

The replay creates and removes its own kind cluster. It seeds a matching table
on two disposable databases and reads the resource UIDs, database IDs and table
digest from that cluster. It verifies refusal while the client still connects
to the source, then switches the fixture client and verifies source removal,
source volume retention and replacement access. The result directory retains
the two run records and the observed result.

## Local executor image

For development against a [source-built worker](../continuity-worker/README.md),
build with a checksum-verified Linux `kubectl` for the image architecture:

```sh
IMAGE=localhost/hyops-retirement-executor:dev
bash pkg/retirement-executor/build.sh "$IMAGE" "$KUBECTL" "$KUBECTL_SHA256"
kind load docker-image "$IMAGE" --name "$CLUSTER"
```

Pass `--local-image` when rendering a Job for that image.
