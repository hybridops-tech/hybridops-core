#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname -- "$0")/../.."
work=$(mktemp -d)
registry=""
cleanup() {
  local status=$?
  if [[ -n "$registry" ]] && ! docker rm -fv "$registry" >/dev/null; then
    status=1
  fi
  rm -rf -- "$work"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

registry=$(docker run --detach --publish 127.0.0.1::5000 \
  docker.io/library/registry:3@sha256:29172d09b5bc18e830ee72cb587f969766f6305b479daacab52575e1bbc27469)
address=$(docker port "$registry" 5000/tcp)
[[ "$address" =~ ^127\.0\.0\.1:([0-9]+)$ ]]
endpoint="localhost:${BASH_REMATCH[1]}"
curl --retry 10 --retry-all-errors --retry-delay 1 --connect-timeout 2 --max-time 20 \
  --fail --silent --show-error "http://$address/v2/" >/dev/null
bash pkg/continuity/package.sh "$endpoint/hyops" "$work/bundle"
version=0.0.0-rc.1
python3 pkg/continuity/package_chart.py "$work/bundle" "$version" "$work/chart"
chart="$work/chart/hyops-$version.tgz"
cmp LICENSE <(tar -xOf "$chart" hyops/LICENSE)
cmp NOTICE <(tar -xOf "$chart" hyops/NOTICE)
helm push "$chart" "oci://$endpoint/hyops" --plain-http
helm pull "oci://$endpoint/hyops/hyops" --version "$version" --destination "$work" --plain-http
pulled="$work/${chart##*/}"
cmp -- "$chart" "$pulled"
python3 -m tools.acceptance.postgresql_retirement.runner \
  --bundle "$work/bundle" --chart "$pulled" \
  --output "$work/replay" --registry-container "$registry"
cat "$work/replay/result.json"
