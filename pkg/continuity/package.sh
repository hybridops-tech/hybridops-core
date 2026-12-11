#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || -z "${2:-}" ]]; then
  echo 'usage: bash pkg/continuity/package.sh REGISTRY/PREFIX OUTPUT_DIRECTORY' >&2
  exit 2
fi

repository=$1
registry=${repository%%/*}
if [[ ! "$repository" =~ ^[a-z0-9][a-z0-9.-]*(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)+$ ]] ||
  [[ "$registry" != localhost && "$registry" != *.* && "$registry" != *:* ]]; then
  echo 'ERR: specify an explicit registry and repository prefix' >&2
  exit 2
fi

output=$(realpath -m -- "$2")
if [[ -e "$2" || -L "$2" || -e "$output" || ! -d "$(dirname -- "$output")" ]]; then
  echo 'ERR: the output directory must be new and its parent must exist' >&2
  exit 2
fi

cd "$(dirname -- "$0")/../.."
checkout_status=$(git status --porcelain --untracked-files=normal)
if [[ -n "$checkout_status" ]]; then
  echo 'ERR: package a clean checkout' >&2
  exit 2
fi
revision=$(git rev-parse --verify HEAD)

work=$(mktemp -d "$(dirname -- "$output")/.hyops-continuity.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
git clone --quiet --shared --no-checkout -- "$PWD" "$work/source"
git -C "$work/source" checkout --quiet --detach "$revision"
cd "$work/source"

source tools/setup/requirements/toolchain.lock
kubectl=$(command -v kubectl)
actual=$(sha256sum "$kubectl")
if [[ "${actual%% *}" != "$CONTINUITY_KUBECTL_LINUX_AMD64_SHA256" ]]; then
  echo 'ERR: use the pinned Linux amd64 kubectl from the toolchain lock' >&2
  exit 2
fi

cp -R -- config "$work/base"

worker_repository="$repository/continuity-worker"
executor_repository="$repository/retirement-executor"
worker_tag="$worker_repository:git-$revision"
executor_tag="$executor_repository:git-$revision"

bash pkg/continuity-worker/build.sh "$worker_tag"
bash pkg/retirement-executor/build.sh "$executor_tag" "$kubectl" "$CONTINUITY_KUBECTL_LINUX_AMD64_SHA256"

for image in "$worker_tag" "$executor_tag"; do
  if [[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" != linux/amd64 ]]; then
    echo "ERR: expected a Linux amd64 image: $image" >&2
    exit 2
  fi
done

push_digest() {
  local result digest tag=${1##*:}
  result=$(docker push "$1") || return
  digest=$(sed -nE "s/^$tag: digest: (sha256:[a-f0-9]{64}) size: [0-9]+$/\1/p" <<< "$result")
  if [[ ! "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]; then
    echo "ERR: no unique registry digest returned for $1" >&2
    return 1
  fi
  printf '%s\n' "$digest"
}

worker_digest=$(push_digest "$worker_tag")
executor_digest=$(push_digest "$executor_tag")

cat > "$work/kustomization.yaml" <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources: [base]
images:
  - name: localhost/hyops-continuity-worker
    newName: $worker_repository
    digest: $worker_digest
patches:
  - patch: |-
      apiVersion: apps/v1
      kind: Deployment
      metadata:
        name: hyops-controller
        namespace: hyops-records
      spec:
        template:
          spec:
            nodeSelector:
              kubernetes.io/os: linux
              kubernetes.io/arch: amd64
            containers:
              - name: controller
                imagePullPolicy: IfNotPresent
EOF

mkdir -- "$work/bundle"
"$kubectl" kustomize "$work" > "$work/bundle/install.yaml"
printf '{\n  "revision": "%s",\n  "platform": "linux/amd64",\n  "worker": "%s@%s",\n  "postgresql_executor": "%s@%s"\n}\n' \
  "$revision" "$worker_repository" "$worker_digest" "$executor_repository" "$executor_digest" \
  > "$work/bundle/images.json"

source_url="https://github.com/hybridops-tech/hybridops-core/blob/$revision"
sed -e "s|](\.\./\.\./|]($source_url/|g" -e "s|](\.\./|]($source_url/pkg/|g" \
  pkg/continuity/README.md > "$work/bundle/README.md"

mv -T --no-clobber -- "$work/bundle" "$output"
if [[ -e "$work/bundle" ]]; then
  echo 'ERR: the output directory already exists' >&2
  exit 2
fi
printf 'Continuity bundle: %s\n' "$output"
