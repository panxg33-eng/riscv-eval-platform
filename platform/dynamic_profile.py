#!/usr/bin/env python3
"""platform/dynamic_profile.py -- 运行时动态指令执行画像引擎

核心功能：
  1. 双源动态指令采集解析（零改上游 RTL、零 GB 级大日志落盘）：
     - 模式 A（推荐，面向 picorv32_axi 及所有支持 retire_valid/retire_pc 的 AXI4 核）：
       解析仿真器 --pc-hist 输出的轻量级 PC 频次直方图（仅数 KB）× objdump -d -M no-aliases 反汇编表，
       精确还原每条硬件指令的动态执行次数；
     - 模式 B（兼容 Ibex Tracer）：
       直接解析 Ibex `trace_core_*.log` 逐条退休日志并输出同构动态分布。
  2. 统一指令分类体系（对齐 platform/isa_coverage.py）：
     - `ALU`（算术/逻辑/移位/立即数，含 c.addi/c.add/c.mv/c.li 等）
     - `LSU`（Load/Store 访存与原子操作，含 c.lw/c.sw/c.lwsp/c.swsp）
     - `Branch`（条件分支与无条件跳转，含 c.beqz/c.bnez/c.j/c.jal/c.jr/c.jalr）
     - `MulDiv`（RV32M 硬件乘除取余：mul/mulh/mulhsu/mulhu/div/divu/rem/remu）
     - `System`（CSR、fence、ecall/ebreak、特权返回与 c.ebreak）
     - `Other`（其他未归类指令，确保 6 类之和恒等于 100%）
     - 正交指标：`rvc_pct`（运行时动态 16-bit 压缩指令占比）与静态 vs 动态对比。
  3. 严格遵守 隐藏防作弊规范：
     - 采集仓外 `visibility: hidden` 性能基准时，全程在独立临时目录编译仿真并即刻销毁产物；
     - 默认公开输出中隐藏基准仅参与**赛道级聚合统计**（如 `perf_compute` / `perf_control` / `perf_memory` / `perf_composite`），
       绝不泄漏隐藏单题源码路径、PC 热点或单题名称（仅本地私有调试显式指定 `--include-hidden-names` 才输出明细）。

常用命令示例：
  python3 platform/dynamic_profile.py analyze --dis build/picorv32/m_edge/m_edge.dis --pc-hist build/picorv32/m_edge/run/pc_hist.txt
  python3 platform/dynamic_profile.py analyze --ibex-trace build/ibex/m_edge/run/trace_core_00000000.log
  python3 platform/dynamic_profile.py collect --core picorv32 --suite-file smoke --json build/dynamic_profile.json --markdown docs/dynamic-profile.md
  python3 platform/dynamic_profile.py collect --core picorv32 --suite-file full --extra-bench-dir <hidden_bench_dir> --json build/dynamic_profile.json --markdown docs/dynamic-profile.md
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PLATFORM_DIR = Path(__file__).resolve().parent
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

from sandbox import (  # noqa: E402
    DEFAULT_SANDBOX_IMAGE,
    SandboxConfig,
    resolve_effective_docker_bin,
    run_test_in_docker_sandbox,
    sandbox_temp_base_dir,
    validate_core_env,
    verify_sandbox_ready,
)

CATEGORY_ORDER: tuple[str, ...] = ("ALU", "LSU", "Branch", "MulDiv", "System", "Other")

ALU_MNEMS: frozenset[str] = frozenset({
    # RV32I U / ALU-I / ALU-R
    "lui", "auipc",
    "addi", "slti", "sltiu", "xori", "ori", "andi", "slli", "srli", "srai",
    "add", "sub", "sll", "slt", "sltu", "xor", "srl", "sra", "or", "and",
    # RV32C compressed ALU (+ Zcb)
    "c.addi", "c.addi4spn", "c.addi16sp", "c.li", "c.lui",
    "c.srli", "c.srai", "c.andi", "c.sub", "c.xor", "c.or", "c.and",
    "c.slli", "c.mv", "c.add", "c.nop",
    "c.zext.b", "c.sext.b", "c.zext.h", "c.sext.h", "c.zext.w", "c.not",
    # RV32B bitmanip common ALU mnemonics
    "andn", "orn", "xnor", "clz", "ctz", "cpop", "max", "maxu", "min", "minu",
    "sext.b", "sext.h", "zext.h", "rol", "ror", "rori", "orc.b", "rev8",
    "sh1add", "sh2add", "sh3add", "bclr", "bclri", "bext", "bexti", "binv", "binvi", "bset", "bseti",
    # Fallback aliases (in case trace source emits standard pseudo-ops)
    "mv", "li", "la", "nop", "neg", "not", "seqz", "snez", "sltz", "sgtz", "sext.w", "zext.b",
})

LSU_MNEMS: frozenset[str] = frozenset({
    "lb", "lh", "lw", "lbu", "lhu",
    "sb", "sh", "sw",
    "c.lw", "c.sw", "c.lwsp", "c.swsp",
    "c.lbu", "c.lhu", "c.lh", "c.sb", "c.sh",
    "lr.w", "sc.w",
    "amoswap.w", "amoadd.w", "amoxor.w", "amoand.w", "amoor.w",
    "amomin.w", "amomax.w", "amominu.w", "amomaxu.w",
})

BRANCH_MNEMS: frozenset[str] = frozenset({
    "beq", "bne", "blt", "bge", "bltu", "bgeu",
    "jal", "jalr",
    "c.j", "c.jal", "c.jr", "c.jalr", "c.beqz", "c.bnez",
    # Fallback aliases
    "j", "jr", "ret", "call", "tail",
    "beqz", "bnez", "blez", "bgez", "bltz", "bgtz", "bgt", "ble", "bgtu", "bleu",
})

MULDIV_MNEMS: frozenset[str] = frozenset({
    "mul", "mulh", "mulhsu", "mulhu", "div", "divu", "rem", "remu",
    "c.mul",
})

SYSTEM_MNEMS: frozenset[str] = frozenset({
    "fence", "fence.i", "ecall", "ebreak", "c.ebreak",
    "mret", "sret", "uret", "wfi", "sfence.vma",
    "csrrw", "csrrs", "csrrc", "csrrwi", "csrrsi", "csrrci",
    # Fallback CSR pseudo-ops
    "csrr", "csrw", "csrs", "csrc", "csrwi", "csrsi", "csrci",
    "rdcycle", "rdcycleh", "rdtime", "rdtimeh", "rdinstret", "rdinstreth",
})

DIS_PC_INST_RE = re.compile(
    r"^\s*([0-9a-fA-F]+):\s+(?:[0-9a-fA-F]{4,8}\s+)+([a-zA-Z][a-zA-Z0-9._]*)\b"
)
PC_HIST_HEADER_RE = re.compile(r"\btotal_retired=(\d+)\b")
PC_HIST_LINE_RE = re.compile(r"^\s*(?:0x)?([0-9a-fA-F]+)\s+(\d+)\s*$")
# Ibex tracer 行格式: Time  Cycle  PC  Insn  [-->|==>]Decoded_instruction ...
IBEX_TRACE_RE = re.compile(
    r"^\s*\d+\s+\d+\s+([0-9a-fA-F]{4,8})\s+([0-9a-fA-F]{4,8})\s+(-->|==>)?([a-zA-Z][a-zA-Z0-9._]*)\b"
)
IGNORED_STATIC_MNEMS: frozenset[str] = frozenset({"unimp", "c.unimp", "illegal"})

TRACK_LABELS_ZH: dict[str, str] = {
    "public_l1": "公开 L1 功能合规集 (Public L1)",
    "perf_compute": "计算密集赛道 (perf_compute)",
    "perf_control": "控制流密集赛道 (perf_control)",
    "perf_memory": "访存密集赛道 (perf_memory)",
    "perf_composite": "综合应用赛道 (perf_composite)",
    "perf_all": "全部隐藏性能基准合计 (perf_all)",
    "hidden_other": "其他隐藏基准合计 (hidden_other)",
}


def classify_mnemonic(mnemonic: str) -> str:
    """将单条 RISC-V 硬件指令助记符映射为 6 大微架构执行类别。"""
    m = mnemonic.strip().lower()
    if m in ALU_MNEMS:
        return "ALU"
    if m in LSU_MNEMS or m.startswith("amo"):
        return "LSU"
    if m in BRANCH_MNEMS:
        return "Branch"
    if m in MULDIV_MNEMS:
        return "MulDiv"
    if m in SYSTEM_MNEMS or m.startswith("csr"):
        return "System"
    return "Other"


def is_rvc_mnemonic(mnemonic: str) -> bool:
    return mnemonic.strip().lower().startswith("c.")


def parse_disassembly_pc_map(dis_path: Path) -> dict[int, str]:
    """解析 `objdump -d -M no-aliases` 反汇编，返回 `{pc_int: mnemonic}` 精确映射表。"""
    pc_map: dict[int, str] = {}
    with dis_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = DIS_PC_INST_RE.match(line)
            if not m:
                continue
            mnem = m.group(2).lower()
            if mnem.startswith(".") or mnem in IGNORED_STATIC_MNEMS:
                continue
            pc_map[int(m.group(1), 16)] = mnem
    return pc_map


def parse_pc_histogram_with_meta(hist_path: Path) -> tuple[dict[int, int], int | None]:
    """解析仿真器 `--pc-hist` 产出的轻量级 PC 频次直方图，并返回可选头信息 total_retired。"""
    hist: dict[int, int] = {}
    declared_total: int | None = None
    with hist_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            if s.startswith("#"):
                hm = PC_HIST_HEADER_RE.search(s)
                if hm:
                    declared_total = int(hm.group(1))
                continue
            m = PC_HIST_LINE_RE.match(s)
            if not m:
                continue
            pc = int(m.group(1), 16)
            cnt = int(m.group(2))
            if cnt > 0:
                hist[pc] = hist.get(pc, 0) + cnt
    return hist, declared_total


def parse_pc_histogram(hist_path: Path) -> dict[int, int]:
    """解析仿真器 `--pc-hist` 产出的轻量级 PC 频次直方图。"""
    hist, _ = parse_pc_histogram_with_meta(hist_path)
    return hist


def _compute_static_stats(pc_map: dict[int, str]) -> tuple[int, float, dict[str, dict[str, Any]]]:
    static_cat: Counter[str] = Counter()
    static_rvc = 0
    for mnem in pc_map.values():
        static_cat[classify_mnemonic(mnem)] += 1
        if is_rvc_mnemonic(mnem):
            static_rvc += 1
    static_total = len(pc_map)
    static_rvc_pct = round(100.0 * static_rvc / static_total, 2) if static_total > 0 else 0.0
    return static_total, static_rvc_pct, _build_category_breakdown(static_cat, static_total)


def _build_category_breakdown(cat_counts: Counter[str], total: int) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for cat in CATEGORY_ORDER:
        cnt = int(cat_counts.get(cat, 0))
        pct = round(100.0 * cnt / total, 2) if total > 0 else 0.0
        out[cat] = {"count": cnt, "pct": pct}
    return out


def profile_from_pc_hist(
    dis_path: Path,
    hist_path: Path,
    *,
    include_top_mnemonics: bool = True,
) -> dict[str, Any]:
    """联合解析 `.dis` 反汇编表与 `pc_hist.txt`，产出单程序动态与静态指令分类画像。"""
    pc_map = parse_disassembly_pc_map(dis_path)
    hist, declared_total = parse_pc_histogram_with_meta(hist_path)

    dyn_cat: Counter[str] = Counter()
    dyn_mnem: Counter[str] = Counter()
    total_retired = 0
    matched_retired = 0
    unmatched_retired = 0
    unmatched_pcs_count = 0
    rvc_retired = 0

    for pc, cnt in hist.items():
        total_retired += cnt
        mnem = pc_map.get(pc)
        if mnem is None:
            unmatched_retired += cnt
            unmatched_pcs_count += 1
            continue
        matched_retired += cnt
        dyn_mnem[mnem] += cnt
        dyn_cat[classify_mnemonic(mnem)] += cnt
        if is_rvc_mnemonic(mnem):
            rvc_retired += cnt

    static_total, static_rvc_pct, static_cats = _compute_static_stats(pc_map)
    header_total_mismatch = declared_total is not None and declared_total != total_retired

    result: dict[str, Any] = {
        "source": "pc_hist",
        "total_retired": total_retired,
        "matched_retired": matched_retired,
        "unmatched_retired": unmatched_retired,
        "unmatched_pcs_count": unmatched_pcs_count,
        "header_total_retired": declared_total,
        "header_total_mismatch": header_total_mismatch,
        "unique_pcs": len(hist),
        "rvc_count": rvc_retired,
        "rvc_pct": round(100.0 * rvc_retired / matched_retired, 2) if matched_retired > 0 else 0.0,
        "categories": _build_category_breakdown(dyn_cat, matched_retired),
        "static_total": static_total,
        "static_rvc_pct": static_rvc_pct,
        "static_categories": static_cats,
    }
    if include_top_mnemonics:
        result["top_mnemonics"] = [
            {
                "mnemonic": mn,
                "category": classify_mnemonic(mn),
                "count": int(c),
                "pct": round(100.0 * c / matched_retired, 2) if matched_retired > 0 else 0.0,
            }
            for mn, c in dyn_mnem.most_common(10)
        ]
    return result


def profile_from_ibex_trace(
    trace_path: Path,
    *,
    dis_path: Path | None = None,
    include_top_mnemonics: bool = True,
) -> dict[str, Any]:
    """解析 Ibex `trace_core_*.log` 逐指令退休轨迹并产出同构动态执行画像（可选关联 `.dis` 补充静态对比）。"""
    dyn_cat: Counter[str] = Counter()
    dyn_mnem: Counter[str] = Counter()
    unique_pcs: set[int] = set()
    total_retired = 0
    rvc_retired = 0
    trap_or_intr_events = 0

    with trace_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = IBEX_TRACE_RE.match(line)
            if not m:
                continue
            if m.group(3):
                trap_or_intr_events += 1
            pc = int(m.group(1), 16)
            insn_hex = m.group(2)
            mnem = m.group(4).lower()
            unique_pcs.add(pc)
            total_retired += 1
            dyn_mnem[mnem] += 1
            dyn_cat[classify_mnemonic(mnem)] += 1
            if is_rvc_mnemonic(mnem) or len(insn_hex) == 4:
                rvc_retired += 1

    static_total: int | None = None
    static_rvc_pct: float | None = None
    static_cats: dict[str, dict[str, Any]] | None = None
    if dis_path is not None and dis_path.is_file():
        pc_map = parse_disassembly_pc_map(dis_path)
        static_total, static_rvc_pct, static_cats = _compute_static_stats(pc_map)

    result: dict[str, Any] = {
        "source": "ibex_trace",
        "total_retired": total_retired,
        "matched_retired": total_retired,
        "unmatched_retired": 0,
        "unmatched_pcs_count": 0,
        "trap_or_intr_events": trap_or_intr_events,
        "unique_pcs": len(unique_pcs),
        "rvc_count": rvc_retired,
        "rvc_pct": round(100.0 * rvc_retired / total_retired, 2) if total_retired > 0 else 0.0,
        "categories": _build_category_breakdown(dyn_cat, total_retired),
        "static_total": static_total,
        "static_rvc_pct": static_rvc_pct,
        "static_categories": static_cats,
    }
    if include_top_mnemonics:
        result["top_mnemonics"] = [
            {
                "mnemonic": mn,
                "category": classify_mnemonic(mn),
                "count": int(c),
                "pct": round(100.0 * c / total_retired, 2) if total_retired > 0 else 0.0,
            }
            for mn, c in dyn_mnem.most_common(10)
        ]
    return result


def aggregate_profiles(
    items: list[dict[str, Any]],
    *,
    group_key: str,
    label: str | None = None,
) -> dict[str, Any]:
    """将多个程序的动态画像按赛道/层级聚合（同时给出指令加权占比与程序等权宏平均占比）。"""
    agg_cat: Counter[str] = Counter()
    agg_static: Counter[str] = Counter()
    total_retired = 0
    total_matched = 0
    total_unmatched = 0
    total_rvc = 0
    total_static = 0
    macro_sums: dict[str, float] = {cat: 0.0 for cat in CATEGORY_ORDER}
    macro_rvc_sum = 0.0
    valid_cnt = 0

    for it in items:
        matched = int(it.get("matched_retired") or 0)
        if matched <= 0:
            continue
        valid_cnt += 1
        total_retired += int(it.get("total_retired") or matched)
        total_matched += matched
        total_unmatched += int(it.get("unmatched_retired") or 0)
        total_rvc += int(it.get("rvc_count") or 0)
        macro_rvc_sum += float(it.get("rvc_pct") or 0.0)
        cats = it.get("categories") or {}
        for cat in CATEGORY_ORDER:
            c_obj = cats.get(cat) or {}
            agg_cat[cat] += int(c_obj.get("count") or 0)
            macro_sums[cat] += float(c_obj.get("pct") or 0.0)
        st_cats = it.get("static_categories") or {}
        if st_cats:
            total_static += int(it.get("static_total") or 0)
            for cat in CATEGORY_ORDER:
                agg_static[cat] += int((st_cats.get(cat) or {}).get("count") or 0)

    macro_pct = {
        cat: round(macro_sums[cat] / valid_cnt, 2) if valid_cnt > 0 else 0.0
        for cat in CATEGORY_ORDER
    }
    return {
        "track": group_key,
        "label": label or TRACK_LABELS_ZH.get(group_key, group_key),
        "program_count": valid_cnt,
        "total_retired": total_retired,
        "matched_retired": total_matched,
        "unmatched_retired": total_unmatched,
        "rvc_count": total_rvc,
        "rvc_pct": round(100.0 * total_rvc / total_matched, 2) if total_matched > 0 else 0.0,
        "macro_rvc_pct": round(macro_rvc_sum / valid_cnt, 2) if valid_cnt > 0 else 0.0,
        "categories": _build_category_breakdown(agg_cat, total_matched),
        "macro_avg_pct": macro_pct,
        "static_categories": _build_category_breakdown(agg_static, total_static) if total_static > 0 else None,
    }


def _load_track_membership(extra_bench_dirs: list[Path]) -> dict[str, str]:
    """从仓外 suites/perf_{compute,control,memory,composite}.yaml 自动读取各性能程序所属赛道。"""
    mapping: dict[str, str] = {}
    search_roots = [REPO_ROOT / "platform" / "suites"] + [d / "suites" for d in extra_bench_dirs]
    for sroot in search_roots:
        if not sroot.is_dir():
            continue
        for track in ("perf_compute", "perf_control", "perf_memory", "perf_composite"):
            yp = sroot / f"{track}.yaml"
            if not yp.is_file():
                continue
            try:
                doc = yaml.safe_load(yp.read_text(encoding="utf-8")) or {}
            except Exception:  # noqa: BLE001
                continue
            inc = (doc.get("selection") or doc.get("select") or {}).get("include_tests") or []
            for tname in inc:
                mapping[str(tname)] = track
    return mapping


def _select_tasks_for_collect(
    pub_tasks: list[tuple[Path, dict[str, Any]]],
    ext_tasks: list[tuple[Path, dict[str, Any]]],
    suite_cfg: Any,
    extra_dirs: list[Path],
    runner_mod: Any,
) -> list[tuple[Path, dict[str, Any]]]:
    """对齐 runner.py 的公开/隐藏组合选择语义，并防止 include_tests 型组合（如 smoke）误拉全部隐藏性能题。"""
    all_tasks = pub_tasks + ext_tasks
    if suite_cfg is None:
        return pub_tasks + [
            (yp, d) for yp, d in ext_tasks if str(d.get("board_scope", "standard")) != "extreme"
        ]

    ext_names = {str(d["name"]) for _, d in ext_tasks}
    suite_refs_extra = bool(
        (set(suite_cfg.include_tests) | set(suite_cfg.exclude_tests)) & ext_names
    )
    suite_from_extra = any(
        suite_cfg.yaml_path.resolve().is_relative_to(ed.resolve()) for ed in extra_dirs
    )
    pub_suites = {str(d["suite"]) for _, d in pub_tasks}
    suite_only_extra_suites = bool(
        suite_cfg.include_suites
        and not suite_cfg.include_tests
        and set(suite_cfg.include_suites).isdisjoint(pub_suites)
    )
    if ext_tasks and not (suite_refs_extra or suite_from_extra or suite_only_extra_suites):
        pub_sel = runner_mod.apply_suite_selection(pub_tasks, suite_cfg)
        if suite_cfg.include_tests and not suite_cfg.include_suites:
            # 仅显式列举公开程序（如 smoke.yaml）时不隐式叠加外部隐藏性能集
            return pub_sel
        exc_tests = set(suite_cfg.exclude_tests)
        isa_subset = set(suite_cfg.isa_subset)
        rx = re.compile(suite_cfg.filter_regex) if suite_cfg.filter_regex else None
        ext_sel = [
            (yp, d) for yp, d in ext_tasks
            if str(d.get("board_scope", "standard")) != "extreme"
            and str(d["name"]) not in exc_tests
            and (not suite_cfg.include_suites or str(d["suite"]) in suite_cfg.include_suites)
            and (not isa_subset or set((d.get("isa") or {}).get("requires") or []).issubset(isa_subset))
            and (rx is None or rx.search(str(d["name"])))
        ]
        return pub_sel + ext_sel
    return runner_mod.apply_suite_selection(all_tasks, suite_cfg)


def _collect_one_test(
    yaml_path: Path,
    doc: dict[str, Any],
    core_cfg: Any,
    out_root: Path,
    timeout_s: float,
    *,
    include_hidden_names: bool = False,
    sandbox_cfg: SandboxConfig | None = None,
) -> tuple[str, dict[str, Any]]:
    """运行单个测试并采集其动态指令分布；隐藏测试全程在临时目录运行并即刻销毁产物（支持 Docker 沙箱隔离）。"""
    import runner  # noqa: PLC0415

    name = str(doc["name"])
    suite = str(doc["suite"])
    visibility = str(doc.get("visibility") or "public")
    is_hidden = visibility == "hidden"
    benchmark_tier = str(doc.get("benchmark_tier") or "shortened_sim")
    test_dir = yaml_path.parent.resolve()
    display_name = "<hidden>" if (is_hidden and not include_hidden_names) else name
    use_docker_sandbox = sandbox_cfg is not None and sandbox_cfg.mode == "docker"

    requires = set(doc["isa"].get("requires", []))
    missing_isa = sorted(requires - core_cfg.isa_extensions)
    if missing_isa:
        return (
            "skipped",
            {
                "name": display_name,
                "visibility": visibility,
                "reason": "isa_unsupported" if is_hidden and not include_hidden_names else f"missing ISA: {','.join(missing_isa)}",
            },
        )

    try:
        safe_core_env = validate_core_env(core_cfg.env)
    except ValueError as exc:
        return (
            "failed",
            {
                "name": display_name,
                "visibility": visibility,
                "reason": "hidden test sim error (redacted)" if (is_hidden and not include_hidden_names) else str(exc)[:140],
            },
        )

    with contextlib.ExitStack() as stack:
        if is_hidden:
            tmp_dir_parent = (
                sandbox_temp_base_dir(resolve_effective_docker_bin(sandbox_cfg.docker_bin), REPO_ROOT)
                if use_docker_sandbox and sandbox_cfg is not None
                else None
            )
            # 临时目录前缀不包含隐藏题名，避免 /tmp 目录列表泄漏
            work_root = Path(
                stack.enter_context(tempfile.TemporaryDirectory(prefix=".dynprof_h_", dir=tmp_dir_parent))
            ).resolve()
        else:
            work_root = out_root.resolve()
        out_dir = work_root / name
        run_dir = out_dir / "run"
        env = os.environ.copy()
        for stale in ("LOAD_DATA", "DUMP_MEM", "EXTRA_CFLAGS", "CM_ITERS", "EMBENCH_GSF", "WAVE", "WAVE_FILE", "MEM_LATENCY", "MEM_STALL_SEED", "MEM_STALL_MAX"):
            env.pop(stale, None)
        for ek, ev in safe_core_env.items():
            env[ek] = ev
        env["OUT_ROOT"] = str(work_root)
        env["CORE_NAME"] = core_cfg.name
        env["CORE_LOG_FILE"] = core_cfg.log_file
        env["ARCH"] = runner.resolve_effective_march(doc["isa"]["march"], core_cfg)
        env["OPT"] = str(doc["build"]["opt"])
        env["PC_HIST"] = "1"
        env["IBEX_TRACE"] = "1" if core_cfg.name.startswith("ibex") else "0"

        extra_list: list[str] = list(doc["build"].get("extra_cflags") or [])
        has_csr = ("Zicsr" in core_cfg.isa_extensions or "Zicntr" in core_cfg.isa_extensions) and core_cfg.instret_source != "none"
        if not has_csr:
            extra_list.append("-DBENCH_NO_CSR")
        elif core_cfg.instret_source == "minstret" and "-DBENCH_CSR_MINSTRET" not in extra_list:
            extra_list.append("-DBENCH_CSR_MINSTRET")
        if extra_list:
            env["EXTRA_CFLAGS"] = " ".join(extra_list)
        defines = doc["build"].get("defines") or {}
        if "ITERATIONS" in defines:
            env["CM_ITERS"] = str(defines["ITERATIONS"])
        if "GLOBAL_SCALE_FACTOR" in defines:
            env["EMBENCH_GSF"] = str(defines["GLOBAL_SCALE_FACTOR"])

        inputs_cfg = doc.get("inputs") or []
        if inputs_cfg:
            ld_items: list[str] = []
            for idx, item in enumerate(inputs_cfg):
                inp_path = runner._resolve_within_dir(test_dir, item["file"])
                if inp_path is None or not inp_path.is_file():
                    return (
                        "failed",
                        {
                            "name": display_name,
                            "visibility": visibility,
                            "reason": "hidden input missing (redacted)" if (is_hidden and not include_hidden_names) else f"missing input: {item.get('file')}",
                        },
                    )
                if str(item.get("format", "binary")).lower() == "hex":
                    run_dir.mkdir(parents=True, exist_ok=True)
                    tmp_bin = run_dir / f".input_{idx}.bin"
                    tmp_bin.write_bytes(runner._parse_hex_input_file(inp_path))
                    eff_inp = tmp_bin.resolve()
                else:
                    eff_inp = inp_path
                ld_items.append(f"{eff_inp}@0x{int(item['addr']):08x}")
            env["LOAD_DATA"] = ";".join(ld_items)

        chk_cfg = doc.get("check") or {}
        chk_mode = str(chk_cfg.get("mode", "uart_regex"))
        dump_path: Path | None = None
        if chk_mode in ("memory_compare", "signature"):
            raw_dump_name = str(chk_cfg.get("dump_file") or f"{name}_dump.bin")
            dump_path = (run_dir / raw_dump_name).resolve()
            dump_path.unlink(missing_ok=True)
            (run_dir / "actual.sig").unlink(missing_ok=True)
            d_addr = int(chk_cfg["dump_addr"])
            d_len = int(chk_cfg["dump_length"])
            env["DUMP_MEM"] = f"0x{d_addr:08x}:{d_len}:{dump_path}"

        mem_cfg = doc.get("memory") or {}
        eff_latency = max(0, int(mem_cfg.get("read_latency_cycles", 1)) - 1)
        eff_stall_seed = int(mem_cfg.get("stall_seed", 0))
        eff_stall_max = int(mem_cfg["stall_max_cycles"]) if "stall_max_cycles" in mem_cfg else None
        if eff_latency > 0:
            env["MEM_LATENCY"] = str(eff_latency)
        if eff_stall_seed > 0:
            env["MEM_STALL_SEED"] = str(eff_stall_seed)
        if eff_stall_max is not None:
            env["MEM_STALL_MAX"] = str(eff_stall_max)
        wait_scale = 1.0 + eff_latency + (
            (eff_stall_max if eff_stall_max is not None else 3) * 0.75 if eff_stall_seed > 0 else 0.0
        )
        scaled_cycles = max(1, int(round(doc["run"]["max_cycles"] * core_cfg.cycle_scale * wait_scale)))
        if use_docker_sandbox:
            assert sandbox_cfg is not None
            try:
                sres = run_test_in_docker_sandbox(
                    cfg=sandbox_cfg,
                    repo_root=REPO_ROOT,
                    run_script=core_cfg.run_script,
                    test_dir=test_dir,
                    test_name=name,
                    scaled_cycles=scaled_cycles,
                    work_out_root=work_root,
                    core_name=core_cfg.name,
                    core_env=core_cfg.env,
                    exec_env=env,
                    timeout_s=timeout_s,
                )
            except (FileNotFoundError, ValueError) as exc:
                return (
                    "failed",
                    {
                        "name": display_name,
                        "visibility": visibility,
                        "reason": "hidden test sim error (redacted)" if (is_hidden and not include_hidden_names) else str(exc)[:140],
                    },
                )
            if sres.timed_out:
                return (
                    "failed",
                    {
                        "name": display_name,
                        "visibility": visibility,
                        "reason": "hidden test timeout (redacted)" if (is_hidden and not include_hidden_names) else f"timeout after {timeout_s}s (sandbox)",
                    },
                )
            if sres.violation_kind:
                return (
                    "failed",
                    {
                        "name": display_name,
                        "visibility": visibility,
                        "reason": "hidden test sim error (redacted)" if (is_hidden and not include_hidden_names) else (sres.violation_reason or sres.violation_kind)[:140],
                    },
                )
            if sres.returncode != 0:
                return (
                    "failed",
                    {
                        "name": display_name,
                        "visibility": visibility,
                        "reason": "hidden test sim error (redacted)" if (is_hidden and not include_hidden_names) else f"exit code {sres.returncode}",
                    },
                )
        else:
            try:
                proc = subprocess.run(
                    ["bash", str(core_cfg.run_script), str(test_dir), str(scaled_cycles)],
                    cwd=REPO_ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return (
                    "failed",
                    {
                        "name": display_name,
                        "visibility": visibility,
                        "reason": "hidden test timeout (redacted)" if (is_hidden and not include_hidden_names) else f"timeout after {timeout_s}s",
                    },
                )
            if proc.returncode != 0:
                return (
                    "failed",
                    {
                        "name": display_name,
                        "visibility": visibility,
                        "reason": "hidden test sim error (redacted)" if (is_hidden and not include_hidden_names) else f"exit code {proc.returncode}",
                    },
                )

        # 严格复核仿真未周期超时且功能校验 PASS，防止死循环/错误结果污染动态画像
        sim_stdout_path = run_dir / "sim_stdout.txt"
        sim_out = ""
        if not sim_stdout_path.is_symlink() and sim_stdout_path.is_file():
            sim_out = sim_stdout_path.read_text(encoding="utf-8", errors="replace")
            m_to = core_cfg.timeout_re.search(sim_out)
            if m_to:
                return (
                    "failed",
                    {
                        "name": display_name,
                        "visibility": visibility,
                        "reason": "hidden test timeout (redacted)" if (is_hidden and not include_hidden_names) else m_to.group(0),
                    },
                )

        log_path = run_dir / core_cfg.log_file
        st, rsn, cyc_val, _, _ = runner.parse_log_metrics(
            doc,
            log_path,
            test_dir=test_dir,
            dump_path=dump_path,
            write_actual_sig=(not is_hidden),
        )
        if st == runner.ST_PASS and cyc_val is not None and sim_out:
            host_tel = runner.parse_host_timer_telemetry(sim_out)
            t_err = runner.verify_host_timer_integrity(
                cyc_val, host_tel, cycles_source=core_cfg.cycles_source, suite=suite
            )
            if t_err:
                st = runner.ST_FAIL_SIM
                rsn = t_err
        if st != runner.ST_PASS:
            safe_rsn = (
                runner.sanitize_hidden_reason(st, rsn)
                if (is_hidden and not include_hidden_names)
                else f"{st}: {rsn or 'check failed'}"
            )
            return (
                "failed",
                {
                    "name": display_name,
                    "visibility": visibility,
                    "reason": safe_rsn,
                },
            )

        dis_path = out_dir / f"{name}.dis"
        hist_path = run_dir / "pc_hist.txt"
        ibex_traces = sorted(run_dir.glob("trace_core_*.log"))

        if hist_path.is_file() and dis_path.is_file():
            prof = profile_from_pc_hist(dis_path, hist_path, include_top_mnemonics=(not is_hidden or include_hidden_names))
        elif ibex_traces:
            prof = profile_from_ibex_trace(
                ibex_traces[0],
                dis_path=(dis_path if dis_path.is_file() else None),
                include_top_mnemonics=(not is_hidden or include_hidden_names),
            )
        else:
            return (
                "failed",
                {
                    "name": display_name,
                    "visibility": visibility,
                    "reason": "missing trace/pc_hist artifact (redacted)" if (is_hidden and not include_hidden_names) else "no pc_hist.txt or trace_core_*.log produced",
                },
            )

        if int(prof.get("matched_retired") or 0) <= 0:
            return (
                "failed",
                {
                    "name": display_name,
                    "visibility": visibility,
                    "reason": "empty dynamic profile (redacted)" if (is_hidden and not include_hidden_names) else "0 matched retired instructions in trace/pc_hist",
                },
            )

        prof["name"] = name
        prof["suite"] = suite
        prof["visibility"] = visibility
        prof["benchmark_tier"] = benchmark_tier
        return ("ok", prof)


def _describe_source_mode(source_mode: str) -> str:
    if source_mode == "pc_hist":
        return "`pc_hist`（基于退休指令 PC 频次直方图 × `objdump -d -M no-aliases` 精确关联，100% 运行时动态计数）"
    if source_mode == "ibex_trace":
        return "`ibex_trace`（基于 Ibex `trace_core_*.log` 逐指令退休轨迹统计，可选关联 `.dis` 补充静态对比）"
    if source_mode == "mixed":
        return "`mixed`（混合采样源：`pc_hist` 与 `ibex_trace` 同构聚合）"
    return f"`{source_mode}`"


def render_markdown_report(payload: dict[str, Any]) -> str:
    """将动态指令执行画像汇总为结构化 Markdown 文档（遵守 隐藏脱敏规范）。"""
    core = payload["core"]
    source_mode = str(payload.get("source_mode", "pc_hist"))
    unmatched_total = int(payload.get("unmatched_total") or 0)
    skipped_count = int(payload.get("skipped_count") or 0)
    failed_count = int(payload.get("failed_count") or 0)
    hidden_count = int(payload.get("hidden_count") or 0)
    hidden_redacted = bool(payload.get("hidden_names_redacted", True))
    tiers_seen = list(payload.get("benchmark_tiers_seen") or [])
    tier_str = f" · 档位：`{', '.join(tiers_seen)}`" if tiers_seen else ""
    tracks = list(payload.get("tracks") or [])
    progs = list(payload.get("programs") or [])
    show_other_tracks = any(int(((tr.get("categories") or {}).get("Other") or {}).get("count") or 0) > 0 for tr in tracks)
    show_other_progs = any(int(((p.get("categories") or {}).get("Other") or {}).get("count") or 0) > 0 for p in progs)

    redaction_note = (
        "隐藏性能仅输出赛道级聚合统计，不泄漏单题源码与热点"
        if hidden_redacted
        else "⚠️ 私有调试模式：已启用 `--include-hidden-names`，严禁提交至公开仓库"
    )
    lines = [
        f"# RISC-V 动态指令执行画像报告（DUT: `{core}`）",
        "",
        f"- 生成时间：`{payload['generated_at']}`{tier_str}",
        f"- 采样源：{_describe_source_mode(source_mode)}",
        f"- 统计范围：共采集 **{payload['total_programs']}** 项程序（公开 `{payload['public_count']}` 项 · 隐藏性能 `{hidden_count}` 项；跳过 `{skipped_count}` · 失败 `{failed_count}` · 未匹配退休指令 `{unmatched_total:,}`；{redaction_note}）",
    ]
    if not hidden_redacted and hidden_count > 0:
        lines.append("")
        lines.append("> **⚠️ 私有调试模式警告**：本报告包含仓外隐藏性能单题明细，仅限本地调试，**严禁提交入公开主仓**。")
    if unmatched_total > 0:
        lines.append(f"- ⚠️ **注意**：检测到 `{unmatched_total:,}` 条未在 `.dis` 反汇编表命中的退休指令，占比均以已匹配指令为分母。")
    other_hdr = " Other (%) |" if show_other_tracks else ""
    other_sep = " ---: |" if show_other_tracks else ""
    lines.extend([
        "",
        "## 一、分赛道运行时动态指令分布（指令加权占比 vs 宏平均占比）",
        "",
        "### 1.1 指令加权占比（反映整体动态周期/指令总量重心）",
        "",
        f"| 赛道 / 分组 | 程序数 | 动态总指令数 | ALU (%) | LSU (%) | Branch (%) | MulDiv (%) | System (%) |{other_hdr} RVC 16-bit (%) |",
        f"| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |{other_sep} ---: |",
    ])
    for tr in tracks:
        cats = tr["categories"]
        other_cell = f" {cats['Other']['pct']:.2f}% |" if show_other_tracks else ""
        lines.append(
            f"| **{tr['label']}** (`{tr['track']}`) | {tr['program_count']} | {tr['matched_retired']:,} | "
            f"{cats['ALU']['pct']:.2f}% | {cats['LSU']['pct']:.2f}% | {cats['Branch']['pct']:.2f}% | "
            f"{cats['MulDiv']['pct']:.2f}% | {cats['System']['pct']:.2f}% |{other_cell} {tr['rvc_pct']:.2f}% |"
        )

    has_macro = any(tr.get("macro_avg_pct") for tr in tracks)
    if has_macro:
        lines.extend([
            "",
            "### 1.2 程序等权宏平均占比（防超大指令量程序主导赛道特征）",
            "",
            f"| 赛道 / 分组 | 程序数 | ALU (%) | LSU (%) | Branch (%) | MulDiv (%) | System (%) |{other_hdr} RVC 16-bit (%) |",
            f"| :--- | ---: | ---: | ---: | ---: | ---: | ---: |{other_sep} ---: |",
        ])
        for tr in tracks:
            mp = tr.get("macro_avg_pct") or {}
            other_mcell = f" {float(mp.get('Other', 0.0)):.2f}% |" if show_other_tracks else ""
            lines.append(
                f"| `{tr['track']}` | {tr['program_count']} | "
                f"{float(mp.get('ALU', 0.0)):.2f}% | {float(mp.get('LSU', 0.0)):.2f}% | "
                f"{float(mp.get('Branch', 0.0)):.2f}% | {float(mp.get('MulDiv', 0.0)):.2f}% | "
                f"{float(mp.get('System', 0.0)):.2f}% |{other_mcell} {float(tr.get('macro_rvc_pct', 0.0)):.2f}% |"
            )

    has_static = any(tr.get("static_categories") for tr in tracks)
    if has_static:
        lines.extend([
            "",
            "### 1.3 分赛道静态代码占比 vs 运行时动态占比对比（揭示循环热点偏差）",
            "",
            "| 赛道 / 分组 | 静态 ALU → 动态 ALU | 静态 LSU → 动态 LSU | 静态 Branch → 动态 Branch | 静态 MulDiv → 动态 MulDiv |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ])
        for tr in tracks:
            sc = tr.get("static_categories")
            dc = tr["categories"]
            if not sc:
                continue
            lines.append(
                f"| `{tr['track']}` | {sc['ALU']['pct']:.1f}% → **{dc['ALU']['pct']:.1f}%** | "
                f"{sc['LSU']['pct']:.1f}% → **{dc['LSU']['pct']:.1f}%** | "
                f"{sc['Branch']['pct']:.1f}% → **{dc['Branch']['pct']:.1f}%** | "
                f"{sc['MulDiv']['pct']:.1f}% → **{dc['MulDiv']['pct']:.1f}%** |"
            )

    if progs:
        sec2_title = (
            "## 二、公开程序逐项动态指令分布明细"
            if (hidden_redacted or hidden_count == 0)
            else "## 二、程序逐项动态指令分布明细（⚠️ 含隐藏调试项）"
        )
        p_other_hdr = " Other (%) |" if show_other_progs else ""
        p_other_sep = " ---: |" if show_other_progs else ""
        lines.extend([
            "",
            sec2_title,
            "",
            f"| 程序名 | 层级 | 动态退休指令 | 静态指令 | ALU (%) | LSU (%) | Branch (%) | MulDiv (%) | System (%) |{p_other_hdr} RVC (%) |",
            f"| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |{p_other_sep} ---: |",
        ])
        for p in progs:
            cats = p["categories"]
            st_tot = f"{p['static_total']:,}" if p.get("static_total") is not None else "-"
            p_other_cell = f" {cats['Other']['pct']:.1f}% |" if show_other_progs else ""
            lines.append(
                f"| `{p['name']}` | `{p['suite']}` | {p['matched_retired']:,} | {st_tot} | "
                f"{cats['ALU']['pct']:.1f}% | {cats['LSU']['pct']:.1f}% | {cats['Branch']['pct']:.1f}% | "
                f"{cats['MulDiv']['pct']:.1f}% | {cats['System']['pct']:.1f}% |{p_other_cell} {p['rvc_pct']:.1f}% |"
            )

    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="RISC-V 运行时动态指令执行画像引擎")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_an = sub.add_parser("analyze", help="分析单个程序的 pc_hist + .dis 或 Ibex trace_core 日志")
    p_an.add_argument("--dis", type=Path, default=None, help="objdump -d -M no-aliases 反汇编文件（pc_hist 必填；ibex_trace 可选用于补充静态对比）")
    p_an.add_argument("--pc-hist", type=Path, default=None, help="仿真器 --pc-hist 输出文件")
    p_an.add_argument("--ibex-trace", type=Path, default=None, help="Ibex trace_core_*.log 文件")
    p_an.add_argument("--strict-unmatched", action="store_true", help="存在未匹配退休指令或 header 总数失配时返回退出码 2")
    p_an.add_argument("--json", type=Path, default=None, help="可选：输出 JSON 文件")

    p_col = sub.add_parser("collect", help="批量运行测试集并采集分赛道动态指令执行画像")
    p_col.add_argument("--core", default="picorv32", help="被测核名（默认 picorv32）")
    p_col.add_argument("--suite-file", default="smoke", help="测试组合名或 YAML 路径（默认 smoke；支持 full 等）")
    p_col.add_argument("--filter", default="", help="可选：按程序名正则过滤")
    p_col.add_argument("--extra-bench-dir", action="append", type=Path, default=[], help="挂载仓外私有隐藏性能集目录")
    p_col.add_argument("-j", "--jobs", type=int, default=4, help="并行采集工作数（默认 4）")
    p_col.add_argument("--timeout", type=float, default=180.0, help="单测超时秒数（默认 180）")
    p_col.add_argument("--out-root", type=Path, default=None, help="公开程序临时构建目录（默认 build/<core>_dynprof）")
    p_col.add_argument("--include-hidden-names", action="store_true", help="仅本地私有调试用：在明细中保留隐藏程序名（默认关闭，严格按 仅聚合赛道）")
    p_col.add_argument("--strict", action="store_true", help="存在失败用例、未匹配退休指令或 header 总数失配时返回退出码 2")
    p_col.add_argument("--json", type=Path, default=REPO_ROOT / "build" / "dynamic_profile.json", help="输出 JSON 路径")
    p_col.add_argument("--markdown", type=Path, default=None, help="可选：输出 Markdown 分布表路径")
    p_col.add_argument(
        "--sandbox",
        choices=("none", "docker"),
        default="none",
        help="执行隔离模式：none（仅限本地已审计核）或 docker（断网只读限额 Docker 沙箱，推荐用于第三方参赛核）",
    )
    p_col.add_argument("--sandbox-image", default=DEFAULT_SANDBOX_IMAGE, help=f"Docker 沙箱镜像名（默认 {DEFAULT_SANDBOX_IMAGE}）")
    p_col.add_argument("--sandbox-cpus", type=float, default=2.0, help="Docker 沙箱单容器 CPU 配额（默认 2.0）")
    p_col.add_argument("--sandbox-memory", default="1g", help="Docker 沙箱单容器内存配额（默认 1g）")
    p_col.add_argument("--sandbox-pids", type=int, default=128, help="Docker 沙箱单容器 PID 上限（默认 128）")
    p_col.add_argument("--sandbox-fsize", default="128m", help="Docker 沙箱单文件体积上限（默认 128m）")
    p_col.add_argument("--sandbox-disk-mb", type=int, default=256, help="Docker 沙箱 /scratch 容量上限 MB（默认 256）")
    p_col.add_argument("--sandbox-tmpfs-mb", type=int, default=64, help="Docker 沙箱 /tmp 容量上限 MB（默认 64）")

    args = ap.parse_args(argv)

    if args.cmd == "analyze":
        if args.ibex_trace is not None:
            if not args.ibex_trace.is_file():
                print(f"[ERROR] --ibex-trace 文件不存在: {args.ibex_trace}", file=sys.stderr)
                return 1
            if args.dis is not None and not args.dis.is_file():
                print(f"[ERROR] --dis 文件不存在: {args.dis}", file=sys.stderr)
                return 1
            rep = profile_from_ibex_trace(args.ibex_trace, dis_path=args.dis)
        elif args.dis is not None and args.pc_hist is not None:
            if not args.dis.is_file():
                print(f"[ERROR] --dis 文件不存在: {args.dis}", file=sys.stderr)
                return 1
            if not args.pc_hist.is_file():
                print(f"[ERROR] --pc-hist 文件不存在: {args.pc_hist}", file=sys.stderr)
                return 1
            rep = profile_from_pc_hist(args.dis, args.pc_hist)
        else:
            print("[ERROR] 请提供 (--dis + --pc-hist) 或 --ibex-trace", file=sys.stderr)
            return 1
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(rep, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        other_pct = rep["categories"]["Other"]["pct"]
        extra_other = f" Other={other_pct:.1f}%" if other_pct > 0 else ""
        print(
            f"[ OK ] source={rep['source']} | retired={rep['matched_retired']:,} (unmatched={rep['unmatched_retired']}) | "
            + " ".join(f"{c}={rep['categories'][c]['pct']:.1f}%" for c in ("ALU", "LSU", "Branch", "MulDiv", "System"))
            + f"{extra_other} | RVC={rep['rvc_pct']:.1f}%"
        )
        if rep.get("header_total_mismatch"):
            print(
                f"[WARN] pc_hist 头声明 total_retired={rep.get('header_total_retired')} 与实际解析 {rep['total_retired']} 不一致",
                file=sys.stderr,
            )
        if args.strict_unmatched and (rep["unmatched_retired"] > 0 or rep.get("header_total_mismatch")):
            return 2
        return 0

    if args.cmd == "collect":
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
        if sandbox_cfg.mode == "docker":
            sb_ok, sb_info = verify_sandbox_ready(sandbox_cfg)
            if not sb_ok:
                print(f"[ERROR] Docker 沙箱不可用: {sb_info}", file=sys.stderr)
                return 1
            print(
                f"[INFO] dynamic_profile Docker 沙箱隔离已启用 ({sb_info}): "
                f"--network=none --read-only cpus={sandbox_cfg.cpus} mem={sandbox_cfg.normalized_memory}"
            )
        else:
            if os.name == "nt":
                print("[ERROR] collect 子命令需在 WSL/Linux 环境执行 Verilator 仿真（或使用 --sandbox docker；analyze 子命令可直接跨平台运行）。", file=sys.stderr)
                return 1
            print("[INFO] dynamic_profile 当前以本机直跑模式执行（--sandbox none，仅建议用于已审计受信任核；第三方核请启用 --sandbox docker）。")
        import runner  # noqa: PLC0415

        core_cfg = runner.load_core_config(args.core)
        extra_dirs = [d.expanduser().resolve() for d in (args.extra_bench_dir or [])]
        for ed in extra_dirs:
            if not ed.is_dir():
                print(f"[ERROR] --extra-bench-dir 不存在: {ed}", file=sys.stderr)
                return 1

        suite_cfg = runner.load_suite_config(args.suite_file) if args.suite_file else None
        pub_yamls = [(yp, False) for yp in runner.discover_yamls(REPO_ROOT / "bench")]
        ext_yamls = [(yp, True) for ed in extra_dirs for yp in runner.discover_yamls(ed)]

        pub_tasks: list[tuple[Path, dict]] = []
        ext_tasks: list[tuple[Path, dict]] = []
        seen_names: dict[str, Path] = {}
        for yp, is_ext in pub_yamls + ext_yamls:
            doc = yaml.safe_load(yp.read_text(encoding="utf-8"))
            if not isinstance(doc, dict) or "name" not in doc:
                continue
            tname = str(doc["name"])
            if tname in seen_names:
                print(
                    f"[ERROR] 检测到重名测试程序 '{tname}'（公开集与 --extra-bench-dir 不允许重名覆盖）",
                    file=sys.stderr,
                )
                return 1
            seen_names[tname] = yp
            doc["visibility"] = str(doc.get("visibility") or ("hidden" if is_ext else "public"))
            if is_ext:
                ext_tasks.append((yp, doc))
            else:
                pub_tasks.append((yp, doc))

        try:
            selected = _select_tasks_for_collect(pub_tasks, ext_tasks, suite_cfg, extra_dirs, runner)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        if args.filter:
            rx = re.compile(args.filter)
            selected = [(yp, d) for yp, d in selected if rx.search(d["name"])]

        if not selected:
            print("[ERROR] 未匹配到待采集的测试程序", file=sys.stderr)
            return 1

        out_root = (args.out_root or (REPO_ROOT / "build" / f"{core_cfg.name}_dynprof")).resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        print(f"[INFO] 开始采集 {core_cfg.name} 动态指令画像：{len(selected)} 项程序 (jobs={args.jobs})...")

        raw_profiles: list[dict[str, Any]] = []
        skipped_items: list[dict[str, Any]] = []
        failed_items: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.jobs, len(selected)))) as pool:
            futs = [
                pool.submit(
                    _collect_one_test,
                    yp,
                    doc,
                    core_cfg,
                    out_root,
                    args.timeout,
                    include_hidden_names=args.include_hidden_names,
                    sandbox_cfg=sandbox_cfg,
                )
                for yp, doc in selected
            ]
            for fut in concurrent.futures.as_completed(futs):
                status, info = fut.result()
                if status == "ok":
                    raw_profiles.append(info)
                elif status == "skipped":
                    skipped_items.append(info)
                else:
                    failed_items.append(info)

        raw_profiles.sort(key=lambda x: (0 if x["visibility"] == "public" else 1, x["suite"], x["name"]))
        if not raw_profiles:
            print(
                f"[ERROR] 未采集到任何有效动态画像 (skipped={len(skipped_items)}, failed={len(failed_items)}；请确认仿真器已支持 --pc-hist 或 Ibex tracer)",
                file=sys.stderr,
            )
            return 1

        sources_seen = sorted({str(p["source"]) for p in raw_profiles})
        source_mode = sources_seen[0] if len(sources_seen) == 1 else "mixed"
        unmatched_total = sum(int(p.get("unmatched_retired") or 0) for p in raw_profiles)
        header_mismatch_count = sum(1 for p in raw_profiles if p.get("header_total_mismatch"))
        tiers_seen = sorted({str(p.get("benchmark_tier") or "shortened_sim") for p in raw_profiles})

        track_map = _load_track_membership(extra_dirs)
        pub_items = [p for p in raw_profiles if p["visibility"] != "hidden"]
        hid_items = [p for p in raw_profiles if p["visibility"] == "hidden"]

        tracks_out: list[dict[str, Any]] = []
        if pub_items:
            tracks_out.append(aggregate_profiles(pub_items, group_key="public_l1"))
        assigned_hidden_names: set[str] = set()
        for tr_key in ("perf_compute", "perf_control", "perf_memory", "perf_composite"):
            grp = [p for p in raw_profiles if track_map.get(p["name"]) == tr_key]
            if grp:
                tracks_out.append(aggregate_profiles(grp, group_key=tr_key))
                assigned_hidden_names.update(p["name"] for p in grp if p["visibility"] == "hidden")
        perf_items = [p for p in raw_profiles if p["suite"] == "bench"]
        if perf_items:
            tracks_out.append(aggregate_profiles(perf_items, group_key="perf_all"))
            assigned_hidden_names.update(p["name"] for p in perf_items if p["visibility"] == "hidden")
        unassigned_hidden = [p for p in hid_items if p["name"] not in assigned_hidden_names]
        if unassigned_hidden:
            tracks_out.append(aggregate_profiles(unassigned_hidden, group_key="hidden_other"))

        # 防作弊脱敏：默认公开输出仅保留公开单题明细，隐藏测试只通过赛道聚合暴露
        visible_programs = list(raw_profiles) if args.include_hidden_names else list(pub_items)

        payload: dict[str, Any] = {
            "schema_version": 1,
            "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "core": core_cfg.name,
            "source_mode": source_mode,
            "source_modes_seen": sources_seen,
            "benchmark_tiers_seen": tiers_seen,
            "total_programs": len(raw_profiles),
            "public_count": len(pub_items),
            "hidden_count": len(hid_items),
            "skipped_count": len(skipped_items),
            "failed_count": len(failed_items),
            "unmatched_total": unmatched_total,
            "header_mismatch_count": header_mismatch_count,
            "hidden_names_redacted": not args.include_hidden_names,
            "categories_order": list(CATEGORY_ORDER),
            "tracks": tracks_out,
            "programs": visible_programs,
        }

        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
            print(f"[ OK ] 动态画像 JSON 已生成: {args.json}")
        if args.markdown:
            args.markdown.parent.mkdir(parents=True, exist_ok=True)
            args.markdown.write_text(render_markdown_report(payload), encoding="utf-8", newline="\n")
            print(f"[ OK ] 动态画像 Markdown 已生成: {args.markdown}")

        print(
            f"\n[INFO] 采集汇总: ok={len(raw_profiles)}, skipped={len(skipped_items)}, failed={len(failed_items)}, "
            f"unmatched={unmatched_total:,}, source={source_mode}"
        )
        for fi in failed_items:
            print(f"[WARN] 采集失败: {fi['name']} ({fi['reason']})", file=sys.stderr)
        print("\n=== Track Dynamic Instruction Mix Summary ===")
        for tr in tracks_out:
            c = tr["categories"]
            print(
                f"  {tr['track']:<16} (n={tr['program_count']:>2}, insts={tr['matched_retired']:>11,}) | "
                f"ALU={c['ALU']['pct']:>5.1f}%  LSU={c['LSU']['pct']:>5.1f}%  "
                f"BR={c['Branch']['pct']:>5.1f}%  MD={c['MulDiv']['pct']:>5.1f}%  "
                f"SYS={c['System']['pct']:>4.1f}%  RVC={tr['rvc_pct']:>5.1f}%"
            )
        if args.strict and (failed_items or unmatched_total > 0 or header_mismatch_count > 0):
            return 2
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
