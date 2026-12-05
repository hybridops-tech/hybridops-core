#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 ]]; then
  echo 'usage: bash pkg/continuity/tag-release-images.sh REGISTRY/PREFIX RELEASE_TAG IMAGES_JSON' >&2
  exit 2
fi
repository=$1
tag=$2
metadata=$3
if [[ ! "$repository" =~ ^ghcr\.io/[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$ ||
      ! "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9.-]+)?$ ]]; then
  echo 'ERR: expected a GHCR repository prefix and a version tag' >&2
  exit 2
fi

digest_of() {
  docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$1"
}

sources=()
targets=()
for entry in worker:continuity-worker postgresql_executor:retirement-executor; do
  source=$(jq -er --arg key "${entry%%:*}" '.[$key]' "$metadata")
  prefix="$repository/${entry#*:}"
  expected=${source#"$prefix@"}
  if [[ "$source" != "$prefix@"* || ! "$expected" =~ ^sha256:[0-9a-f]{64}$ ]] ||
     [[ "$(digest_of "$source")" != "$expected" ]]; then
    echo "ERR: candidate digest does not match $prefix" >&2
    exit 1
  fi

  target="$prefix:$tag"
  if current=$(digest_of "$target" 2>&1); then
    if [[ "$current" != "$expected" ]]; then
      echo "ERR: refusing to overwrite release image $target" >&2
      exit 1
    fi
  elif [[ "$current" == *": not found" || "$current" == *"manifest unknown"* ]]; then
    sources+=("$source")
    targets+=("$target")
  else
    printf 'ERR: cannot resolve %s: %s\n' "$target" "$current" >&2
    exit 1
  fi
done

for i in "${!targets[@]}"; do
  docker buildx imagetools create --prefer-index=false --tag "${targets[i]}" "${sources[i]}"
  if [[ "$(digest_of "${targets[i]}")" != "${sources[i]##*@}" ]]; then
    echo "ERR: release tag did not preserve the candidate digest: ${targets[i]}" >&2
    exit 1
  fi
done
