# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
#
# Catalogue image consumed by `talosctl image talos-bundle`: the tar entries must
# be named exactly image-digests and descriptions.yaml at the tar root.
FROM scratch

ARG STAGE_DIR=stage

COPY ${STAGE_DIR}/image-digests /image-digests
COPY ${STAGE_DIR}/descriptions.yaml /descriptions.yaml
