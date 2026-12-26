#!/usr/bin/env bash
# cores/common/build_axi4_sim.sh -- 平台统一受控的声明式 AXI4 Verilator 仿真器构建入口
#
# 安全设计（收窄防作弊 TCB）：
#   参赛核仅需提交纯声明式 cores/<core>/core.yaml、RTL 顶层包装 (<core>_soc.sv/.v) 与
#   cores/<core>/adapter/rtl_files.f 清单，无需也不允许提交任意可执行 Shell 或 C++ 宿主机代码；
#   本脚本始终固定编译平台受保护的 cores/common/axi4_template/sim_main_{single,dual}.cpp，
#   从根源消除宿主机构建/仿真阶段伪造日志、篡改计时器或绕过编译规范的攻击面。
#
# rtl_files.f 纯声明式语法（每行一条，支持 # 注释与空行）：
#   rtl:<相对上游RTL目录路径>             引入上游 RTL 源文件 (.v/.vh/.sv/.svh/.vhd/.vhdl)
#   adapter:<相对cores/<core>/adapter路径> 引入适配器顶层包装 (.v/.vh/.sv/.svh)
#   incdir:rtl:<相对上游RTL目录路径>       追加上游 RTL 头文件搜索目录 (-I)
#   incdir:adapter:<相对adapter目录路径>   追加适配器头文件搜索目录 (-I)
#   define:<NAME>[=<VALUE>]                追加 Verilog 宏定义 (-D，仅限字母数字下划线)
#
# 用法：
#   bash cores/common/build_axi4_sim.sh --core <core_name> [--rtl-dir <dir>] [--out-dir <dir>]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"

CORE_NAME=""
CLI_RTL_DIR=""
CLI_OUT_DIR=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --core)
      CORE_NAME="${2:?missing value for --core}"
      shift 2
      ;;
    --rtl-dir)
      CLI_RTL_DIR="${2:?missing value for --rtl-dir}"
      shift 2
      ;;
    --out-dir)
      CLI_OUT_DIR="${2:?missing value for --out-dir}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 --core <core_name> [--rtl-dir <dir>] [--out-dir <dir>]"
      exit 0
      ;;
    *)
      if [ -z "$CORE_NAME" ]; then
        CORE_NAME="$1"
        shift
      else
        echo "[ERROR] 未知参数: $1" >&2
        exit 1
      fi
      ;;
  esac
done

if [ -z "$CORE_NAME" ]; then
  echo "[ERROR] 必须指定 --core <core_name>" >&2
  exit 1
fi
if ! [[ "$CORE_NAME" =~ ^[a-z0-9][a-z0-9_]*$ ]]; then
  echo "[ERROR] 非法处理器核名: $CORE_NAME" >&2
  exit 1
fi

CORE_DIR="$REPO/cores/$CORE_NAME"
CORE_YAML="$CORE_DIR/core.yaml"
ADAPTER_DIR="$CORE_DIR/adapter"
if [ ! -f "$CORE_YAML" ]; then
  echo "[ERROR] 未找到核心配置: $CORE_YAML" >&2
  exit 1
fi

# 由 Python 严格解析 core.yaml 与声明式 rtl_files.f，拒绝一切路径穿越与参数注入
mapfile -d '' PARSED_ITEMS < <(
  python3 - "$REPO" "$CORE_NAME" "$CLI_RTL_DIR" "$CLI_OUT_DIR" <<'PY'
import os
import re
import sys
from pathlib import Path
import yaml

repo = Path(sys.argv[1]).resolve()
core_name = sys.argv[2]
cli_rtl = sys.argv[3]
cli_out = sys.argv[4]

core_dir = (repo / "cores" / core_name).resolve()
adapter_dir = (core_dir / "adapter").resolve()
yaml_path = core_dir / "core.yaml"
doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}

src_cfg = doc.get("source") or {}
sim_cfg = doc.get("sim") or {}

local_env = str(src_cfg.get("local_env") or f"{core_name.upper()}_DIR").strip()
default_local = str(src_cfg.get("default_local_dir") or f"../_{core_name}_local").strip()

if cli_rtl:
    rtl_dir = Path(cli_rtl).expanduser().resolve()
elif local_env in os.environ and os.environ[local_env].strip():
    rtl_dir = Path(os.environ[local_env].strip()).expanduser().resolve()
else:
    rtl_dir = (repo / default_local).resolve()

if not rtl_dir.is_dir():
    print(f"[ERROR] 未找到外部 RTL 源码目录: {rtl_dir}", file=sys.stderr)
    sys.exit(1)

build_env = f"{core_name.upper()}_BUILD_DIR"
if cli_out:
    out_dir = Path(cli_out).expanduser().resolve()
elif build_env in os.environ and os.environ[build_env].strip():
    out_dir = Path(os.environ[build_env].strip()).expanduser().resolve()
else:
    out_dir = (Path.home() / f"{core_name}-build").resolve()

bus_topology = str(sim_cfg.get("bus_topology") or "single").strip()
if bus_topology not in ("single", "dual"):
    print(f"[ERROR] sim.bus_topology 非法: {bus_topology!r}（仅支持 single / dual）", file=sys.stderr)
    sys.exit(1)

top_module = str(sim_cfg.get("top_module") or f"{core_name}_soc").strip()
if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", top_module):
    print(f"[ERROR] sim.top_module 非法: {top_module!r}", file=sys.stderr)
    sys.exit(1)

log_file = str(sim_cfg.get("log_file") or f"{core_name}_sim.log").strip()
if not re.match(r"^[A-Za-z0-9_.-]+$", log_file) or ".." in log_file:
    print(f"[ERROR] sim.log_file 非法: {log_file!r}", file=sys.stderr)
    sys.exit(1)

flist_rel = str(sim_cfg.get("rtl_filelist") or f"cores/{core_name}/adapter/rtl_files.f").strip()
if flist_rel != f"cores/{core_name}/adapter/rtl_files.f":
    print(f"[ERROR] sim.rtl_filelist 必须为 cores/{core_name}/adapter/rtl_files.f，当前为 {flist_rel!r}", file=sys.stderr)
    sys.exit(1)
flist_path = (repo / flist_rel).resolve()
if not flist_path.is_file():
    print(f"[ERROR] 未找到声明式 RTL 清单: {flist_path}", file=sys.stderr)
    sys.exit(1)

ALLOWED_RTL_EXTS = {".v", ".vh", ".sv", ".svh"}
ALLOWED_ADAPTER_EXTS = {".v", ".vh", ".sv", ".svh"}
REL_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
DEFINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:=[A-Za-z0-9_]+)?$")


def resolve_safe(base_dir: Path, rel_str: str, *, allow_dir: bool = False, exts: set[str] | None = None) -> Path:
    if not rel_str or rel_str.startswith(("/", "\\", "-")) or ".." in Path(rel_str).parts or not REL_PATH_RE.match(rel_str):
        raise ValueError(f"非法相对路径 '{rel_str}'")
    target = (base_dir / rel_str).resolve()
    try:
        target.relative_to(base_dir)
    except ValueError as exc:
        raise ValueError(f"路径越界逃逸: '{rel_str}' -> {target}") from exc
    if allow_dir:
        if not target.is_dir():
            raise ValueError(f"目录不存在: {target}")
        return target
    if not target.is_file():
        raise ValueError(f"文件不存在: {target}")
    if exts is not None and target.suffix.lower() not in exts:
        raise ValueError(f"不允许的文件后缀 '{target.suffix}': {rel_str}（仅允许 {sorted(exts)}）")
    return target


rtl_sources: list[str] = []
incdirs: list[str] = []
defines: list[str] = []
has_adapter_rtl = False

for lineno, raw_line in enumerate(flist_path.read_text(encoding="utf-8").splitlines(), 1):
    line = raw_line.split("#", 1)[0].strip()
    if not line:
        continue
    try:
        if line.startswith("rtl:"):
            p = resolve_safe(rtl_dir, line[4:].strip(), exts=ALLOWED_RTL_EXTS)
            rtl_sources.append(str(p))
        elif line.startswith("adapter:"):
            p = resolve_safe(adapter_dir, line[8:].strip(), exts=ALLOWED_ADAPTER_EXTS)
            rtl_sources.append(str(p))
            has_adapter_rtl = True
        elif line.startswith("incdir:rtl:"):
            d = resolve_safe(rtl_dir, line[11:].strip(), allow_dir=True)
            incdirs.append(str(d))
        elif line.startswith("incdir:adapter:"):
            d = resolve_safe(adapter_dir, line[15:].strip(), allow_dir=True)
            incdirs.append(str(d))
        elif line.startswith("define:"):
            val = line[7:].strip()
            if not DEFINE_RE.match(val):
                raise ValueError(f"非法 define 语法 '{val}'")
            defines.append(val)
        else:
            raise ValueError(f"不支持的清单指令 '{line}'（仅允许 rtl:/adapter:/incdir:rtl:/incdir:adapter:/define:）")
    except ValueError as exc:
        print(f"[ERROR] {flist_rel}:{lineno}: {exc}", file=sys.stderr)
        sys.exit(1)

if not rtl_sources or not has_adapter_rtl:
    print(f"[ERROR] {flist_rel} 至少需包含 1 份 adapter:<top>.sv/.v 包装源码", file=sys.stderr)
    sys.exit(1)

# 源码层静态安全预扫描（同时覆盖外部上游 RTL 与仓内 adapter 包装，阻断宿主机代码注入与越界 `include）
COMMENT_BLOCK_RE = re.compile(r"/\*.*?\*/", re.S)
COMMENT_LINE_RE = re.compile(r"//[^\n]*")
FORBIDDEN_RTL_SRC_PATTERNS = (
    (re.compile(r"\$c(?:32|64)?\s*\("), "Verilator $c() 原始 C++ 代码嵌入原语"),
    (re.compile(r"\b(?:import|export)\s+\"DPI(?:-C)?\""), "SystemVerilog DPI-C 外部函数绑定"),
    (re.compile(r"\$system\s*\("), "Verilog $system() 宿主机命令执行系统任务"),
    (re.compile(r"\$(?:fopen|fclose|fdump|fgets|fscanf|fread|fwrite|fdisplay|fstrobe|fmonitor)\b"), "Verilog 文件 I/O 系统任务"),
    (re.compile(r"\$(?:readmem[bh]|writemem[bh])\b"), "Verilog $readmem/$writemem 任意文件读写任务"),
    (re.compile(r"verilator\s+public|/\*\s*verilator\s+public"), "Verilator public 内部状态暴露指令"),
)
UNSAFE_INCLUDE_RE = re.compile(r"`include\s+[\"<]([^\">]+)[\">]")


def audit_rtl_source_file(fp: Path) -> None:
    raw = fp.read_text(encoding="utf-8", errors="replace")
    stripped = COMMENT_LINE_RE.sub("", COMMENT_BLOCK_RE.sub(" ", raw))
    for rx, desc in FORBIDDEN_RTL_SRC_PATTERNS:
        m = rx.search(stripped)
        if m:
            raise ValueError(f"安全红线：RTL 源码 {fp.name} 包含禁止的宿主机交互原语 '{m.group(0)}' ({desc})")
    for m_inc in UNSAFE_INCLUDE_RE.finditer(stripped):
        inc_target = m_inc.group(1).strip()
        if inc_target.startswith(("/", "\\")) or ".." in Path(inc_target).parts:
            raise ValueError(f"安全红线：RTL 源码 {fp.name} 包含越界或绝对路径 `include '{inc_target}'")


scan_files: set[Path] = {Path(s) for s in rtl_sources}
for inc_d in incdirs:
    for ext in ALLOWED_RTL_EXTS:
        scan_files.update(Path(inc_d).rglob(f"*{ext}"))
for sf in sorted(scan_files):
    if sf.is_file():
        try:
            audit_rtl_source_file(sf)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)

sim_main = repo / "cores" / "common" / "axi4_template" / (
    "sim_main_dual.cpp" if bus_topology == "dual" else "sim_main_single.cpp"
)
if not sim_main.is_file():
    print(f"[ERROR] 平台 AXI4 通用驱动缺失: {sim_main}", file=sys.stderr)
    sys.exit(1)

out_records = [
    f"OUT_DIR={out_dir}",
    f"TOP_MODULE={top_module}",
    f"LOG_FILE={log_file}",
    f"BUS_TOPOLOGY={bus_topology}",
    f"SIM_MAIN={sim_main}",
]
for d in incdirs:
    out_records.append(f"INCDIR={d}")
for df in defines:
    out_records.append(f"DEFINE={df}")
for s in rtl_sources:
    out_records.append(f"SRC={s}")

sys.stdout.write("\0".join(out_records) + "\0")
PY
)

BUILD_DIR=""
TOP_MODULE=""
LOG_FILE=""
BUS_TOPOLOGY=""
SIM_MAIN=""
VERILATOR_INC_ARGS=()
VERILATOR_DEF_ARGS=()
RTL_SRCS=()

for item in "${PARSED_ITEMS[@]}"; do
  case "$item" in
    OUT_DIR=*) BUILD_DIR="${item#OUT_DIR=}" ;;
    TOP_MODULE=*) TOP_MODULE="${item#TOP_MODULE=}" ;;
    LOG_FILE=*) LOG_FILE="${item#LOG_FILE=}" ;;
    BUS_TOPOLOGY=*) BUS_TOPOLOGY="${item#BUS_TOPOLOGY=}" ;;
    SIM_MAIN=*) SIM_MAIN="${item#SIM_MAIN=}" ;;
    INCDIR=*) VERILATOR_INC_ARGS+=("-I${item#INCDIR=}") ;;
    DEFINE=*) VERILATOR_DEF_ARGS+=("-D${item#DEFINE=}") ;;
    SRC=*) RTL_SRCS+=("${item#SRC=}") ;;
  esac
done

CORE_UPPER="$(echo "$CORE_NAME" | tr '[:lower:]' '[:upper:]')"
OUT_BIN_NAME="V${CORE_NAME}_soc"

mkdir -p "$BUILD_DIR"
rm -f "$BUILD_DIR/V${TOP_MODULE}"* "$BUILD_DIR/${OUT_BIN_NAME}"* "$BUILD_DIR"/*.o "$BUILD_DIR"/*.d

echo "[INFO] Verilating ${CORE_NAME} via platform AXI4 TCB (topology=${BUS_TOPOLOGY}, top=${TOP_MODULE}) -> ${BUILD_DIR}/${OUT_BIN_NAME}"
# 阶段 1：仅生成 Verilator C++ 模型源码与 Makefile（暂不执行 --build），以便对宏展开/降级后的 C++ 产物做安全审计
verilator \
  --cc --exe --trace \
  --Mdir "$BUILD_DIR" \
  --top-module "$TOP_MODULE" \
  -o "$OUT_BIN_NAME" \
  -CFLAGS "-O3 -std=c++17 -I$REPO/cores/common -DAXI4_DUT_HEADER=\"\\\"V${TOP_MODULE}.h\\\"\" -DAXI4_DUT_CLASS=V${TOP_MODULE} -DAXI4_DEFAULT_LOG=\"\\\"${LOG_FILE}\\\"\" -DAXI4_TRAP_TAG=\"\\\"${CORE_UPPER}_TRAP\\\"\"" \
  -Wno-WIDTH -Wno-CASEINCOMPLETE -Wno-UNUSED -Wno-UNOPTFLAT \
  "${VERILATOR_INC_ARGS[@]}" \
  "${VERILATOR_DEF_ARGS[@]}" \
  "${RTL_SRCS[@]}" \
  "$SIM_MAIN"

# 阶段 2：审计降级后的 Verilator C++ 产物，彻底阻断通过宏拼接混淆绕过源码扫描的 DPI-C / $system / 文件 I/O / 原始 C++ 注入
python3 - "$BUILD_DIR" "$TOP_MODULE" <<'PY'
import re
import shutil
import sys
from pathlib import Path

bdir = Path(sys.argv[1]).resolve()
top_mod = sys.argv[2]

FORBIDDEN_CPP_PATTERNS = (
    (re.compile(r"\bsvdpi\.h\b|__Vdpiimwrap|__Vdpiexwrap|\bVerilatedDpi\b"), "DPI-C 外部符号绑定"),
    (re.compile(r"\bVL_SYSTEM_[A-Z0-9_]+\b"), "Verilog $system() 宿主机命令调用"),
    (re.compile(r"\bVL_(?:FOPEN|FCLOSE|FWRITE|FDISPLAY|FGETS|FSCANF|FREAD|FDUMP)_[A-Z0-9_]*\b"), "Verilog 文件 I/O 系统调用"),
    (re.compile(r"\bVL_(?:READMEM|WRITEMEM|VALUEPLUSARGS)_[A-Z0-9_]*\b"), "Verilog 外部文件读写或参数注入"),
    (re.compile(r"\b(?:popen|pclose|dlopen|dlsym|fork|vfork|execve|execl|execlp|execvp|symlink|unlink|chmod)\s*\("), "危险 POSIX 宿主机系统调用"),
    (re.compile(r"(?:\bstd::|\b::)?system\s*\("), "C/C++ system() 命令执行调用"),
    (re.compile(r"\bstd::(?:ofstream|ifstream|fstream|filesystem)\b|\bfopen\s*\(|\bfreopen\s*\("), "未授权 C/C++ 文件流访问"),
    (re.compile(r"Host\s+timer\s+reads:|Executed\s+cycles:"), "伪造平台主机计时审计输出"),
)

gen_files = sorted(list(bdir.glob(f"V{top_mod}*.cpp")) + list(bdir.glob(f"V{top_mod}*.h")))
if not gen_files:
    shutil.rmtree(bdir, ignore_errors=True)
    print(f"[ERROR] Verilator 未在 {bdir} 生成预期模型源码 V{top_mod}*.cpp", file=sys.stderr)
    sys.exit(1)

for gf in gen_files:
    txt = gf.read_text(encoding="utf-8", errors="replace")
    for rx, desc in FORBIDDEN_CPP_PATTERNS:
        m = rx.search(txt)
        if m:
            shutil.rmtree(bdir, ignore_errors=True)
            print(
                f"[ERROR] 安全红线：生成的 Verilator 模型 {gf.name} 检出禁止的宿主机交互符号 '{m.group(0)}' ({desc})，已中止编译并清理产物",
                file=sys.stderr,
            )
            sys.exit(1)
PY

# 阶段 3：C++ 降级产物审计通过，并行编译生成最终仿真器二进制
make -C "$BUILD_DIR" -f "V${TOP_MODULE}.mk" -j 4

ls -lh "$BUILD_DIR/$OUT_BIN_NAME"
echo "[ OK ] Platform-built AXI4 Verilator simulator ready: $BUILD_DIR/$OUT_BIN_NAME"
