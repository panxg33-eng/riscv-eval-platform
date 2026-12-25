#!/usr/bin/env bash
# flow/run_picorv32.sh -- 在 WSL/Linux 中把一个测试程序编译并在 PicoRV32 (Verilator) 上运行
# 与 flow/run_ibex.sh 参数、环境变量、产物结构完全对齐，支持五类测试目录自动识别（54 项标准库 + 极限榜）：
#   1. CoreMark 基准         (bench/coremark/<cfg>/)
#   2. Embench-IoT 基准      (bench/embench_iot/<name>/)
#   3. riscv-tests/benchmarks (bench/riscv_benchmarks/<name>/)
#   4. 自编 C / 微基准测试    (<dir>/<name>.c)
#   5. riscv-tests 汇编      (<dir>/<name>.S)
# 用法: flow/run_picorv32.sh <程序目录> [最大周期数]
# 环境变量:
#   PICORV32_SIM 已编译好的 Vpicorv32_soc 可执行文件 默认 ~/picorv32-build/Vpicorv32_soc
#   OUT_ROOT     产物根目录                         默认 <仓库>/build/picorv32
#   CC / ARCH / OPT / CM_ITERS / EMBENCH_GSF / EXTRA_CFLAGS 与 run_ibex.sh 相同
set -euo pipefail

TEST_DIR="${1:?usage: run_picorv32.sh <test_dir> [max_cycles]}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_DIR="$(cd "$TEST_DIR" && pwd)"
NAME="$(basename "$TEST_DIR")"

PICORV32_SIM="${PICORV32_SIM:-$HOME/picorv32-build/Vpicorv32_soc}"
PICORV32_SIM="${PICORV32_SIM/#\~/$HOME}"
CC="${CC:-riscv64-unknown-elf-gcc}"
PICO_SW="$REPO/cores/picorv32/sw"
RT_ENV="$REPO/bench/riscv_tests/env"
RB_COMMON="$REPO/bench/riscv_benchmarks/common"
EM_COMMON="$REPO/bench/embench_iot/common"
CM_SRC="$REPO/bench/coremark/src"
CM_PORT="$REPO/bench/coremark/port"
MIN_LIBC="$REPO/bench/common/min_libc"
OUT_ROOT="${OUT_ROOT:-$REPO/build/picorv32}"
mkdir -p "$OUT_ROOT"
OUT_ROOT="$(cd "$OUT_ROOT" && pwd)"
OUT="$OUT_ROOT/$NAME"
EMBENCH_GSF="${EMBENCH_GSF:-1}"
WAVE="${WAVE:-0}"
WAVE_FILE="${WAVE_FILE:-}"
PC_HIST="${PC_HIST:-}"
LOAD_DATA="${LOAD_DATA:-}"
DUMP_MEM="${DUMP_MEM:-}"
MEM_LATENCY="${MEM_LATENCY:-0}"
MEM_STALL_SEED="${MEM_STALL_SEED:-0}"
MEM_STALL_MAX="${MEM_STALL_MAX:-}"
EXTRA_CFLAGS="${EXTRA_CFLAGS:-}"

if [ ! -x "$PICORV32_SIM" ]; then
  echo "[ERROR] 未找到 PicoRV32 仿真器: $PICORV32_SIM" >&2
  echo "        请先运行: bash cores/picorv32/adapter/build_sim.sh" >&2
  exit 1
fi

IS_COREMARK=0
IS_EMBENCH=0
IS_RISCV_BENCH=0
if [ -f "$TEST_DIR/../src/core_main.c" ] && [ "$NAME" != "src" ] && [ "$NAME" != "port" ]; then
  IS_COREMARK=1
  CM_SRC="$(cd "$TEST_DIR/../src" && pwd)"
  CM_PORT="$(cd "$TEST_DIR/../port" && pwd)"
elif [ -f "$TEST_DIR/../common/embench_main.c" ] && [ "$NAME" != "common" ]; then
  IS_EMBENCH=1
  EM_COMMON="$(cd "$TEST_DIR/../common" && pwd)"
elif [ -f "$TEST_DIR/../common/rb_runner.c" ] && [ "$NAME" != "common" ]; then
  IS_RISCV_BENCH=1
  RB_COMMON="$(cd "$TEST_DIR/../common" && pwd)"
fi

if [ "$IS_COREMARK" -eq 1 ]; then
  if [ "$NAME" = "coremark_o3" ]; then
    OPT="${OPT:-O3}"
    CM_ITERS="${CM_ITERS:-10}"
    CM_EXTRA="${EXTRA_CFLAGS:--funroll-all-loops -finline-functions}"
    MAX_CYCLES="${2:-30000000}"
  elif [ "$NAME" = "coremark_os" ]; then
    OPT="${OPT:-Os}"
    CM_ITERS="${CM_ITERS:-1}"
    CM_EXTRA="$EXTRA_CFLAGS"
    MAX_CYCLES="${2:-6000000}"
  else
    OPT="${OPT:-O2}"
    CM_ITERS="${CM_ITERS:-1}"
    CM_EXTRA="$EXTRA_CFLAGS"
    MAX_CYCLES="${2:-5000000}"
  fi
elif [ "$IS_EMBENCH" -eq 1 ]; then
  OPT="${OPT:-O2}"
  MAX_CYCLES="${2:-50000000}"
elif [ "$IS_RISCV_BENCH" -eq 1 ]; then
  OPT="${OPT:-O2}"
  MAX_CYCLES="${2:-5000000}"
else
  OPT="${OPT:-O2}"
  MAX_CYCLES="${2:-2000000}"
fi

mkdir -p "$OUT/run"

# 1) 编译与链接
rm -f "$OUT/$NAME.elf" "$OUT/$NAME.dis" "$OUT/$NAME.bin" "$OUT/$NAME.hex" "$OUT"/*.o
if [ "$IS_COREMARK" -eq 1 ]; then
  ARCH="${ARCH:-rv32imc_zicsr}"
  FLAGS_LABEL="-$OPT${CM_EXTRA:+ $CM_EXTRA}"
  CM_CFLAGS="-march=$ARCH -mabi=ilp32 -static -mcmodel=medany -$OPT -g \
   -fvisibility=hidden -nostdlib -nostartfiles -ffreestanding \
   -fno-tree-loop-distribute-patterns \
   -DPERFORMANCE_RUN=1 -DTOTAL_DATA_SIZE=2000 -DITERATIONS=$CM_ITERS \
   -DBENCH_NAME=$NAME \
   -I$PICO_SW -I$MIN_LIBC -I$CM_SRC -I$CM_PORT $CM_EXTRA"
  $CC $CM_CFLAGS -c "$PICO_SW/crt0.S" -o "$OUT/crt0.o"
  $CC $CM_CFLAGS -c "$PICO_SW/simple_system_common.c" -o "$OUT/ssc.o"
  $CC $CM_CFLAGS -c "$MIN_LIBC/min_libc.c" -o "$OUT/min_libc.o"
  $CC $CM_CFLAGS -DFLAGS_STR="\"$FLAGS_LABEL\"" -c "$CM_PORT/core_portme.c" -o "$OUT/core_portme.o"
  $CC $CM_CFLAGS -c "$CM_PORT/ee_printf.c" -o "$OUT/ee_printf.o"
  CM_OBJS=()
  for src in core_list_join core_main core_matrix core_state core_util; do
    $CC $CM_CFLAGS -DFLAGS_STR="\"$FLAGS_LABEL\"" -c "$CM_SRC/$src.c" -o "$OUT/$src.o"
    CM_OBJS+=("$OUT/$src.o")
  done
  $CC $CM_CFLAGS -Wl,--no-warn-rwx-segments -T "$PICO_SW/link.ld" \
    "$OUT/ssc.o" "$OUT/min_libc.o" "$OUT/ee_printf.o" "$OUT/core_portme.o" \
    "${CM_OBJS[@]}" "$OUT/crt0.o" -lgcc -o "$OUT/$NAME.elf"
elif [ "$IS_EMBENCH" -eq 1 ]; then
  ARCH="${ARCH:-rv32imc_zicsr}"
  EM_CFLAGS="-march=$ARCH -mabi=ilp32 -static -mcmodel=medany -$OPT -g \
   -fvisibility=hidden -nostdlib -nostartfiles -ffreestanding \
   -fno-tree-loop-distribute-patterns \
   -DCPU_MHZ=1 -DGLOBAL_SCALE_FACTOR=$EMBENCH_GSF -DWARMUP_HEAT=0 -DBENCH_NAME=$NAME \
   -I$PICO_SW -I$REPO/bench/common -I$MIN_LIBC -I$EM_COMMON -I$TEST_DIR $EXTRA_CFLAGS"
  $CC $EM_CFLAGS -c "$PICO_SW/crt0.S" -o "$OUT/crt0.o"
  $CC $EM_CFLAGS -c "$PICO_SW/simple_system_common.c" -o "$OUT/ssc.o"
  $CC $EM_CFLAGS -c "$MIN_LIBC/min_libc.c" -o "$OUT/min_libc.o"
  $CC $EM_CFLAGS -c "$EM_COMMON/beebsc.c" -o "$OUT/beebsc.o"
  $CC $EM_CFLAGS -c "$EM_COMMON/embench_main.c" -o "$OUT/embench_main.o"
  KERNEL_OBJS=()
  for src in "$TEST_DIR"/*.c; do
    [ -f "$src" ] || continue
    bn="$(basename "$src" .c)"
    $CC $EM_CFLAGS -c "$src" -o "$OUT/k_$bn.o"
    KERNEL_OBJS+=("$OUT/k_$bn.o")
  done
  if [ "${#KERNEL_OBJS[@]}" -eq 0 ]; then
    echo "[ERROR] Embench 目录中未找到内核源码: $TEST_DIR/*.c" >&2
    exit 1
  fi
  $CC $EM_CFLAGS -Wl,--no-warn-rwx-segments -T "$PICO_SW/link.ld" \
    "$OUT/ssc.o" "$OUT/min_libc.o" "$OUT/beebsc.o" "$OUT/embench_main.o" \
    "${KERNEL_OBJS[@]}" "$OUT/crt0.o" -lgcc -o "$OUT/$NAME.elf"
elif [ "$IS_RISCV_BENCH" -eq 1 ]; then
  ARCH="${ARCH:-rv32imc_zicsr}"
  RB_CFLAGS="-march=$ARCH -mabi=ilp32 -static -mcmodel=medany -$OPT -g \
   -fvisibility=hidden -nostdlib -nostartfiles -ffreestanding \
   -fno-tree-loop-distribute-patterns -DBENCH_NAME=$NAME \
   -I$PICO_SW -I$REPO/bench/common -I$MIN_LIBC -I$RB_COMMON -I$TEST_DIR $EXTRA_CFLAGS"
  $CC $RB_CFLAGS -c "$PICO_SW/crt0.S" -o "$OUT/crt0.o"
  $CC $RB_CFLAGS -c "$PICO_SW/simple_system_common.c" -o "$OUT/ssc.o"
  $CC $RB_CFLAGS -c "$MIN_LIBC/min_libc.c" -o "$OUT/min_libc.o"
  $CC $RB_CFLAGS -c "$RB_COMMON/rb_runner.c" -o "$OUT/rb_runner.o"
  KERNEL_OBJS=()
  for src in "$TEST_DIR"/*.c; do
    [ -f "$src" ] || continue
    bn="$(basename "$src" .c)"
    $CC $RB_CFLAGS -Dmain=rb_bench_main -c "$src" -o "$OUT/k_$bn.o"
    KERNEL_OBJS+=("$OUT/k_$bn.o")
  done
  if [ "${#KERNEL_OBJS[@]}" -eq 0 ]; then
    echo "[ERROR] riscv_benchmarks 目录中未找到内核源码: $TEST_DIR/*.c" >&2
    exit 1
  fi
  $CC $RB_CFLAGS -Wl,--no-warn-rwx-segments -T "$PICO_SW/link.ld" \
    "$OUT/ssc.o" "$OUT/min_libc.o" "$OUT/rb_runner.o" \
    "${KERNEL_OBJS[@]}" "$OUT/crt0.o" -lgcc -o "$OUT/$NAME.elf"
elif [ -f "$TEST_DIR/$NAME.c" ]; then
  ARCH="${ARCH:-rv32imc_zicsr}"
  CFLAGS="-march=$ARCH -mabi=ilp32 -static -mcmodel=medany -Wall -$OPT -g \
   -fvisibility=hidden -nostdlib -nostartfiles -ffreestanding \
   -I$PICO_SW -I$REPO/bench/common $EXTRA_CFLAGS"
  $CC $CFLAGS -c "$PICO_SW/crt0.S" -o "$OUT/crt0.o"
  $CC $CFLAGS -c "$PICO_SW/simple_system_common.c" -o "$OUT/ssc.o"
  $CC $CFLAGS -c "$TEST_DIR/$NAME.c" -o "$OUT/$NAME.o"
  $CC $CFLAGS -Wl,--no-warn-rwx-segments -T "$PICO_SW/link.ld" \
    "$OUT/ssc.o" "$OUT/$NAME.o" "$OUT/crt0.o" -lgcc -o "$OUT/$NAME.elf"
elif [ -f "$TEST_DIR/$NAME.S" ]; then
  # 优先 -I$PICO_SW 使用 PicoRV32 版 riscv_test.h，其余宏继续复用 $RT_ENV/test_macros.h
  ARCH="${ARCH:-rv32im_zicsr_zifencei}"
  ASFLAGS="-march=$ARCH -mabi=ilp32 -static -mcmodel=medany -g \
   -fvisibility=hidden -nostdlib -nostartfiles \
   -DTEST_NAME=$NAME -I$PICO_SW -I$RT_ENV $EXTRA_CFLAGS"
  $CC $ASFLAGS -Wl,--no-warn-rwx-segments -T "$RT_ENV/link.ld" \
    "$TEST_DIR/$NAME.S" -o "$OUT/$NAME.elf"
else
  echo "[ERROR] 未找到源文件: $TEST_DIR/$NAME.c 或 $TEST_DIR/$NAME.S" >&2
  exit 1
fi

OBJDUMP="${CC%gcc}objdump"; OBJCOPY="${CC%gcc}objcopy"; SIZE="${CC%gcc}size"
$OBJDUMP -d -M no-aliases "$OUT/$NAME.elf" > "$OUT/$NAME.dis"
$OBJCOPY -O binary "$OUT/$NAME.elf" "$OUT/$NAME.bin"
$OBJCOPY -O verilog "$OUT/$NAME.elf" "$OUT/$NAME.hex"
$SIZE "$OUT/$NAME.elf" > "$OUT/$NAME.size.txt"

# 2) Verilator 仿真
rm -f "$OUT/run/picorv32_sim.log" "$OUT/run/sim_stdout.txt" "$OUT/run/wave.vcd" "$OUT/run/pc_hist.txt"

SIM_EXTRA_ARGS=()
CALLER_PWD="$(pwd)"
if [ "$WAVE" = "1" ] || [ -n "$WAVE_FILE" ]; then
  TARGET_WAVE="${WAVE_FILE:-$OUT/run/wave.vcd}"
  case "$TARGET_WAVE" in
    /*) ;;
    *) TARGET_WAVE="$CALLER_PWD/$TARGET_WAVE" ;;
  esac
  SIM_EXTRA_ARGS+=("--vcd=$TARGET_WAVE")
fi
if [ -n "$PC_HIST" ] && [ "$PC_HIST" != "0" ]; then
  if [ "$PC_HIST" = "1" ]; then
    TARGET_PC_HIST="$OUT/run/pc_hist.txt"
  else
    TARGET_PC_HIST="$PC_HIST"
    case "$TARGET_PC_HIST" in
      /*) ;;
      *) TARGET_PC_HIST="$CALLER_PWD/$TARGET_PC_HIST" ;;
    esac
  fi
  SIM_EXTRA_ARGS+=("--pc-hist=$TARGET_PC_HIST")
fi
if [ -n "$LOAD_DATA" ]; then
  IFS=';' read -r -a _ld_items <<< "$LOAD_DATA"
  for _item in "${_ld_items[@]}"; do
    [ -z "$_item" ] && continue
    _ld_path="${_item%@*}"
    _ld_addr="${_item##*@}"
    case "$_ld_path" in
      /*) ;;
      *) _ld_path="$CALLER_PWD/$_ld_path" ;;
    esac
    SIM_EXTRA_ARGS+=("--load-data=${_ld_path}@${_ld_addr}")
  done
fi
if [ -n "$DUMP_MEM" ]; then
  IFS=';' read -r -a _dm_items <<< "$DUMP_MEM"
  for _item in "${_dm_items[@]}"; do
    [ -z "$_item" ] && continue
    _dm_addr="${_item%%:*}"
    _dm_rest="${_item#*:}"
    _dm_len="${_dm_rest%%:*}"
    _dm_out="${_dm_rest#*:}"
    case "$_dm_out" in
      /*) ;;
      *) _dm_out="$CALLER_PWD/$_dm_out" ;;
    esac
    rm -f "$_dm_out"
    SIM_EXTRA_ARGS+=("--dump-mem=${_dm_addr}:${_dm_len}:${_dm_out}")
  done
fi
if [ "${MEM_LATENCY:-0}" != "0" ]; then
  SIM_EXTRA_ARGS+=("--mem-latency=${MEM_LATENCY}")
fi
if [ "${MEM_STALL_SEED:-0}" != "0" ]; then
  SIM_EXTRA_ARGS+=("--mem-stall-seed=${MEM_STALL_SEED}")
fi
if [ -n "${MEM_STALL_MAX:-}" ]; then
  SIM_EXTRA_ARGS+=("--mem-stall-max=${MEM_STALL_MAX}")
fi

sim_rc=0
( cd "$OUT/run" && "$PICORV32_SIM" --bin="$OUT/$NAME.bin" --log="$OUT/run/picorv32_sim.log" -c "$MAX_CYCLES" "${SIM_EXTRA_ARGS[@]}" > sim_stdout.txt 2>&1 ) || sim_rc=$?
if [ "$sim_rc" -ne 0 ]; then
  echo "[ERROR] $NAME 仿真器异常退出 (exit=$sim_rc)，详见 $OUT/run/sim_stdout.txt" >&2
  cat "$OUT/run/sim_stdout.txt" >&2
  exit "$sim_rc"
fi
if [ ! -f "$OUT/run/picorv32_sim.log" ]; then
  echo "[ERROR] $NAME 未生成串口日志 $OUT/run/picorv32_sim.log" >&2
  exit 1
fi

# 3) 摘要
echo "== $NAME UART (PicoRV32) =="
cat "$OUT/run/picorv32_sim.log"
echo "== sim =="
cat "$OUT/run/sim_stdout.txt"
