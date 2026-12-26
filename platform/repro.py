#!/usr/bin/env python3
"""RISC-V 评测平台失败用例一键复现打包与带波形重跑工具 (repro.py)

功能：
  1. 自动从最新评测结果（build/compare_*.json 或 build/*/results.json）发现全部失败/超时用例，
     也支持通过 --core 与 --test 显式指定任意核与测试程序（含 PASS 用例的波形采集）；
  2. 在隔离目录中开启波形（WAVE=1 -> PicoRV32: wave.vcd / Ibex: wave.fst）与逐指令追踪
     （IBEX_TRACE=1）重新运行被测用例，核验故障是否稳定复现；
  3. 打包生成自包含复现目录与 .tar.gz 归档（build/repro/<core>_<test>_<timestamp>/）：
       - manifest.json      : 完整环境、Git commit（含上游核仓）、工具链版本、复现状态与 SHA-256 清单
       - repro.sh           : 一键复现脚本（默认直接用打包二进制秒级带波形重跑，支持 --rebuild 从源码重编）
       - README_REPRO.md    : 故障摘要、TOHOST/TESTNUM 解码、GTKWave 查看命令与日志片段
       - configs/           : core.yaml 与 test.yaml 快照
       - artifacts/         : ELF / BIN / DIS / size.txt / UART 日志 / 仿真日志 / 波形 / trace
  4. 支持 --replay <bundle目录或.tar.gz> 一键解包并执行复现验证。

用法示例：
  # 列出最新评测中的所有失败用例
  python3 platform/repro.py --list

  # 自动为全部失败用例重跑带波形并打复现包
  python3 platform/repro.py

  # 显式为指定核与测试程序打带波形复现包（可选透传访存延迟与随机总线反压）
  python3 platform/repro.py --core picorv32 --test m_edge
  python3 platform/repro.py --core picorv32 --test mem_align --mem-stall-seed 42 --mem-stall-max 3

  # 离线仅打包已有 build/ 产物（不重新运行仿真）
  python3 platform/repro.py --core picorv32 --test m_edge --no-rerun

  # 从已有复现包目录或 .tar.gz 一键重放验证
  python3 platform/repro.py --replay build/repro/picorv32_m_edge_<ts>.tar.gz
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

PLATFORM_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLATFORM_DIR.parent
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

from provenance import safe_extract_snapshot  # noqa: E402
from report import discover_default_input  # noqa: E402
from sandbox import (  # noqa: E402
    DEFAULT_SANDBOX_IMAGE,
    SandboxConfig,
    resolve_effective_docker_bin,
    run_test_in_docker_sandbox,
    sandbox_temp_base_dir,
    validate_core_env,
    verify_sandbox_ready,
)
from runner import (  # noqa: E402
    ST_FAIL_COMPILE,
    ST_FAIL_SIM,
    ST_FAIL_WRONG,
    ST_TIMEOUT,
    VIS_HIDDEN,
    VIS_PUBLIC,
    CoreConfig,
    _parse_hex_input_file,
    _resolve_within_dir,
    discover_yamls,
    load_core_config,
    parse_log_metrics,
    parse_sim_microarch_counters,
    resolve_effective_march,
    safe_rel,
    sanitize_hidden_reason,
)

FAILURE_STATUSES = {ST_FAIL_WRONG, ST_FAIL_COMPILE, ST_FAIL_SIM, ST_TIMEOUT}


@dataclass
class ReproTarget:
    core: str
    test_name: str
    suite: str = ""
    rel_dir: str = ""
    original_status: str = "MANUAL"
    original_reason: str = ""
    source_json: str = ""
    visibility: str = VIS_PUBLIC
    cycles: int | None = None
    instret: int | None = None
    cpi: float | None = None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_cmd_capture(cmd: list[str], cwd: Path | None = None, timeout: float = 10.0) -> str:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            errors="replace",
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return out.splitlines()[0] if out else ""
    except Exception:
        return ""


def collect_git_info(repo_dir: Path) -> dict[str, Any]:
    if not (repo_dir / ".git").exists():
        return {"present": False, "path": str(repo_dir)}
    commit = run_cmd_capture(["git", "rev-parse", "HEAD"], cwd=repo_dir)
    short = run_cmd_capture(["git", "rev-parse", "--short", "HEAD"], cwd=repo_dir)
    branch = run_cmd_capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir)
    dirty_out = run_cmd_capture(["git", "status", "--porcelain"], cwd=repo_dir)
    return {
        "present": True,
        "commit": commit,
        "short_commit": short,
        "branch": branch,
        "dirty": bool(dirty_out),
    }


def collect_toolchain_info() -> dict[str, str]:
    return {
        "gcc": run_cmd_capture(["riscv64-unknown-elf-gcc", "--version"]),
        "verilator": run_cmd_capture(["verilator", "--version"]),
        "python": sys.version.splitlines()[0],
    }


def find_test_yaml_map(
    bench_root: Path,
    extra_bench_dirs: list[Path] | None = None,
) -> dict[str, tuple[Path, dict[str, Any]]]:
    mapping: dict[str, tuple[Path, dict[str, Any]]] = {}
    for yp in discover_yamls(bench_root):
        doc = yaml.safe_load(yp.read_text(encoding="utf-8")) or {}
        name = doc.get("name")
        if name:
            doc["visibility"] = str(doc.get("visibility") or VIS_PUBLIC)
            mapping[name] = (yp, doc)
    for ed in (extra_bench_dirs or []):
        if ed.is_dir():
            for yp in discover_yamls(ed):
                doc = yaml.safe_load(yp.read_text(encoding="utf-8")) or {}
                name = doc.get("name")
                if name and name not in mapping:
                    doc["visibility"] = str(doc.get("visibility") or VIS_HIDDEN)
                    mapping[name] = (yp, doc)
    return mapping


def discover_failure_targets(from_path: Path | None) -> tuple[Path, list[ReproTarget]]:
    if from_path is not None:
        src = from_path
    else:
        _, src = discover_default_input()
    if not src.exists():
        raise FileNotFoundError(f"结果文件不存在: {src}")

    data = json.loads(src.read_text(encoding="utf-8"))
    targets: list[ReproTarget] = []

    if "cores" in data and "rows" in data:
        cores = data["cores"]
        for row in data["rows"]:
            for cname in cores:
                item = row.get(cname) or {}
                st = item.get("status", "")
                if st in FAILURE_STATUSES:
                    rel_d = str(item.get("rel_dir", ""))
                    vis = str(
                        item.get("visibility")
                        or row.get("visibility")
                        or (VIS_HIDDEN if rel_d.startswith("<hidden>") else VIS_PUBLIC)
                    )
                    targets.append(
                        ReproTarget(
                            core=cname,
                            test_name=row["name"],
                            suite=row.get("suite", ""),
                            rel_dir=rel_d,
                            original_status=st,
                            original_reason=item.get("reason", ""),
                            source_json=safe_rel(src),
                            visibility=vis,
                            cycles=item.get("cycles"),
                            instret=item.get("instret"),
                            cpi=item.get("cpi"),
                        )
                    )
    elif "core" in data and "results" in data:
        cname = data["core"]
        for item in data["results"]:
            st = item.get("status", "")
            if st in FAILURE_STATUSES:
                rel_d = str(item.get("rel_dir", ""))
                vis = str(
                    item.get("visibility")
                    or (VIS_HIDDEN if rel_d.startswith("<hidden>") else VIS_PUBLIC)
                )
                targets.append(
                    ReproTarget(
                        core=cname,
                        test_name=item["name"],
                        suite=item.get("suite", ""),
                        rel_dir=rel_d,
                        original_status=st,
                        original_reason=item.get("reason", ""),
                        source_json=safe_rel(src),
                        visibility=vis,
                        cycles=item.get("cycles"),
                        instret=item.get("instret"),
                        cpi=item.get("cpi"),
                    )
                )
    else:
        raise ValueError(f"无法识别的结果 JSON 格式: {src}")

    return src, targets


def decode_riscv_tests_failure(uart_text: str, test_dir: Path, test_name: str, dis_path: Path | None) -> dict[str, Any] | None:
    """若为 riscv-tests 风格失败，解析 TOHOST / TESTNUM 并在 .S / .dis 中定位相关上下文。"""
    m_tohost = re.search(r"TOHOST=([0-9a-fA-F]+)", uart_text)
    m_fail = re.search(r"RESULT:\s*FAIL\s+([0-9a-fA-F]+)", uart_text)
    if not m_tohost and not m_fail:
        return None
    tohost_val = int(m_tohost.group(1), 16) if m_tohost else None
    if not m_fail and tohost_val == 1:
        # TOHOST == 1 代表 riscv-tests PASS，无需解码失败编号
        return None
    fail_code = int(m_fail.group(1), 16) if m_fail else (tohost_val >> 1 if tohost_val is not None else None)
    info: dict[str, Any] = {
        "tohost_hex": f"0x{tohost_val:08x}" if tohost_val is not None else None,
        "testnum": fail_code,
        "source_excerpt": "",
        "dis_excerpt": "",
    }
    if fail_code is None:
        return info

    # 在 .S 中定位 TEST_CASE( <fail_code>, ... ) 或 test_<fail_code>:
    asm_path = test_dir / f"{test_name}.S"
    if asm_path.exists():
        asm_lines = asm_path.read_text(encoding="utf-8", errors="replace").splitlines()
        pat = re.compile(rf"(?:TEST_CASE|TEST_[A-Z0-9_]+)\s*\(\s*{fail_code}\b|test_{fail_code}\s*:")
        for idx, line in enumerate(asm_lines):
            if pat.search(line):
                lo = max(0, idx - 2)
                hi = min(len(asm_lines), idx + 8)
                info["source_file"] = safe_rel(asm_path)
                info["source_line"] = idx + 1
                info["source_excerpt"] = "\n".join(
                    f"{ln:4d}: {asm_lines[ln - 1]}" for ln in range(lo + 1, hi + 1)
                )
                break

    # 在 .dis 中定位 <test_<fail_code>> 标签
    if dis_path and dis_path.exists():
        dis_lines = dis_path.read_text(encoding="utf-8", errors="replace").splitlines()
        pat_dis = re.compile(rf"<test_{fail_code}>:")
        for idx, line in enumerate(dis_lines):
            if pat_dis.search(line):
                hi = min(len(dis_lines), idx + 14)
                info["dis_excerpt"] = "\n".join(dis_lines[idx:hi])
                break
    return info


def build_repro_script(
    core_cfg: CoreConfig,
    test_name: str,
    rel_dir: str,
    max_cycles: int,
    wave_filename: str | None,
    test_doc: dict[str, Any] | None = None,
    bundled_inputs: list[tuple[str, int]] | None = None,
    mem_latency: int = 0,
    mem_stall_seed: int = 0,
    mem_stall_max: int | None = None,
) -> str:
    """生成自包含的 repro.sh：默认秒级直接用打包二进制重跑仿真，--rebuild 可从源码全量重编。"""
    is_ibex = (core_cfg.name == "ibex" or core_cfg.name.startswith("ibex_")) and core_cfg.bus_protocol not in ("axi4", "axi4_lite")
    adapter_build_sh = core_cfg.yaml_path.parent / "adapter" / "build_sim.sh"
    if not adapter_build_sh.is_file():
        adapter_build_sh = REPO_ROOT / "cores" / core_cfg.name / "adapter" / "build_sim.sh"
    is_shared_base_verilator = (not is_ibex) and core_cfg.backend == "verilator" and adapter_build_sh.is_file()
    log_name = core_cfg.log_file
    default_wave = wave_filename or ("wave.fst" if is_ibex else "wave.vcd")
    doc = test_doc or {}
    chk_cfg = doc.get("check") or {}
    chk_mode = chk_cfg.get("mode", "uart_regex")
    has_dump = chk_mode in ("memory_compare", "signature")
    dump_file = str(chk_cfg.get("dump_file") or "mem_dump.bin")
    dump_addr = int(chk_cfg.get("dump_addr", 0)) if has_dump else 0
    dump_length = int(chk_cfg.get("dump_length", 0)) if has_dump else 0
    inputs_spec = bundled_inputs or []

    run_script_rel = safe_rel(core_cfg.run_script)
    rebuild_env_parts = [
        'OUT_ROOT="$REPLAY_DIR"',
        'WAVE="$ENABLE_WAVE"',
    ]
    if is_ibex:
        rebuild_env_parts.append('IBEX_TRACE="$ENABLE_WAVE"')
    for ek, ev in core_cfg.env.items():
        rebuild_env_parts.append(f'{ek}="{ev}"')
    if doc.get("isa", {}).get("march"):
        eff_march = resolve_effective_march(doc["isa"]["march"], core_cfg)
        rebuild_env_parts.append(f'ARCH="{eff_march}"')
    if doc.get("build", {}).get("opt"):
        rebuild_env_parts.append(f'OPT="{doc["build"]["opt"]}"')
    extra_list = [str(x) for x in (doc.get("build", {}).get("extra_cflags") or [])]
    has_csr_instret = (
        ("Zicsr" in core_cfg.isa_extensions or "Zicntr" in core_cfg.isa_extensions)
        and core_cfg.instret_source != "none"
    )
    if not has_csr_instret and "-DBENCH_NO_CSR" not in extra_list:
        extra_list.append("-DBENCH_NO_CSR")
    if extra_list:
        rebuild_env_parts.append(f'EXTRA_CFLAGS="{" ".join(extra_list)}"')
    defines = doc.get("build", {}).get("defines") or {}
    if "ITERATIONS" in defines:
        rebuild_env_parts.append(f'CM_ITERS="{defines["ITERATIONS"]}"')
    if "GLOBAL_SCALE_FACTOR" in defines:
        rebuild_env_parts.append(f'EMBENCH_GSF="{defines["GLOBAL_SCALE_FACTOR"]}"')
    if inputs_spec:
        ld_rebuild = ";".join(
            f"$BUNDLE_DIR/artifacts/inputs/{fname}@0x{addr:08x}" for fname, addr in inputs_spec
        )
        rebuild_env_parts.append(f'LOAD_DATA="{ld_rebuild}"')
    if has_dump:
        rebuild_env_parts.append(
            f'DUMP_MEM="0x{dump_addr:08x}:{dump_length}:$REPLAY_DIR/$TEST_NAME/run/{dump_file}"'
        )
    if mem_latency > 0:
        rebuild_env_parts.append(f'MEM_LATENCY="{mem_latency}"')
    if mem_stall_seed > 0:
        rebuild_env_parts.append(f'MEM_STALL_SEED="{mem_stall_seed}"')
    if mem_stall_max is not None:
        rebuild_env_parts.append(f'MEM_STALL_MAX="{mem_stall_max}"')
    rebuild_env_str = " ".join(rebuild_env_parts)

    lines = [
        "#!/usr/bin/env bash",
        f"# 自动生成的失败用例一键复现脚本 ({core_cfg.name} / {test_name})",
        "# 用法:",
        "#   bash repro.sh             # 使用打包好的二进制产物直接重跑仿真（默认开启波形，秒级复现）",
        "#   bash repro.sh --no-wave   # 快速重跑但不落盘波形",
        "#   bash repro.sh --rebuild   # 回到仓库源码通过 flow 脚本重新编译并带波形仿真",
        "set -euo pipefail",
        "",
        'BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
        'REPLAY_DIR="$BUNDLE_DIR/replay_run"',
        "REBUILD=0",
        "ENABLE_WAVE=1",
        'for arg in "$@"; do',
        '  case "$arg" in',
        "    --rebuild) REBUILD=1 ;;",
        "    --no-wave) ENABLE_WAVE=0 ;;",
        "    -h|--help)",
        '      echo "Usage: bash repro.sh [--rebuild] [--no-wave]"',
        "      exit 0 ;;",
        "    *)",
        '      echo "[ERROR] Unknown option: $arg" >&2',
        "      exit 1 ;;",
        "  esac",
        "done",
        "",
        f'CORE="{core_cfg.name}"',
        f'TEST_NAME="{test_name}"',
        f'REL_DIR="{rel_dir}"',
        f"MAX_CYCLES={max_cycles}",
        "",
        'if [ "$REBUILD" -eq 1 ]; then',
        f'  REPO_ROOT="${{REPO_ROOT:-{REPO_ROOT.as_posix()}}}"',
        f'  if [ ! -f "$REPO_ROOT/{run_script_rel}" ]; then',
        '    echo "[ERROR] 未找到仓库脚本，请通过 REPO_ROOT=<路径> 指定 riscv-eval-platform 根目录" >&2',
        "    exit 1",
        "  fi",
        '  mkdir -p "$REPLAY_DIR"',
        '  echo "[INFO] 从源码重新编译并运行: $CORE / $TEST_NAME (WAVE=$ENABLE_WAVE)"',
        f'  {rebuild_env_str} bash "$REPO_ROOT/{run_script_rel}" "$REPO_ROOT/$REL_DIR" "$MAX_CYCLES"',
        "  exit $?",
        "fi",
        "",
        'mkdir -p "$REPLAY_DIR"',
    ]

    if is_shared_base_verilator:
        sim_env_var = f"{core_cfg.name.upper()}_SIM"
        sim_default = core_cfg.env.get(sim_env_var) or f"$HOME/{core_cfg.name}-build/V{core_cfg.name}_soc"
        sim_label = core_cfg.display_name or core_cfg.name
        build_hint = f"cores/{core_cfg.name}/adapter/build_sim.sh"
        extra_io_lines: list[str] = []
        for fname, addr in inputs_spec:
            extra_io_lines.append(
                f'SIM_ARGS+=("--load-data=$BUNDLE_DIR/artifacts/inputs/{fname}@0x{addr:08x}")'
            )
        if has_dump:
            extra_io_lines.append(f'rm -f "$REPLAY_DIR/{dump_file}"')
            extra_io_lines.append(
                f'SIM_ARGS+=("--dump-mem=0x{dump_addr:08x}:{dump_length}:$REPLAY_DIR/{dump_file}")'
            )
        if mem_latency > 0:
            extra_io_lines.append(f'SIM_ARGS+=("--mem-latency={mem_latency}")')
        if mem_stall_seed > 0:
            extra_io_lines.append(f'SIM_ARGS+=("--mem-stall-seed={mem_stall_seed}")')
        if mem_stall_max is not None:
            extra_io_lines.append(f'SIM_ARGS+=("--mem-stall-max={mem_stall_max}")')
        lines += [
            f'SIM="${{{sim_env_var}:-{sim_default}}}"',
            'SIM="${SIM/#\\~/$HOME}"',
            'BIN="$BUNDLE_DIR/artifacts/' + test_name + '.bin"',
            'if [ ! -x "$SIM" ]; then',
            f'  echo "[ERROR] 未找到 {sim_label} 仿真器: $SIM" >&2',
            f'  echo "        请先编译: bash {build_hint}" >&2',
            "  exit 1",
            "fi",
            'if [ ! -f "$BIN" ]; then',
            '  echo "[ERROR] 复现包缺少二进制文件: $BIN" >&2',
            "  exit 1",
            "fi",
            "SIM_ARGS=()",
            'if [ "$ENABLE_WAVE" -eq 1 ]; then',
            f'  SIM_ARGS+=("--vcd=$REPLAY_DIR/{default_wave}")',
            "fi",
            *extra_io_lines,
            'echo "[INFO] 直接重放二进制: $BIN -> $REPLAY_DIR"',
            "sim_rc=0",
            f'( cd "$REPLAY_DIR" && "$SIM" --bin="$BIN" --log="$REPLAY_DIR/{log_name}" -c "$MAX_CYCLES" "${{SIM_ARGS[@]}}" > sim_stdout.txt 2>&1 ) || sim_rc=$?',
            f'echo "== UART ({log_name}) =="',
            f'[ -f "$REPLAY_DIR/{log_name}" ] && cat "$REPLAY_DIR/{log_name}" || true',
            'echo "== SIM STDOUT (exit=$sim_rc) =="',
            'cat "$REPLAY_DIR/sim_stdout.txt"',
            'if [ "$ENABLE_WAVE" -eq 1 ] && [ -f "$REPLAY_DIR/' + default_wave + '" ]; then',
            f'  echo "[ OK ] 复现波形已生成: $REPLAY_DIR/{default_wave}"',
            "fi",
            'exit "$sim_rc"',
        ]
    elif is_ibex:
        ibex_sim_default = core_cfg.env.get(
            "IBEX_SIM",
            "$HOME/ibex-build/lowrisc_ibex_ibex_simple_system_0/sim-verilator/Vibex_simple_system",
        )
        lines += [
            f'SIM="${{IBEX_SIM:-{ibex_sim_default}}}"',
            'SIM="${SIM/#\\~/$HOME}"',
            'ELF="$BUNDLE_DIR/artifacts/' + test_name + '.elf"',
            'VMEM="$BUNDLE_DIR/artifacts/' + test_name + '.merged.vmem"',
            'if [ ! -x "$SIM" ]; then',
            '  echo "[ERROR] 未找到 Ibex 仿真器: $SIM" >&2',
            "  exit 1",
            "fi",
            'if [ -f "$VMEM" ]; then',
            '  MEM_ARG="--meminit=ram,$VMEM,vmem"',
            'elif [ -f "$ELF" ]; then',
            '  MEM_ARG="--raminit=$ELF"',
            "else",
            '  echo "[ERROR] 复现包缺少 ELF/VMEM 文件: $ELF" >&2',
            "  exit 1",
            "fi",
            "SIM_ARGS=()",
            'if [ "$ENABLE_WAVE" -eq 1 ]; then',
            f'  SIM_ARGS+=("--trace=$REPLAY_DIR/{default_wave}")',
            "fi",
            'echo "[INFO] 直接重放镜像: $MEM_ARG -> $REPLAY_DIR"',
            "sim_rc=0",
            f'( cd "$REPLAY_DIR" && "$SIM" "$MEM_ARG" -c "$MAX_CYCLES" "${{SIM_ARGS[@]}}" > sim_stdout.txt 2>&1 ) || sim_rc=$?',
        ]
        if has_dump:
            lines += [
                f'if [ "$sim_rc" -eq 0 ] && [ -f "$REPLAY_DIR/{log_name}" ]; then',
                f'  python3 - "$REPLAY_DIR/{log_name}" "0x{dump_addr:08x}" "{dump_length}" "$REPLAY_DIR/{dump_file}" <<\'PY\'',
                "import re, sys",
                "from pathlib import Path",
                "text = Path(sys.argv[1]).read_text(encoding='utf-8', errors='replace')",
                "target_addr = int(sys.argv[2], 0); target_len = int(sys.argv[3], 0); out_p = Path(sys.argv[4])",
                "blocks = {}; cur_a = None; cur_l = None; cur_b = bytearray()",
                "for ln in text.splitlines():",
                "    m = re.match(r'^MEMDUMP_BEGIN\\s+([0-9a-fA-Fx]+)\\s+([0-9a-fA-Fx]+)\\s*$', ln.strip())",
                "    if m: cur_a = int(m.group(1), 16); cur_l = int(m.group(2), 16); cur_b = bytearray(); continue",
                "    if cur_a is not None:",
                "        if ln.strip() == 'MEMDUMP_END': blocks[cur_a] = bytes(cur_b[:cur_l]); cur_a = None; continue",
                "        mw = re.match(r'^MEMDUMP_WORD\\s+([0-9a-fA-Fx]+)\\s*$', ln.strip())",
                "        if mw: cur_b.extend(int(mw.group(1), 16).to_bytes(4, 'little'))",
                "if target_addr in blocks and len(blocks[target_addr]) >= target_len:",
                "    out_p.write_bytes(blocks[target_addr][:target_len])",
                "PY",
                "fi",
            ]
        lines += [
            f'echo "== UART ({log_name}) =="',
            f'[ -f "$REPLAY_DIR/{log_name}" ] && cat "$REPLAY_DIR/{log_name}" || true',
            'echo "== SIM STDOUT (exit=$sim_rc) =="',
            'cat "$REPLAY_DIR/sim_stdout.txt"',
            'if [ "$ENABLE_WAVE" -eq 1 ] && [ -f "$REPLAY_DIR/' + default_wave + '" ]; then',
            f'  echo "[ OK ] 复现波形已生成: $REPLAY_DIR/{default_wave}"',
            "fi",
            'exit "$sim_rc"',
        ]
    else:
        # 通用兜底：其他未来接入核自动走 --rebuild 路径
        lines += [
            'echo "[INFO] 通用核模式：调用 flow 脚本重新运行..."',
            'exec bash "$0" --rebuild "$@"',
        ]

    return "\n".join(lines) + "\n"


def render_readme_repro(
    manifest: dict[str, Any],
    uart_excerpt: str,
    sim_stdout_excerpt: str,
    rt_decode: dict[str, Any] | None,
) -> str:
    core = manifest["core"]
    test_name = manifest["test_name"]
    wave_rel = manifest.get("wave_file")
    lines = [
        f"# 失败用例复现包：`{core}` / `{test_name}`",
        "",
        "## 一、复现摘要",
        "",
        f"- **创建时间**：`{manifest['created_at']}`",
        f"- **被测核**：`{core}`（{manifest['core_display_name']}）",
        f"- **测试程序**：`{test_name}`（层级 `{manifest['suite']}`，路径 `{manifest['rel_dir']}`）",
        f"- **原始判定**：`{manifest['original_status']}`（{manifest['original_reason'] or '-'}）",
        f"- **本次重跑判定**：`{manifest['repro_status']}`（{manifest['repro_reason'] or '-'}）",
        f"- **故障复现确认**：**{'✅ 已稳定复现' if manifest['reproduced'] else 'ℹ️ 状态与原始记录不同/手动采样'}**",
        f"- **指标快照**：`cycles={manifest['cycles']}` · `instret={manifest['instret']}` · `cpi={manifest['cpi']}`"
        + (f" · `bus_wait_cycles={manifest['bus_wait_cycles']}`" if manifest.get("bus_wait_cycles") is not None else ""),
        f"- **波形文件**：`{wave_rel or '未采集 (--no-wave)'}`",
        f"- **平台 Git**：`{manifest['git']['platform'].get('short_commit', '-')}` (`{manifest['git']['platform'].get('branch', '-')}`)",
    ]
    mm = manifest.get("memory_model") or {}
    if mm.get("mem_latency") or mm.get("mem_stall_seed"):
        lines.append(
            f"- **总线等待/反压参数**：`mem_latency={mm.get('mem_latency', 0)}` · "
            f"`mem_stall_seed={mm.get('mem_stall_seed', 0)}` · `mem_stall_max={mm.get('mem_stall_max')}`"
        )
    up = manifest["git"].get("upstream_core") or {}
    if up.get("present"):
        lines.append(
            f"- **上游核源码 Git**：`{up.get('short_commit', '-')}` (`{up.get('commit', '')}`)"
        )

    lines += [
        "",
        "## 二、一键复现与波形查看命令",
        "",
        "```bash",
        "# 1) 在当前复现包目录中直接用打包二进制秒级重跑（默认重新产出波形到 replay_run/）",
        "bash repro.sh",
        "",
        "# 2) 或通过平台入口直接重放本目录 / .tar.gz 归档",
        f"python3 platform/repro.py --replay {manifest['bundle_name']}",
        "",
        "# 3) 如需修改 RTL/测试源码后从头重编重跑",
        "bash repro.sh --rebuild",
        "```",
        "",
    ]

    if wave_rel:
        lines += [
            "### 波形查看（GTKWave）",
            "",
            "```bash",
            f"# Linux / WSL (若已安装 gtkwave)",
            f"gtkwave {wave_rel}",
            "```",
            "",
            "Windows 宿主机也可直接用本地安装的 `gtkwave.exe` 打开同路径下的波形文件。",
            "",
            "建议优先添加观察的信号：",
        ]
        if core == "picorv32":
            lines.append("- `picorv32_soc.u_cpu.reg_pc[31:0]`、`clk`、`resetn`、`trap`、`mem_valid`、`mem_ready`、`mem_addr[31:0]`、`mem_wdata[31:0]`、`cpu_state[7:0]`")
        elif core == "neorv32":
            lines.append("- `neorv32_soc.clk_i`、`rstn_i`、`ibus_addr_o[31:0]`、`ibus_stb_o`、`ibus_ack_i`、`ibus_rdata_i[31:0]`、`dbus_addr_o[31:0]`、`dbus_stb_o`、`dbus_ack_i`、`dbus_rw_o`、`dbus_wdata_o[31:0]`")
        elif core == "vexriscv":
            lines.append("- `vexriscv_soc.clk`、`reset`、`iBusWishbone_CYC`、`iBusWishbone_STB`、`iBusWishbone_ACK`、`iBusWishbone_ADR[29:0]`、`dBusWishbone_CYC`、`dBusWishbone_STB`、`dBusWishbone_WE`、`dBusWishbone_ACK`、`dBusWishbone_ADR[29:0]`、`dBusWishbone_DAT_MOSI[31:0]`")
        elif core == "ibex" or core.startswith("ibex_"):
            lines.append("- `clk_i`、`rst_ni`、`pc_id[31:0]`、`instr_rdata_id[31:0]`、`data_req_o`、`data_addr_o[31:0]`（并配合 `artifacts/trace_core_00000000.log` 逐指令对照）")
        else:
            lines.append("- 时钟/复位信号，以及顶层总线读写握手与地址数据通道（如 AXI4 `arvalid/arready/araddr/rvalid/rdata`、`awvalid/wvalid/awaddr/wdata/bvalid`）")
        lines.append("")

    if rt_decode:
        lines += [
            "## 三、`riscv-tests` 失败编号自动解码",
            "",
            f"- `TOHOST` = `{rt_decode.get('tohost_hex')}` → **`TESTNUM = {rt_decode.get('testnum')}`**（`tohost >> 1`）",
        ]
        if rt_decode.get("source_excerpt"):
            lines += [
                f"- 源码定位：`{rt_decode.get('source_file')}` 第 `{rt_decode.get('source_line')}` 行附近：",
                "```asm",
                rt_decode["source_excerpt"],
                "```",
            ]
        if rt_decode.get("dis_excerpt"):
            lines += [
                "- 反汇编定位（`artifacts/*.dis`）：",
                "```asm",
                rt_decode["dis_excerpt"],
                "```",
            ]
        lines.append("")

    lines += [
        "## 四、串口日志与仿真输出证据",
        "",
        "### UART 日志",
        "```text",
        uart_excerpt.strip() or "(空)",
        "```",
        "",
        "### 仿真器 stdout/stderr",
        "```text",
        sim_stdout_excerpt.strip() or "(空)",
        "```",
        "",
    ]
    return "\n".join(lines)


def _create_redacted_hidden_bundle(
    target: ReproTarget,
    core_cfg: CoreConfig,
    suite: str,
    out_parent: Path,
    create_tar: bool,
) -> tuple[Path, Path | None, dict[str, Any]]:
    """防作弊脱敏打包：对 visibility=hidden 用例严禁外泄源码、输入、黄金答案、二进制、波形与原始日志。"""
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bundle_name = f"{core_cfg.name}_{target.test_name}_{ts}_redacted"
    bundle_dir = out_parent / bundle_name
    bundle_dir.mkdir(parents=True, exist_ok=True)

    redacted_reason = sanitize_hidden_reason(target.original_status, target.original_reason)
    manifest: dict[str, Any] = {
        "bundle_version": 1,
        "bundle_name": bundle_name,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "source_json": target.source_json,
        "core": core_cfg.name,
        "core_display_name": core_cfg.display_name,
        "test_name": target.test_name,
        "suite": suite,
        "visibility": VIS_HIDDEN,
        "redacted": True,
        "rel_dir": f"<hidden>/{target.test_name}",
        "rerun_executed": False,
        "wave_enabled": False,
        "wave_file": None,
        "original_status": target.original_status,
        "original_reason": redacted_reason,
        "repro_status": target.original_status,
        "repro_reason": redacted_reason,
        "reproduced": False,
        "cycles": target.cycles,
        "instret": target.instret,
        "cpi": target.cpi,
        "score": None,
        "riscv_tests_decode": None,
        "files": [],
    }

    readme_lines = [
        f"# 🔒 隐藏测试脱敏诊断摘要：`{core_cfg.name}` / `{target.test_name}`",
        "",
        "> **防作弊脱敏声明**：该用例标记为 `visibility: hidden`（隐藏评测集）。"
        "为防止输入向量、黄金答案（`expected_file` / `signature_ref`）、参考源码、二进制反汇编、串口日志或波形泄漏，"
        "本复现包仅保留脱敏后的状态与周期统计，**不包含任何测试源码、输入文件、期望值、日志文件、波形或重放脚本**。",
        "",
        f"- **被测核**：`{core_cfg.name}`（{core_cfg.display_name}）",
        f"- **测试程序**：`{target.test_name}`（层级 `{suite}` · `visibility=hidden`）",
        f"- **判定状态**：`{target.original_status}`（{redacted_reason or '-'}）",
        f"- **周期快照**：`cycles={target.cycles}` · `instret={target.instret}` · `cpi={target.cpi}`",
        "",
    ]
    readme_path = bundle_dir / "README_REPRO.md"
    readme_path.write_text("\n".join(readme_lines), encoding="utf-8", newline="\n")

    manifest["files"] = [
        {
            "path": "README_REPRO.md",
            "bytes": readme_path.stat().st_size,
            "sha256": sha256_file(readme_path),
        }
    ]
    manifest_path = bundle_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    tar_path: Path | None = None
    if create_tar:
        tar_path = out_parent / f"{bundle_name}.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(bundle_dir, arcname=bundle_name)

    return bundle_dir, tar_path, manifest


def create_repro_bundle(
    target: ReproTarget,
    test_map: dict[str, tuple[Path, dict[str, Any]]],
    out_parent: Path,
    enable_wave: bool,
    rerun: bool,
    create_tar: bool,
    timeout_s: float,
    mem_latency: int | None = None,
    mem_stall_seed: int | None = None,
    mem_stall_max: int | None = None,
    sandbox_cfg: SandboxConfig | None = None,
) -> tuple[Path, Path | None, dict[str, Any]]:
    core_cfg = load_core_config(target.core)
    mapped = test_map.get(target.test_name)
    doc_vis = str((mapped[1].get("visibility") if mapped else None) or VIS_PUBLIC)
    is_hidden = (
        target.visibility == VIS_HIDDEN
        or doc_vis == VIS_HIDDEN
        or target.rel_dir.startswith("<hidden>")
    )
    if is_hidden:
        suite_h = (mapped[1].get("suite") if mapped else None) or target.suite or "unknown"
        return _create_redacted_hidden_bundle(
            target=target,
            core_cfg=core_cfg,
            suite=str(suite_h),
            out_parent=out_parent,
            create_tar=create_tar,
        )

    if mapped is None:
        raise KeyError(f"在 bench/ 中未找到测试程序: {target.test_name}")
    yaml_path, test_doc = mapped
    test_dir = yaml_path.parent
    rel_dir = safe_rel(test_dir)
    suite = test_doc.get("suite", target.suite or "unknown")

    mem_cfg = test_doc.get("memory") or {}
    eff_latency = (
        mem_latency
        if mem_latency is not None
        else max(0, int(mem_cfg.get("read_latency_cycles", 1)) - 1)
    )
    eff_stall_seed = (
        mem_stall_seed
        if mem_stall_seed is not None
        else int(mem_cfg.get("stall_seed", 0))
    )
    eff_stall_max = (
        mem_stall_max
        if mem_stall_max is not None
        else (int(mem_cfg["stall_max_cycles"]) if "stall_max_cycles" in mem_cfg else None)
    )
    wait_scale = 1.0 + eff_latency + ((eff_stall_max if eff_stall_max is not None else 3) * 0.75 if eff_stall_seed > 0 else 0.0)
    base_max_cycles = int(test_doc.get("run", {}).get("max_cycles", 2000000))
    max_cycles = max(1, int(round(base_max_cycles * core_cfg.cycle_scale * wait_scale)))
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bundle_name = f"{core_cfg.name}_{target.test_name}_{ts}"
    bundle_dir = out_parent / bundle_name
    configs_dir = bundle_dir / "configs"
    artifacts_dir = bundle_dir / "artifacts"
    configs_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    # 复制声明式配置快照与参考校验文件
    shutil.copy2(core_cfg.yaml_path, configs_dir / "core.yaml")
    shutil.copy2(yaml_path, configs_dir / "test.yaml")
    chk_cfg = test_doc.get("check") or {}
    chk_mode = chk_cfg.get("mode", "uart_regex")
    has_dump = chk_mode in ("memory_compare", "signature")
    dump_filename = str(chk_cfg.get("dump_file") or "mem_dump.bin")
    if chk_mode == "memory_compare" and chk_cfg.get("expected_file"):
        exp_src = _resolve_within_dir(test_dir, chk_cfg["expected_file"])
        if exp_src and exp_src.is_file():
            dst_ref = configs_dir / chk_cfg["expected_file"]
            dst_ref.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(exp_src, dst_ref)
    if chk_mode == "signature" and chk_cfg.get("signature_ref"):
        ref_src = _resolve_within_dir(test_dir, chk_cfg["signature_ref"])
        if ref_src and ref_src.is_file():
            dst_ref = configs_dir / chk_cfg["signature_ref"]
            dst_ref.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ref_src, dst_ref)

    bundled_inputs: list[tuple[str, int]] = []
    inputs_cfg = test_doc.get("inputs") or []
    if inputs_cfg:
        inp_art_dir = artifacts_dir / "inputs"
        inp_art_dir.mkdir(parents=True, exist_ok=True)
        for idx, item in enumerate(inputs_cfg):
            inp_src = _resolve_within_dir(test_dir, item["file"])
            if inp_src and inp_src.is_file():
                fmt = str(item.get("format", "binary")).lower()
                if fmt == "hex":
                    out_name = f"{idx}_{inp_src.stem}.bin"
                    (inp_art_dir / out_name).write_bytes(_parse_hex_input_file(inp_src))
                else:
                    out_name = f"{idx}_{inp_src.name}"
                    shutil.copy2(inp_src, inp_art_dir / out_name)
                bundled_inputs.append((out_name, int(item["addr"])))

    # 决定产物来源：隔离重跑（带波形）或复用已有 build/<core>/<test>/
    repro_status = target.original_status
    repro_reason = target.original_reason
    cycles: int | None = None
    instret: int | None = None
    score: str | None = None
    sim_stdout_text = ""
    sim_rc = 0
    work_tmp_dir: Path | None = None

    if rerun:
        use_docker_sandbox = sandbox_cfg is not None and sandbox_cfg.mode == "docker"
        if os.name == "nt" and not use_docker_sandbox:
            raise RuntimeError(
                "在 Windows 宿主机下无法直接执行 Linux/WSL 仿真脚本；请在 Linux/WSL 使用 python3 运行，"
                "或追加 --sandbox docker / --no-rerun 打包 build/ 下已有产物。"
            )
        safe_core_env = validate_core_env(core_cfg.env)
        tmp_dir_parent = (
            sandbox_temp_base_dir(resolve_effective_docker_bin(sandbox_cfg.docker_bin), REPO_ROOT)
            if use_docker_sandbox and sandbox_cfg is not None
            else None
        )
        work_tmp_dir = Path(
            tempfile.mkdtemp(prefix=f"repro_{core_cfg.name}_{target.test_name}_", dir=tmp_dir_parent)
        ).resolve()
        env = os.environ.copy()
        for stale_key in (
            "LOAD_DATA", "DUMP_MEM", "EXTRA_CFLAGS", "CM_ITERS", "EMBENCH_GSF",
            "WAVE", "WAVE_FILE", "MEM_LATENCY", "MEM_STALL_SEED", "MEM_STALL_MAX",
        ):
            env.pop(stale_key, None)
        for ek, ev in safe_core_env.items():
            env[ek] = ev
        env["OUT_ROOT"] = str(work_tmp_dir)
        env["CORE_NAME"] = core_cfg.name
        env["CORE_LOG_FILE"] = core_cfg.log_file
        env["WAVE"] = "1" if enable_wave else "0"
        if core_cfg.name == "ibex" or core_cfg.name.startswith("ibex_"):
            env["IBEX_TRACE"] = "1" if enable_wave else "0"
        if test_doc.get("isa", {}).get("march"):
            env["ARCH"] = resolve_effective_march(test_doc["isa"]["march"], core_cfg)
        if test_doc.get("build", {}).get("opt"):
            env["OPT"] = str(test_doc["build"]["opt"])
        extra_list = [str(x) for x in (test_doc.get("build", {}).get("extra_cflags") or [])]
        has_csr_instret = (
            ("Zicsr" in core_cfg.isa_extensions or "Zicntr" in core_cfg.isa_extensions)
            and core_cfg.instret_source != "none"
        )
        if not has_csr_instret and "-DBENCH_NO_CSR" not in extra_list:
            extra_list.append("-DBENCH_NO_CSR")
        elif has_csr_instret and core_cfg.instret_source == "minstret" and "-DBENCH_CSR_MINSTRET" not in extra_list:
            extra_list.append("-DBENCH_CSR_MINSTRET")
        if extra_list:
            env["EXTRA_CFLAGS"] = " ".join(extra_list)
        defines = test_doc.get("build", {}).get("defines", {})
        if "ITERATIONS" in defines:
            env["CM_ITERS"] = str(defines["ITERATIONS"])
        if "GLOBAL_SCALE_FACTOR" in defines:
            env["EMBENCH_GSF"] = str(defines["GLOBAL_SCALE_FACTOR"])
        if eff_latency > 0:
            env["MEM_LATENCY"] = str(eff_latency)
        if eff_stall_seed > 0:
            env["MEM_STALL_SEED"] = str(eff_stall_seed)
        if eff_stall_max is not None:
            env["MEM_STALL_MAX"] = str(eff_stall_max)
        if bundled_inputs:
            env["LOAD_DATA"] = ";".join(
                f"{(artifacts_dir / 'inputs' / fname).resolve()}@0x{addr:08x}"
                for fname, addr in bundled_inputs
            )
        if has_dump:
            rerun_dump_path = work_tmp_dir / target.test_name / "run" / dump_filename
            env["DUMP_MEM"] = f"0x{int(chk_cfg['dump_addr']):08x}:{int(chk_cfg['dump_length'])}:{rerun_dump_path}"

        if use_docker_sandbox:
            assert sandbox_cfg is not None
            sres = run_test_in_docker_sandbox(
                cfg=sandbox_cfg,
                repo_root=REPO_ROOT,
                run_script=core_cfg.run_script,
                test_dir=test_dir,
                test_name=target.test_name,
                scaled_cycles=max_cycles,
                work_out_root=work_tmp_dir,
                core_name=core_cfg.name,
                core_env=core_cfg.env,
                exec_env=env,
                timeout_s=timeout_s,
            )
            sim_rc = sres.returncode
            sim_stdout_text = (sres.stdout or "") + ("\n" + sres.stderr if sres.stderr else "")
            if sres.timed_out:
                sim_rc = -1
                repro_status = ST_TIMEOUT
                repro_reason = f"wall timeout > {timeout_s:.0f}s (sandbox)"
            elif sres.violation_kind:
                repro_status = ST_FAIL_SIM
                repro_reason = (sres.violation_reason or sres.violation_kind)[:140]
        else:
            cmd = ["bash", str(core_cfg.run_script), str(test_dir), str(max_cycles)]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    errors="replace",
                )
                sim_rc = proc.returncode
                sim_stdout_text = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            except subprocess.TimeoutExpired as exc:
                sim_rc = -1
                repro_status = ST_TIMEOUT
                repro_reason = f"wall timeout > {timeout_s:.0f}s"
                sim_stdout_text = str(exc.stdout or "") + "\n" + str(exc.stderr or "")
        src_test_out = work_tmp_dir / target.test_name
    else:
        src_test_out = REPO_ROOT / "build" / core_cfg.name / target.test_name
        if not src_test_out.exists():
            # 回退检查老目录 build/<test>
            alt = REPO_ROOT / "build" / target.test_name
            if alt.exists():
                src_test_out = alt

    # 拷贝关键构建与仿真产物
    copied_wave_rel: str | None = None
    if src_test_out.exists():
        for fn in (
            f"{target.test_name}.elf",
            f"{target.test_name}.bin",
            f"{target.test_name}.hex",
            f"{target.test_name}.merged.vmem",
            f"{target.test_name}.dis",
            f"{target.test_name}.size.txt",
        ):
            p = src_test_out / fn
            if p.exists():
                shutil.copy2(p, artifacts_dir / fn)

        run_dir = src_test_out / "run"
        if run_dir.exists():
            run_files = [
                core_cfg.log_file,
                "sim_stdout.txt",
                "ibex_simple_system_pcount.csv",
                "trace_core_00000000.log",
                "wave.vcd",
                "wave.fst",
                "sim.fst",
                "actual.sig",
            ]
            if has_dump and dump_filename not in run_files:
                run_files.append(dump_filename)
            for fn in run_files:
                p = run_dir / fn
                if p.exists():
                    shutil.copy2(p, artifacts_dir / fn)
                    if fn.endswith((".vcd", ".fst")):
                        copied_wave_rel = f"artifacts/{fn}"

    # 判定本次重跑/打包后的真实状态
    log_file_path = artifacts_dir / core_cfg.log_file
    dump_artifact_path = (artifacts_dir / dump_filename) if has_dump else None
    sim_log_path = artifacts_dir / "sim_stdout.txt"
    if not sim_stdout_text and sim_log_path.exists():
        sim_stdout_text = sim_log_path.read_text(encoding="utf-8", errors="replace")

    uart_text = log_file_path.read_text(encoding="utf-8", errors="replace") if log_file_path.exists() else ""

    if repro_status != ST_TIMEOUT:
        if core_cfg.timeout_re.search(sim_stdout_text):
            repro_status = ST_TIMEOUT
            repro_reason = f"sim cycle timeout ({max_cycles})"
        elif rerun and sim_rc != 0:
            if not (artifacts_dir / f"{target.test_name}.elf").exists():
                repro_status = ST_FAIL_COMPILE
                repro_reason = f"compile failed (exit={sim_rc})"
            else:
                repro_status = ST_FAIL_SIM
                repro_reason = f"sim error (exit={sim_rc})"
        elif log_file_path.exists() or (has_dump and dump_artifact_path and dump_artifact_path.exists()):
            repro_status, repro_reason, cycles, instret, score = parse_log_metrics(
                test_doc,
                log_file_path,
                test_dir=test_dir,
                dump_path=dump_artifact_path,
                write_actual_sig=rerun,
            )
        else:
            repro_status = ST_FAIL_SIM
            repro_reason = f"missing log: {core_cfg.log_file}"

    cpi = round(cycles / instret, 3) if (cycles and instret and instret > 0) else None
    micro_cnt = parse_sim_microarch_counters(sim_stdout_text)

    # 清理临时构建目录
    if work_tmp_dir and work_tmp_dir.exists():
        shutil.rmtree(work_tmp_dir, ignore_errors=True)

    # 上游核仓库 Git 信息
    core_yaml_doc = yaml.safe_load(core_cfg.yaml_path.read_text(encoding="utf-8")) or {}
    src_cfg = core_yaml_doc.get("source") or {}
    local_env = src_cfg.get("local_env", "")
    default_local_dir = src_cfg.get("default_local_dir", "")
    upstream_path = Path(os.environ.get(local_env, "")) if local_env and os.environ.get(local_env) else (
        (REPO_ROOT / default_local_dir).resolve() if default_local_dir else Path()
    )
    upstream_git = collect_git_info(upstream_path) if str(upstream_path) else {"present": False}

    reproduced = (
        (target.original_status in FAILURE_STATUSES and repro_status == target.original_status)
        or (target.original_status == "MANUAL" and repro_status in FAILURE_STATUSES)
    )

    # 写 repro.sh
    repro_sh_path = bundle_dir / "repro.sh"
    wave_basename = Path(copied_wave_rel).name if copied_wave_rel else None
    repro_sh_path.write_text(
        build_repro_script(
            core_cfg,
            target.test_name,
            rel_dir,
            max_cycles,
            wave_basename,
            test_doc=test_doc,
            bundled_inputs=bundled_inputs,
            mem_latency=eff_latency,
            mem_stall_seed=eff_stall_seed,
            mem_stall_max=eff_stall_max,
        ),
        encoding="utf-8",
        newline="\n",
    )
    try:
        repro_sh_path.chmod(repro_sh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass

    # 解码 riscv-tests 失败定位
    dis_path = artifacts_dir / f"{target.test_name}.dis"
    rt_decode = decode_riscv_tests_failure(
        uart_text, test_dir, target.test_name, dis_path if dis_path.exists() else None
    )

    manifest: dict[str, Any] = {
        "bundle_version": 1,
        "bundle_name": bundle_name,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "source_json": target.source_json,
        "core": core_cfg.name,
        "core_display_name": core_cfg.display_name,
        "test_name": target.test_name,
        "suite": suite,
        "rel_dir": rel_dir,
        "max_cycles": max_cycles,
        "rerun_executed": rerun,
        "sandbox": sandbox_cfg.to_dict() if sandbox_cfg is not None else {"mode": "none"},
        "wave_enabled": enable_wave,
        "wave_file": copied_wave_rel,
        "original_status": target.original_status,
        "original_reason": target.original_reason,
        "repro_status": repro_status,
        "repro_reason": repro_reason,
        "reproduced": reproduced,
        "cycles": cycles,
        "instret": instret,
        "cpi": cpi,
        "bus_wait_cycles": micro_cnt["bus_wait_cycles"],
        "stall_cycles": micro_cnt["stall_cycles"],
        "flush_events": micro_cnt["flush_events"],
        "memory_model": {
            "mem_latency": eff_latency,
            "mem_stall_seed": eff_stall_seed,
            "mem_stall_max": eff_stall_max,
        },
        "score": score,
        "riscv_tests_decode": rt_decode,
        "git": {
            "platform": collect_git_info(REPO_ROOT),
            "upstream_core": upstream_git,
        },
        "toolchain": collect_toolchain_info(),
        "files": [],
    }

    # 写 README_REPRO.md
    readme_path = bundle_dir / "README_REPRO.md"
    readme_path.write_text(
        render_readme_repro(manifest, uart_text, sim_stdout_text, rt_decode),
        encoding="utf-8",
        newline="\n",
    )

    # 统计包内全部文件的大小与 SHA-256（最后写入 manifest.json）
    file_entries: list[dict[str, Any]] = []
    for fpath in sorted(bundle_dir.rglob("*")):
        if fpath.is_file() and fpath.name != "manifest.json":
            file_entries.append(
                {
                    "path": fpath.relative_to(bundle_dir).as_posix(),
                    "bytes": fpath.stat().st_size,
                    "sha256": sha256_file(fpath),
                }
            )
    manifest["files"] = file_entries
    manifest_path = bundle_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    tar_path: Path | None = None
    if create_tar:
        tar_path = out_parent / f"{bundle_name}.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(bundle_dir, arcname=bundle_name)

    return bundle_dir, tar_path, manifest


def replay_bundle(bundle_path: Path, rebuild: bool, enable_wave: bool) -> int:
    if not bundle_path.exists():
        print(f"[ERROR] 复现包不存在: {bundle_path}", file=sys.stderr)
        return 1
    if os.name == "nt":
        print("[ERROR] --replay 需要在 WSL/Linux 环境中运行仿真器。", file=sys.stderr)
        return 1

    tmp_extract: Path | None = None
    if bundle_path.is_file() and (
        bundle_path.name.endswith(".tar.gz") or bundle_path.name.endswith(".tgz")
    ):
        tmp_extract = Path(tempfile.mkdtemp(prefix="repro_replay_"))
        try:
            safe_extract_snapshot(bundle_path, tmp_extract)
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(tmp_extract, ignore_errors=True)
            print(f"[ERROR] 复现包安全解压校验未通过: {exc}", file=sys.stderr)
            return 1
        subdirs = [p for p in tmp_extract.iterdir() if p.is_dir()]
        work_dir = subdirs[0] if len(subdirs) == 1 else tmp_extract
    else:
        work_dir = bundle_path.resolve()

    work_dir = work_dir.resolve()
    manifest_path = work_dir / "manifest.json"
    repro_sh = work_dir / "repro.sh"
    if not manifest_path.exists():
        if tmp_extract:
            shutil.rmtree(tmp_extract, ignore_errors=True)
        print(f"[ERROR] 无效的复现包目录（缺少 manifest.json）: {work_dir}", file=sys.stderr)
        return 1

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("redacted") or manifest.get("visibility") == VIS_HIDDEN:
        print(
            f"[REDACTED] {manifest.get('bundle_name', work_dir.name)} 为隐藏测试防作弊脱敏包 "
            f"(core={manifest.get('core')}, test={manifest.get('test_name')}, "
            f"status={manifest.get('repro_status')}, cycles={manifest.get('cycles')})——"
            "不包含可重放二进制、输入向量与黄金答案。"
        )
        if tmp_extract:
            shutil.rmtree(tmp_extract, ignore_errors=True)
        return 0
    if not repro_sh.exists():
        if tmp_extract:
            shutil.rmtree(tmp_extract, ignore_errors=True)
        print(f"[ERROR] 无效的复现包目录（缺少 repro.sh）: {work_dir}", file=sys.stderr)
        return 1
    print(
        f"[INFO] 正在重放复现包: {manifest['bundle_name']} "
        f"(core={manifest['core']}, test={manifest['test_name']}, "
        f"recorded={manifest['repro_status']})"
    )

    # 先校验打包文件的 SHA-256 完整性
    corrupted = []
    for entry in manifest.get("files", []):
        fp = work_dir / entry["path"]
        if not fp.exists() or sha256_file(fp) != entry["sha256"]:
            corrupted.append(entry["path"])
    if corrupted:
        print(f"[WARN] 以下文件校验和不匹配: {', '.join(corrupted)}", file=sys.stderr)
    else:
        print(f"[ OK ] SHA-256 完整性校验通过（{len(manifest.get('files', []))} 个文件）")

    cmd = ["bash", str(repro_sh)]
    if rebuild:
        cmd.append("--rebuild")
    if not enable_wave:
        cmd.append("--no-wave")

    sys.stdout.flush()
    proc = subprocess.run(cmd, cwd=str(work_dir))
    # 核对重放产生的串口日志 / 内存结果区状态
    core_cfg = load_core_config(manifest["core"])
    replay_run_dir = (
        work_dir / "replay_run" / manifest["test_name"] / "run"
        if rebuild
        else (work_dir / "replay_run")
    )
    replay_log = replay_run_dir / core_cfg.log_file
    test_doc = yaml.safe_load((work_dir / "configs" / "test.yaml").read_text(encoding="utf-8"))
    chk_cfg = test_doc.get("check") or {}
    has_dump = chk_cfg.get("mode") in ("memory_compare", "signature")
    dump_file = str(chk_cfg.get("dump_file") or "mem_dump.bin")
    replay_dump = (replay_run_dir / dump_file) if has_dump else None
    ref_dir = work_dir / "configs"
    if has_dump:
        ref_key = "expected_file" if chk_cfg.get("mode") == "memory_compare" else "signature_ref"
        if chk_cfg.get(ref_key) and not (ref_dir / chk_cfg[ref_key]).is_file():
            alt_ref = REPO_ROOT / manifest.get("rel_dir", "")
            if alt_ref.is_dir():
                ref_dir = alt_ref
    if replay_log.exists() or (replay_dump and replay_dump.exists()):
        st, reason, cyc, inst, _ = parse_log_metrics(
            test_doc, replay_log, test_dir=ref_dir, dump_path=replay_dump
        )
        print(
            f"[REPLAY] 重放判定: status={st} reason={reason or '-'} "
            f"cycles={cyc} instret={inst} (原始记录={manifest['repro_status']})"
        )
        matched = st == manifest["repro_status"]
        print(f"[{' OK ' if matched else 'WARN'}] 与复现包记录状态{'一致' if matched else '不一致'}")

    if tmp_extract:
        print(f"[INFO] 临时解压重放目录保留于: {tmp_extract}（含 replay_run/ 日志与波形）")
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="RISC-V 评测平台失败用例一键复现打包与带波形重跑工具 (repro.py)"
    )
    ap.add_argument(
        "--from",
        dest="from_json",
        type=Path,
        default=None,
        help="指定结果 JSON（compare_*.json 或 results.json），默认按最新 mtime 自动发现",
    )
    ap.add_argument(
        "--extra-bench-dir",
        action="append",
        type=Path,
        default=[],
        help="可选：外部隐藏测试目录（用于识别隐藏用例并强制触发防作弊脱敏，严禁外泄黄金答案）",
    )
    ap.add_argument("--core", default="", help="显式指定被测核名称（需配合 --test 使用，或单独用于过滤失败目标）")
    ap.add_argument("--test", default="", help="显式指定测试程序名（需配合 --core 使用）")
    ap.add_argument("--list", action="store_true", help="仅列出检测到的失败用例，不执行打包")
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=REPO_ROOT / "build" / "repro",
        help="复现包输出目录（默认 build/repro/）",
    )
    ap.add_argument("--wave", dest="wave", action="store_true", default=True, help="重跑时采集波形（默认开启）")
    ap.add_argument("--no-wave", dest="wave", action="store_false", help="重跑时不采集波形（加快速度/省空间）")
    ap.add_argument("--no-rerun", action="store_true", help="不重跑仿真，仅打包 build/ 下已有产物")
    ap.add_argument("--no-tar", action="store_true", help="仅生成复现目录，不额外压缩 .tar.gz")
    ap.add_argument("--timeout", type=float, default=180.0, help="重跑单测墙钟超时秒数（默认 180）")
    ap.add_argument("--mem-latency", type=int, default=None, help="可选：覆盖 SRAM 固定额外访存等待周期数（>=0）")
    ap.add_argument("--mem-stall-seed", type=int, default=None, help="可选：覆盖确定性随机总线反压种子（0=关闭）")
    ap.add_argument("--mem-stall-max", type=int, default=None, help="可选：随机总线反压单次最大额外等待拍数（>=0）")
    ap.add_argument(
        "--replay",
        type=Path,
        default=None,
        help="一键重放已有的复现包目录或 .tar.gz 归档",
    )
    ap.add_argument(
        "--rebuild",
        action="store_true",
        help="配合 --replay 使用：从仓库源码重新编译并带波形重跑",
    )
    ap.add_argument(
        "--sandbox",
        choices=("none", "docker"),
        default="none",
        help="重跑执行隔离模式：none（仅限本地已审计核）或 docker（断网只读限额 Docker 沙箱，推荐用于第三方参赛核）",
    )
    ap.add_argument("--sandbox-image", default=DEFAULT_SANDBOX_IMAGE, help=f"Docker 沙箱镜像名（默认 {DEFAULT_SANDBOX_IMAGE}）")
    ap.add_argument("--sandbox-cpus", type=float, default=2.0, help="Docker 沙箱单容器 CPU 配额（默认 2.0）")
    ap.add_argument("--sandbox-memory", default="1g", help="Docker 沙箱单容器内存配额（默认 1g）")
    ap.add_argument("--sandbox-pids", type=int, default=128, help="Docker 沙箱单容器 PID 上限（默认 128）")
    ap.add_argument("--sandbox-fsize", default="128m", help="Docker 沙箱单文件体积上限（默认 128m）")
    ap.add_argument("--sandbox-disk-mb", type=int, default=256, help="Docker 沙箱 /scratch 容量上限 MB（默认 256）")
    ap.add_argument("--sandbox-tmpfs-mb", type=int, default=64, help="Docker 沙箱 /tmp 容量上限 MB（默认 64）")
    args = ap.parse_args(argv)

    sandbox_cfg = SandboxConfig(
        mode=args.sandbox,
        image=args.sandbox_image,
        cpus=args.sandbox_cpus,
        memory=args.sandbox_memory,
        pids_limit=args.sandbox_pids,
        fsize=args.sandbox_fsize,
        tmpfs_mb=args.sandbox_tmpfs_mb,
        disk_mb=args.sandbox_disk_mb,
    )
    try:
        sandbox_cfg.validate()
    except ValueError as exc:
        print(f"[ERROR] Docker 沙箱参数非法: {exc}", file=sys.stderr)
        return 1
    if sandbox_cfg.mode == "docker" and not args.no_rerun and not args.list and args.replay is None:
        sb_ok, sb_info = verify_sandbox_ready(sandbox_cfg)
        if not sb_ok:
            print(f"[ERROR] Docker 沙箱不可用: {sb_info}", file=sys.stderr)
            return 1
        print(
            f"[INFO] repro Docker 沙箱隔离已启用 ({sb_info}): "
            f"--network=none --read-only cpus={sandbox_cfg.cpus} mem={sandbox_cfg.normalized_memory}"
        )
    elif sandbox_cfg.mode == "none" and not args.no_rerun and not args.list and args.replay is None:
        print("[INFO] repro 当前以本机直跑模式重跑（--sandbox none，仅建议用于已审计受信任核；第三方核请启用 --sandbox docker）。")

    if args.replay is not None:
        return replay_bundle(args.replay, rebuild=args.rebuild, enable_wave=args.wave)

    if args.test and not args.core:
        print("[ERROR] 指定 --test 时必须同时指定 --core", file=sys.stderr)
        return 1
    for opt_name, opt_val in (
        ("--mem-latency", args.mem_latency),
        ("--mem-stall-seed", args.mem_stall_seed),
        ("--mem-stall-max", args.mem_stall_max),
    ):
        if opt_val is not None and opt_val < 0:
            print(f"[ERROR] {opt_name} 不能为负数: {opt_val}", file=sys.stderr)
            return 1

    for ed in (args.extra_bench_dir or []):
        if not ed.expanduser().resolve().is_dir():
            print(f"[ERROR] --extra-bench-dir 目录不存在: {ed}", file=sys.stderr)
            return 1

    test_map = find_test_yaml_map(REPO_ROOT / "bench", extra_bench_dirs=args.extra_bench_dir)

    targets: list[ReproTarget] = []
    if args.core and args.test:
        mapped_manual = test_map.get(args.test)
        manual_vis = str((mapped_manual[1].get("visibility") if mapped_manual else None) or VIS_PUBLIC)
        targets.append(
            ReproTarget(
                core=args.core,
                test_name=args.test,
                original_status="MANUAL",
                original_reason="explicit CLI target",
                visibility=manual_vis,
            )
        )
    else:
        try:
            src_path, targets = discover_failure_targets(args.from_json)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        if args.core:
            targets = [t for t in targets if t.core == args.core]
        print(f"[INFO] 扫描结果文件: {safe_rel(src_path)} -> 发现 {len(targets)} 个失败/超时用例")

    if not targets:
        print("[ OK ] 未发现需要复现的失败/超时用例（如需采样 PASS 用例波形，请传入 --core <核> --test <程序名>）。")
        return 0

    if args.list:
        for i, t in enumerate(targets, 1):
            is_h = t.visibility == VIS_HIDDEN or t.rel_dir.startswith("<hidden>")
            vtag = "[hidden]" if is_h else "[public]"
            rsn_disp = sanitize_hidden_reason(t.original_status, t.original_reason) if is_h else t.original_reason
            print(f"  {i}. {vtag} core={t.core}  test={t.test_name}  status={t.original_status}  reason={rsn_disp}")
        return 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    for t in targets:
        print(
            f"\n[REPRO] 正在处理: core={t.core}  test={t.test_name}  "
            f"(orig={t.original_status}, rerun={not args.no_rerun}, wave={args.wave})"
        )
        try:
            bdir, tpath, manifest = create_repro_bundle(
                target=t,
                test_map=test_map,
                out_parent=args.out_dir,
                enable_wave=args.wave,
                rerun=not args.no_rerun,
                create_tar=not args.no_tar,
                timeout_s=args.timeout,
                mem_latency=args.mem_latency,
                mem_stall_seed=args.mem_stall_seed,
                mem_stall_max=args.mem_stall_max,
                sandbox_cfg=sandbox_cfg,
            )
        except Exception as exc:
            print(f"[ERROR] 打包失败 ({t.core}/{t.test_name}): {exc}", file=sys.stderr)
            return 1

        tar_msg = f"  |  归档: {safe_rel(tpath)} ({tpath.stat().st_size / 1024:.1f} KB)" if tpath else ""
        if manifest.get("redacted"):
            print(
                f"[REDACTED] 隐藏用例脱敏摘要已生成: {safe_rel(bdir)}{tar_msg}\n"
                f"           状态: {manifest['repro_status']} ({manifest['repro_reason'] or '-'})  "
                f"（防作弊：未包含黄金答案、输入、日志、二进制或波形）"
            )
            continue
        print(
            f"[ OK ] 复现包就绪: {safe_rel(bdir)}{tar_msg}\n"
            f"       重跑状态: {manifest['repro_status']} ({manifest['repro_reason'] or '-'})  "
            f"复现确认: {manifest['reproduced']}  波形: {manifest['wave_file'] or '无'}"
        )
        if manifest.get("riscv_tests_decode"):
            dec = manifest["riscv_tests_decode"]
            print(f"       riscv-tests 自动解码: TOHOST={dec.get('tohost_hex')} -> TESTNUM={dec.get('testnum')}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
