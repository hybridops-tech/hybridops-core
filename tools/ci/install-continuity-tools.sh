#!/usr/bin/env bash
set -euo pipefail

source "$(dirname -- "$0")/../setup/requirements/toolchain.lock"
install_root="${RUNNER_TEMP:?}/continuity-tools"
mkdir -p "$install_root"

download() {
  local name=$1 url=$2 checksum=$3
  curl --fail --silent --show-error --location \
    --retry 4 --retry-delay 2 --connect-timeout 15 --max-time 120 \
    --output "$install_root/$name" "$url"
  printf '%s  %s\n' "$checksum" "$install_root/$name" | sha256sum --check
}

case "${1:-}" in
  "")
    download kind \
      "https://github.com/kubernetes-sigs/kind/releases/download/v${KIND_VERSION}/kind-linux-amd64" \
      "$KIND_LINUX_AMD64_SHA256"
    download kubectl \
      "https://dl.k8s.io/release/v${CONTINUITY_KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
      "$CONTINUITY_KUBECTL_LINUX_AMD64_SHA256"
    chmod +x "$install_root/kind" "$install_root/kubectl"
    python3 -m pip install 'PyYAML==6.0.3'
    ;;
  --helm-only) ;;
  *) exit 2 ;;
esac
download helm.tar.gz "https://get.helm.sh/helm-v${CONTINUITY_HELM_VERSION}-linux-amd64.tar.gz" \
  "$CONTINUITY_HELM_LINUX_AMD64_SHA256"
tar -xzf "$install_root/helm.tar.gz" -C "$install_root" --strip-components=1 linux-amd64/helm
printf '%s\n' "$install_root" >> "${GITHUB_PATH:?}"
