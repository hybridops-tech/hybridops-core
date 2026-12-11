#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 || ! "$2" =~ ^oci://ghcr\.io/[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$ ||
      ! "$3" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9.-]+)?$ ||
      "${1##*/}" != "hyops-$3.tgz" ]]; then
  echo 'usage: bash pkg/continuity/publish-chart.sh ARCHIVE GHCR_OCI_PREFIX VERSION' >&2
  exit 2
fi

archive=$1
prefix=$2
version=$3
ref="$prefix/hyops"
metadata=$(helm show chart "$archive")
revision=$(git rev-parse --verify HEAD)
if ! grep -Fxq 'name: hyops' <<< "$metadata" ||
   ! grep -Fxq "version: $version" <<< "$metadata" ||
   ! grep -Fxq "  org.opencontainers.image.revision: $revision" <<< "$metadata"; then
  echo 'ERR: chart metadata does not match the release version and source revision' >&2
  exit 1
fi

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir -- "$work/current" "$work/public"

if output=$(helm pull "$ref" --version "$version" --destination "$work/current" 2>&1); then
  if ! cmp -s "$archive" "$work/current/${archive##*/}"; then
    echo "ERR: refusing to overwrite chart $ref:$version" >&2
    exit 1
  fi
elif [[ "$output" == *": not found" || "$output" == *"manifest unknown"* ]]; then
  helm push "$archive" "$prefix"
else
  printf 'ERR: cannot resolve chart %s:%s: %s\n' "$ref" "$version" "$output" >&2
  exit 1
fi

DOCKER_CONFIG="$work/public" helm pull "$ref" --version "$version" \
  --registry-config "$work/public/registry.json" --destination "$work/public" || {
  echo "ERR: make $ref public before publishing the release" >&2
  exit 1
}
cmp -- "$archive" "$work/public/${archive##*/}"
