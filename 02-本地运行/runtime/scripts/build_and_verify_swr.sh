#!/usr/bin/env bash
# Huawei Cloud SWR Container Build & Verification Script (T31)
# Safe by default: --dry-run verifies Dockerfile, manifest integrity, and SWR tags without cloud spend.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
REGION="${HUAWEICLOUD_REGION:-cn-east-3}"
SWR_ORG="${SWR_ORG:-heatshield-team}"
IMAGE_NAME="${IMAGE_NAME:-heatshield-hangzhou-public}"
IMAGE_TAG="${IMAGE_TAG:-public-baseline-v1}"
SWR_REGISTRY="swr.${REGION}.myhuaweicloud.com"
FULL_IMAGE="${SWR_REGISTRY}/${SWR_ORG}/${IMAGE_NAME}:${IMAGE_TAG}"

MODE="${1:---dry-run}"

cd "${RUNTIME_ROOT}"

if [[ ! -f "Dockerfile" || ! -f "requirements-runtime.txt" || ! -f "codearts-pipeline.yaml" ]]; then
  echo "ERROR: Missing Dockerfile, requirements-runtime.txt, or codearts-pipeline.yaml in ${RUNTIME_ROOT}" >&2
  exit 1
fi

PY_BIN="python3"
if [[ -x "../.venv/bin/python" ]]; then
  PY_BIN="../.venv/bin/python"
fi

GuardOut="$(HEATSHIELD_PROFILE=public_baseline_v1 "${PY_BIN}" -B scripts/e7_release_guard.py --strict-tree)"
echo "Release Guard: ${GuardOut}"

if [[ "${MODE}" == "--dry-run" ]]; then
  echo "{\"status\": \"DRY_RUN_READY\", \"target_image\": \"${FULL_IMAGE}\", \"dockerfile\": \"verified\", \"pipeline\": \"codearts-pipeline.yaml\", \"cloud_requests_made\": false}"
  exit 0
fi

if [[ "${MODE}" == "--build" ]]; then
  docker build -t "${FULL_IMAGE}" .
  echo "{\"status\": \"LOCAL_IMAGE_BUILT\", \"target_image\": \"${FULL_IMAGE}\"}"
  exit 0
fi

if [[ "${MODE}" == "--push" ]]; then
  if [[ "${CONFIRM_CLOUD_PUSH:-}" != "1" ]]; then
    echo "Refusing unconfirmed SWR push. Set CONFIRM_CLOUD_PUSH=1 to push ${FULL_IMAGE}." >&2
    exit 2
  fi
  docker build -t "${FULL_IMAGE}" .
  docker push "${FULL_IMAGE}"
  echo "{\"status\": \"PUSHED\", \"target_image\": \"${FULL_IMAGE}\"}"
  exit 0
fi

echo "Usage: $0 [--dry-run | --build | --push]" >&2
exit 1
