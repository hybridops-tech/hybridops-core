#!/usr/bin/env bash
set -euo pipefail

source "$(dirname -- "$0")/../setup/requirements/toolchain.lock"
install_root="${RUNNER_TEMP:?}/continuity-tools"
mkdir -p "$install_root"

install_tool() {
  local name=$1 url=$2 checksum=$3
  curl --fail --silent --show-error --location \
    --retry 4 --retry-delay 2 --connect-timeout 15 --max-time 120 \
    --output "$install_root/$name" "$url"
  printf '%s  %s\n' "$checksum" "$install_root/$name" | sha256sum --check
  chmod +x "$install_root/$name"
}

install_tool kind \
  "https://github.com/kubernetes-sigs/kind/releases/download/v${KIND_VERSION}/kind-linux-amd64" \
  "$KIND_LINUX_AMD64_SHA256"
install_tool kubectl \
  "https://dl.k8s.io/release/v${CONTINUITY_KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
  "$CONTINUITY_KUBECTL_LINUX_AMD64_SHA256"
printf '%s\n' "$install_root" >> "${GITHUB_PATH:?}"
