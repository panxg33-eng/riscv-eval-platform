#!/usr/bin/env bash
# cores/picorv32/adapter/build_sim.sh -- 用 Verilator 编译 PicoRV32 统一 SRAM/MMIO 仿真器
# 产物默认输出到 WSL 本地文件系统 ~/picorv32-build/Vpicorv32_soc（建议置于 Linux 本地文件系统以获得最佳编译速度）
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$ADAPTER_DIR/../../.." && pwd)"
PICORV32_DIR="${PICORV32_DIR:-$REPO/../_picorv32_local}"
BUILD_DIR="${PICORV32_BUILD_DIR:-$HOME/picorv32-build}"

if [ ! -f "$PICORV32_DIR/picorv32.v" ]; then
  echo "[ERROR] 未找到 PicoRV32 源码: $PICORV32_DIR/picorv32.v" >&2
  echo "        请先克隆: git clone --depth 1 https://github.com/YosysHQ/picorv32.git \"$PICORV32_DIR\"" >&2
  exit 1
fi

mkdir -p "$BUILD_DIR"
# 清理旧版 Verilator 生成文件，防止总线端口切换后残留旧头文件或目标文件
rm -f "$BUILD_DIR"/Vpicorv32_soc* "$BUILD_DIR"/*.o "$BUILD_DIR"/*.d

echo "[INFO] Verilating PicoRV32 AXI4 (picorv32_axi -> axi4_soc_base.hpp + VCD trace) -> $BUILD_DIR/Vpicorv32_soc"
verilator \
  --cc --exe --build --trace -j 4 \
  --Mdir "$BUILD_DIR" \
  --top-module picorv32_soc \
  -CFLAGS "-O3 -std=c++17 -I$REPO/cores/common" \
  -Wno-WIDTH -Wno-CASEINCOMPLETE -Wno-UNUSED -Wno-UNOPTFLAT \
  "$PICORV32_DIR/picorv32.v" \
  "$ADAPTER_DIR/picorv32_soc.v" \
  "$ADAPTER_DIR/sim_main.cpp"

ls -lh "$BUILD_DIR/Vpicorv32_soc"
echo "[ OK ] PicoRV32 Verilator simulator ready: $BUILD_DIR/Vpicorv32_soc"
