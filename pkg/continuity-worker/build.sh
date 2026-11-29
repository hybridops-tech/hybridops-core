#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || -z "${1:-}" ]]; then
  echo 'usage: bash pkg/continuity-worker/build.sh IMAGE' >&2
  exit 2
fi

cd "$(dirname -- "$0")/../.."
dockerfile=pkg/continuity-worker/Dockerfile
tar -cf - "$dockerfile" LICENSE NOTICE hyops/__init__.py \
  hyops/authority/{__init__,models}.py \
  hyops/continuity/{__init__,adapter,engine,errors,evidence,json_values,models,storage,validation}.py \
  hyops/continuity/api/{__init__,models,v1alpha1}.py \
  hyops/controller/{__init__,binding,client,execution,readiness,reconcile,references,request_deadline,terminal,terminal_projection,transport,worker}.py |
  docker build --file "$dockerfile" --tag "$1" -
