#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 || ! "${3:-}" =~ ^[a-f0-9]{64}$ ]]; then
  echo 'usage: bash pkg/retirement-executor/build.sh IMAGE KUBECTL KUBECTL_SHA256' >&2
  exit 2
fi

image=$1
binary=$(realpath -- "$2")
expected=$3
cd "$(dirname -- "$0")/../.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

install -m 0555 -- "$binary" "$work/kubectl"
actual=$(sha256sum "$work/kubectl")
[[ "${actual%% *}" == "$expected" ]] || { echo 'kubectl checksum mismatch' >&2; exit 2; }
dockerfile=pkg/retirement-executor/Dockerfile
tar -cf "$work/context.tar" "$dockerfile" LICENSE NOTICE hyops/__init__.py \
  hyops/authority/{__init__,models,provider,registry,resolver}.py \
  hyops/continuity/{__init__,adapter,engine,errors,evidence,json_values,models,storage,validation}.py \
  hyops/continuity/api/{__init__,models,v1alpha1}.py \
  hyops/controller/{__init__,binding,client,execution,references}.py \
  hyops/controller/{request_deadline,terminal,terminal_projection,transport}.py \
  adapters/postgresql-retirement/hyops_postgresql_retirement.py
tar -rf "$work/context.tar" -C "$work" kubectl
source_digest=$(sha256sum "$work/context.tar")
revision="$(git rev-parse HEAD)+context.${source_digest%% *}"
docker build --file "$dockerfile" --tag "$image" \
  --build-arg "CORE_REVISION=$revision" - < "$work/context.tar"
