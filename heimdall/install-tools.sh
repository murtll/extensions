#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
#
# Installs the registry tools the mirror and catalogue workflows need (crane and
# cosign) and verifies every download against a pinned SHA-256 checksum.
#
# Usage: heimdall/install-tools.sh <bin-dir>

set -euo pipefail

CRANE_VERSION="${CRANE_VERSION:-v0.22.1}"
COSIGN_VERSION="${COSIGN_VERSION:-v3.1.6}"

BIN_DIR="${1:?usage: $0 <bin-dir>}"
mkdir -p "${BIN_DIR}"

case "$(uname -m)" in
  x86_64)
    CRANE_ARCHIVE="go-containerregistry_Linux_x86_64.tar.gz"
    CRANE_SHA256="0ab7a1d6932a213aed964ce97666c3077fe691c8606413674a8b3e0b9ec4cda0"
    COSIGN_BINARY="cosign-linux-amd64"
    COSIGN_SHA256="318a99ade4156a0c4113aa983b46c0a0830fa7896a096c63121ee47b610a94c6"
    ;;
  aarch64|arm64)
    CRANE_ARCHIVE="go-containerregistry_Linux_arm64.tar.gz"
    CRANE_SHA256="898c0cff975f898a33e8c4580bdafb0e7c02c7faa33374e946762f97c4ab7110"
    COSIGN_BINARY="cosign-linux-arm64"
    COSIGN_SHA256="bbb2ebc765f483cf9fac42da8763dddc2b55b350ee12ea0c44a520a6d6d52334"
    ;;
  *)
    echo "install-tools: no pinned checksums for architecture $(uname -m)" >&2
    exit 1
    ;;
esac

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "${WORK_DIR}"' EXIT

curl -fsSL -o "${WORK_DIR}/${CRANE_ARCHIVE}" \
  "https://github.com/google/go-containerregistry/releases/download/${CRANE_VERSION}/${CRANE_ARCHIVE}"
echo "${CRANE_SHA256}  ${WORK_DIR}/${CRANE_ARCHIVE}" | sha256sum -c -
tar -xzf "${WORK_DIR}/${CRANE_ARCHIVE}" -C "${BIN_DIR}" crane

curl -fsSL -o "${WORK_DIR}/${COSIGN_BINARY}" \
  "https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/${COSIGN_BINARY}"
echo "${COSIGN_SHA256}  ${WORK_DIR}/${COSIGN_BINARY}" | sha256sum -c -
install -m 0755 "${WORK_DIR}/${COSIGN_BINARY}" "${BIN_DIR}/cosign"

"${BIN_DIR}/crane" version
"${BIN_DIR}/cosign" version
