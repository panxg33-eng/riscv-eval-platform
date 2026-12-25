#!/usr/bin/env bash
# docker/build_image.sh -- 一键构建 RISC-V 评测沙箱 Docker 镜像
# 用法：
#   bash docker/build_image.sh
#   IMAGE_TAG=riscv-eval-sandbox:v1 INSTALL_GHDL=1 APT_MIRROR=mirrors.tuna.tsinghua.edu.cn bash docker/build_image.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

IMAGE_TAG="${IMAGE_TAG:-riscv-eval-sandbox:latest}"
BASE_IMAGE="${BASE_IMAGE:-ubuntu:24.04}"
INSTALL_GHDL="${INSTALL_GHDL:-0}"
APT_MIRROR="${APT_MIRROR:-}"
EVAL_UID="${EVAL_UID:-$(id -u 2>/dev/null || echo 1000)}"
EVAL_GID="${EVAL_GID:-$(id -g 2>/dev/null || echo 1000)}"
DOCKER_BIN="${DOCKER_BIN:-docker}"

if ! command -v "$DOCKER_BIN" >/dev/null 2>&1; then
  echo "[ERROR] 未找到 Docker CLI: $DOCKER_BIN" >&2
  exit 1
fi

echo "[INFO] Building Docker sandbox image: $IMAGE_TAG"
echo "       Dockerfile  : docker/Dockerfile.eval"
echo "       BASE_IMAGE  : $BASE_IMAGE"
echo "       INSTALL_GHDL: $INSTALL_GHDL"
echo "       EVAL_UID/GID: ${EVAL_UID}:${EVAL_GID}"
[ -n "$APT_MIRROR" ] && echo "       APT_MIRROR  : $APT_MIRROR"

"$DOCKER_BIN" build \
  -f "$REPO_ROOT/docker/Dockerfile.eval" \
  -t "$IMAGE_TAG" \
  --build-arg "BASE_IMAGE=$BASE_IMAGE" \
  --build-arg "INSTALL_GHDL=$INSTALL_GHDL" \
  --build-arg "APT_MIRROR=$APT_MIRROR" \
  --build-arg "EVAL_UID=$EVAL_UID" \
  --build-arg "EVAL_GID=$EVAL_GID" \
  "$REPO_ROOT"

echo "[INFO] Verifying toolchain manifest inside $IMAGE_TAG..."
"$DOCKER_BIN" run --rm --network=none --read-only "$IMAGE_TAG"
echo "[ OK ] Sandbox image ready: $IMAGE_TAG"
