#!/usr/bin/env bash
set -euo pipefail

bundle=$(realpath -- "${1:?usage: check-containerlab-install.sh BUNDLE.tar.gz}")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$(dirname -- "$0")/../../.."
mkdir -p "$work/previous" "$work/wheels"
git archive v0.1.7 -- pyproject.toml LICENSE hyops | tar -xf - -C "$work/previous"
cp -R adapters/containerlab "$work/adapter"
cd "$work"
tar -xzf "$bundle" -C wheels --strip-components=2 --wildcards '*/wheels/*.whl'

unset PYTHONPATH
python3 -Im venv venv
pip=(venv/bin/python -Im pip --isolated --disable-pip-version-check)
"${pip[@]}" wheel --no-deps --wheel-dir wheels ./previous ./adapter
install=("${pip[@]}" install --no-index --find-links wheels)
"${install[@]}" hybridops-core==0.1.7
if "${install[@]}" hybridops-core==0.1.7 hyops-containerlab-adapter >rejected.log 2>&1; then
  echo 'ERR: the Containerlab adapter installed with incompatible Core 0.1.7' >&2
  exit 1
fi
if ! grep -Fq 'ResolutionImpossible' rejected.log; then
  cat rejected.log >&2
  exit 1
fi
test "$(venv/bin/hyops --version)" = 0.1.7
test ! -e venv/bin/hyops-containerlab-adapter

"${install[@]}" hyops-containerlab-adapter
"${pip[@]}" check
printf '%s\n' '{"version":1,"id":1,"method":"describe","params":{}}' |
  venv/bin/hyops-containerlab-adapter capture --operation-id install-check \
    --source-host source --ssh-config /dev/null --source-root "$work/lab" \
    --source-labdir-base "$work/runtime" --topology-digest "sha256:$(printf '%064d' 0)" \
    --archive "$work/lab.tar.gz" |
  jq -es 'length == 1 and (.[0] | .id == 1 and .version == 1 and
    .result.identity.name == "containerlab" and .result.operations == ["capture"])'
