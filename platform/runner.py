#!/usr/bin/env python3
"""platform/runner.py -- RISC-V 自动化评测与打榜平台 · 多核调度、6 态汇总与横向对比引擎

功能：
  1. 读取并校验 cores/<core>/core.yaml（基于 platform/schemas/core.schema.json），
     实现“测试程序与处理器核解耦”，统一调度 Ibex / PicoRV32 及后续新核；
  2. 自动发现 bench/ 下所有声明式 test.yaml，并用 platform/schemas/test.schema.json 逐一校验；
  3. 自动比对 test.yaml 的 isa.requires 与被测核扩展集合，不满足则判为 SKIP_INCOMPATIBLE；
  4. 多线程并行调用 core.yaml 声明的仿真脚本（产物按 build/<core>/<程序名>/ 隔离），
     严格执行 6 态分类状态机：
       PASS / FAIL_WRONG_RESULT / FAIL_COMPILE / FAIL_SIM_ERROR / TIMEOUT / SKIP_INCOMPATIBLE
  5. 采集周期数、退休指令数、CPI、100 MHz 等效执行时间 (us)、ELF 代码体积 (.text/.data/.bss)
     及基准自带得分 (如 CoreMark/MHz)，支持单核汇总与 --compare 多核横向对比。

示例用法：
  python3 platform/runner.py --core ibex -j 4
  python3 platform/runner.py --core picorv32 -j 4
  python3 platform/runner.py --core ibex --suite-file platform/suites/smoke.yaml -j 4
  python3 platform/runner.py --core ibex --suite-file perf --list-tests
  python3 platform/runner.py --compare ibex,picorv32 -j 4
  python3 platform/runner.py --compare ibex,picorv32 --no-run
  python3 platform/runner.py --core ibex --core-isa I,Zicsr --no-run

退出码：
  0 - 所有未跳过的测试均为 PASS
  1 - 存在 FAIL_WRONG_RESULT / FAIL_COMPILE / FAIL_SIM_ERROR / TIMEOUT 或配置错误
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import csv
import datetime
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

_PLATFORM_DIR = Path(__file__).resolve().parent
if str(_PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(_PLATFORM_DIR))
from sandbox import (  # noqa: E402
    DEFAULT_SANDBOX_IMAGE,
    SandboxConfig,
    resolve_effective_docker_bin,
    run_test_in_docker_sandbox,
    sandbox_temp_base_dir,
    validate_core_env,
    verify_sandbox_ready,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = Path(__file__).resolve().parent / "schemas"
SUITES_DIR = Path(__file__).resolve().parent / "suites"
TEST_SCHEMA_PATH = SCHEMAS_DIR / "test.schema.json"
CORE_SCHEMA_PATH = SCHEMAS_DIR / "core.schema.json"
SUITE_SCHEMA_PATH = SCHEMAS_DIR / "suite.schema.json"
CORES_DIR = REPO_ROOT / "cores"

# 平台统一 6 态常量（与 INTEGRATED_PLAN.md 对齐）+ 功能门禁跳过态
ST_PASS = "PASS"
ST_FAIL_WRONG = "FAIL_WRONG_RESULT"
ST_FAIL_COMPILE = "FAIL_COMPILE"
ST_FAIL_SIM = "FAIL_SIM_ERROR"
ST_TIMEOUT = "TIMEOUT"
ST_SKIP = "SKIP_INCOMPATIBLE"
ST_SKIP_GATED = "SKIP_FUNC_GATE"

ALL_STATES = (
    ST_PASS,
    ST_FAIL_WRONG,
    ST_FAIL_COMPILE,
    ST_FAIL_SIM,
    ST_TIMEOUT,
    ST_SKIP,
)

FAIL_STATES = (
    ST_FAIL_WRONG,
    ST_FAIL_COMPILE,
    ST_FAIL_SIM,
    ST_TIMEOUT,
)

FUNC_SUITES = ("isa", "custom")
PERF_SUITES = ("bench",)

CERT_CERTIFIED = "CERTIFIED"
CERT_DISQUALIFIED = "DISQUALIFIED"
CERT_UNVERIFIED = "UNVERIFIED"

SUITE_ORDER = {"isa": 0, "custom": 1, "bench": 2, "smoke": 3}

CANONICAL_STD_EXTS = ("I", "E", "M", "A", "F", "D", "C", "B")
PRIV_MODE_ORDER = ("M", "S", "U")
STANDARD_ISA_CLASSES = ("RV32I", "RV32IM", "RV32IMC")
STANDARD_ISA_CLASS_META = {
    "RV32I": {
        "label": "RV32I 标准榜（只带 I 扩展）",
        "func_suite": "func_rv32i",
        "func_count": 18,
        "func_desc": "11 项 rv32ui + 7 项纯 I 自编 L1 专项（不含 M/C）",
    },
    "RV32IM": {
        "label": "RV32IM 标准榜（IM 扩展）",
        "func_suite": "func_rv32im",
        "func_count": 27,
        "func_desc": "11 项 rv32ui + 8 项 rv32um + 8 项 L1 自编专项（-march=rv32im，禁 C）",
    },
    "RV32IMC": {
        "label": "RV32IMC 标准榜（IMC 扩展）",
        "func_suite": "func_rv32imc",
        "func_count": 28,
        "func_desc": "28 项 L1 核心功能（11 项 rv32ui + 8 项 rv32um + 1 项 rv32uc_rvc 压缩指令单测 + 8 项 C 自编专项）",
    },
}


def derive_isa_base(xlen: int, extensions: set[str]) -> str:
    """按 RISC-V 规范标准顺序推导基础 ISA 标识（如 RV32I / RV32IM / RV32IMC）。"""
    letters = "".join(ext for ext in CANONICAL_STD_EXTS if ext in extensions)
    if not letters:
        letters = "I"
    return f"RV{xlen}{letters}"


def derive_isa_profile(xlen: int, extensions: set[str], priv_modes: list[str] | None = None) -> str:
    """推导简洁无歧义的 ISA Profile 标签（如 RV32IMC / RV32IM / RV32I；不再叠加易混淆的 +M 特权后缀）。"""
    _ = priv_modes
    return derive_isa_base(xlen, extensions)


def derive_standard_isa_class(xlen: int, extensions: set[str]) -> str:
    """将标准榜参评核按支持的硬件指令集归入 RV32I / RV32IM / RV32IMC 三类独立分榜。
    超集扩展核（如 RV32IMAC）在标准榜执行 RV32IMC 统一 -O2 基准时按 {I,M,C} 归入 RV32IMC 分榜。
    """
    has_m = "M" in extensions
    has_c = "C" in extensions
    if has_m and has_c:
        return f"RV{xlen}IMC"
    if has_m:
        return f"RV{xlen}IM"
    if has_c:
        return f"RV{xlen}IC"
    return f"RV{xlen}I"


def resolve_effective_march(test_march: str, core_cfg: CoreConfig) -> str:
    """将 test.yaml 的 -march（含单字母扩展与 _z* 多字母扩展）与被测核能力求交集，防止编出核不支持的指令。"""
    m = re.match(r"^(rv(?:32|64))([a-z]+)((?:_[a-z0-9]+)*)$", test_march.strip().lower())
    if not m:
        return core_cfg.default_march or test_march
    prefix, std_letters, z_suffix = m.group(1), m.group(2), m.group(3)
    core_lower = {e.lower() for e in core_cfg.isa_extensions}
    kept = "".join(ch for ch in std_letters if ch in core_lower)
    if not kept:
        kept = "e" if "e" in core_lower else "i"
    kept_z: list[str] = []
    for zext in (z for z in z_suffix.split("_") if z):
        # Zicntr (rdcycle/rdinstret) 依赖 GCC 汇编器识别 csrr 指令，需保留 _zicsr
        if zext in core_lower or (zext == "zicsr" and "zicntr" in core_lower):
            kept_z.append(zext)
    z_out = ("_" + "_".join(kept_z)) if kept_z else ""
    return f"{prefix}{kept}{z_out}"


def load_isa_probe_summary(core_name: str) -> dict | None:
    """若存在 build/<core>/isa_probe.json，读取硬件 ISA 探针校验摘要。"""
    probe_path = REPO_ROOT / "build" / core_name / "isa_probe.json"
    if not probe_path.is_file():
        return None
    try:
        doc = json.loads(probe_path.read_text(encoding="utf-8"))
        return {
            "status": doc.get("status", "UNKNOWN"),
            "probe_mode": doc.get("probe_mode", ""),
            "detected_profile": doc.get("detected_profile", ""),
            "declared_profile": doc.get("declared_profile", ""),
            "detected_extensions": doc.get("detected_extensions", []),
            "declared_but_missing": doc.get("declared_but_missing", []),
            "detected_but_undeclared": doc.get("detected_but_undeclared", []),
            "declared_priv_modes": doc.get("declared_priv_modes", []),
            "detected_priv_modes": doc.get("detected_priv_modes", []),
            "priv_mismatch": doc.get("priv_mismatch", []),
            "misa_raw": doc.get("misa_raw"),
            "generated_at": doc.get("generated_at", ""),
        }
    except Exception:
        return None


def load_provenance_summary_for_core(core_name: str, out_root: Path | None = None) -> dict | None:
    """若存在 build/<core>/provenance.json，读取场景 A 溯源摘要并实时核验其自校验摘要。"""
    try:
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        from provenance import load_provenance_summary  # noqa: PLC0415

        return load_provenance_summary(core_name, build_dir=out_root)
    except Exception:
        return None


def emit_core_provenance(
    core_cfg: CoreConfig,
    out_root: Path,
    results_json: Path | None,
    snapshot_dir: Path | None = None,
    strict: bool = False,
) -> Path:
    """为指定核生成场景 A 不可变 provenance.json（可选同步打包只读源码快照）。"""
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    from provenance import generate_provenance  # noqa: PLC0415

    probe_json = out_root / "isa_probe.json"
    if not probe_json.is_file():
        probe_json = REPO_ROOT / "build" / core_cfg.name / "isa_probe.json"
    doc, prov_path = generate_provenance(
        core_name=core_cfg.name,
        build_dir=out_root,
        results_json=results_json if (results_json and results_json.is_file()) else None,
        isa_probe_json=probe_json if probe_json.is_file() else None,
        out_path=out_root / "provenance.json",
        snapshot_dir=snapshot_dir,
        strict=strict,
        core_yaml_override=core_cfg.yaml_path,
    )
    up = doc["upstream_rtl"]
    snap = doc.get("snapshot")
    snap_note = f"  snapshot={snap['archive_filename']}" if isinstance(snap, dict) else ""
    print(
        f"[ OK ] 场景 A 溯源证明已生成: {safe_rel(prov_path)} "
        f"(status={doc['attestation_status']} commit={up['pinned_commit'][:12]} "
        f"rtl_tree={up['rtl_tree_sha256'][:12]} elfs={doc['benchmark_artifacts']['elf_count']}{snap_note})"
    )
    return prov_path


@dataclass
class CoreConfig:
    name: str
    display_name: str
    description: str
    yaml_path: Path
    xlen: int
    default_march: str
    isa_extensions: set[str]
    priv_modes: list[str]
    isa_base: str
    isa_profile: str
    isa_track: str
    standard_isa_class: str
    architecture: str
    language: str
    bus_protocol: str
    backend: str
    run_script: Path
    log_file: str
    timeout_re: re.Pattern[str]
    cycle_scale: float = 1.0
    env: dict[str, str] = field(default_factory=dict)
    memory_map: dict[str, int] = field(default_factory=dict)
    ppa: dict[str, object] = field(default_factory=dict)
    cache_info: dict[str, object] = field(default_factory=dict)
    cycles_source: str = "mmio_timer"
    instret_source: str = "none"
    provenance: dict[str, object] = field(default_factory=dict)
    role: str = "standard"


def derive_cache_info(microarch: dict) -> dict[str, object]:
    """解析或兜底推导片上 Cache 结构描述，用于排行榜显式徽章与分组筛选。"""
    raw = microarch.get("cache") if isinstance(microarch, dict) else None
    if isinstance(raw, dict):
        ic_kb = float(raw.get("icache_kb") or 0)
        dc_kb = float(raw.get("dcache_kb") or 0)
        has_c = bool(raw.get("has_cache")) if "has_cache" in raw else (ic_kb > 0 or dc_kb > 0)
        policy = str(raw.get("policy") or ("none" if not has_c else "other"))
        label = str(raw.get("label") or "").strip()
        if not label:
            if not has_c:
                label = "无 Cache"
            else:
                pol_tag = {"wt": "WT ", "wb": "WB "}.get(policy, "")
                parts = []
                if ic_kb > 0:
                    parts.append(f"{ic_kb:g}KB I$")
                if dc_kb > 0:
                    parts.append(f"{dc_kb:g}KB {pol_tag}D$")
                label = " + ".join(parts) if parts else "含 Cache"
        return {
            "has_cache": has_c,
            "icache_kb": ic_kb,
            "dcache_kb": dc_kb,
            "policy": policy,
            "label": label,
        }
    params = (microarch.get("params") or {}) if isinstance(microarch, dict) else {}
    ic_b = float(params.get("iCacheSize") or 0)
    dc_b = float(params.get("dCacheSize") or 0)
    if ic_b > 0 or dc_b > 0:
        ic_kb = ic_b / 1024.0
        dc_kb = dc_b / 1024.0
        parts = []
        if ic_kb > 0:
            parts.append(f"{ic_kb:g}KB I$")
        if dc_kb > 0:
            parts.append(f"{dc_kb:g}KB D$")
        return {
            "has_cache": True,
            "icache_kb": ic_kb,
            "dcache_kb": dc_kb,
            "policy": "other",
            "label": " + ".join(parts),
        }
    return {
        "has_cache": False,
        "icache_kb": 0.0,
        "dcache_kb": 0.0,
        "policy": "none",
        "label": "无 Cache",
    }


@dataclass
class SuiteConfig:
    name: str
    display_name: str
    category: str
    description: str
    yaml_path: Path
    include_suites: list[str] = field(default_factory=list)
    include_tests: list[str] = field(default_factory=list)
    exclude_tests: list[str] = field(default_factory=list)
    isa_subset: list[str] = field(default_factory=list)
    filter_regex: str | None = None
    exact_tests: int | None = None
    min_tests: int | None = None
    max_tests: int | None = None
    timeout_s: float | None = None
    estimated_wall_s: float | None = None
    gate_role: str = "none"
    dimensions: list[dict] = field(default_factory=list)

    def to_profile_dict(self, selected_count: int) -> dict:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "category": self.category,
            "file": safe_rel(self.yaml_path),
            "gate_role": self.gate_role,
            "selected_count": selected_count,
        }


VIS_PUBLIC = "public"
VIS_HIDDEN = "hidden"

STANDARD_MEMORY_MAP = {
    "ram_base": 0x00100000,
    "ram_size": 0x00100000,
    "entry": 0x00100080,
    "uart_out": 0x00020000,
    "halt_addr": 0x00020008,
    "timer_base": 0x00030000,
}

HIDDEN_ALIAS_RE = re.compile(r"^hidden_(?:perf|func)_\d{2,}$")
SCORE_DECIMAL_RE = re.compile(r"^\d+(?:\.\d{1,6})?$")
SCORE_MAX_VALUE = 1_000_000.0

TIER_SHORTENED = "shortened_sim"
TIER_FORMAL = "formal_hardware"
TIER_MIXED = "mixed"
VALID_TIERS = (TIER_SHORTENED, TIER_FORMAL)
TIER_LABELS_ZH = {
    TIER_SHORTENED: "⏱ 缩短仿真估算 (shortened_sim)",
    TIER_FORMAL: "🏁 正式硬件全量 (formal_hardware)",
    TIER_MIXED: "⚠️ 混合档位 (mixed · 含缩短仿真与正式硬件，禁止直接混比)",
}


def validate_score_value(raw: str | float | int | None) -> str | None:
    """严格校验基准上报得分（如 CoreMark/MHz）：仅接受有限非负十进制数且限制精度，防侧信道编码与异常值注入。"""
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s or not SCORE_DECIMAL_RE.match(s):
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0 or val > SCORE_MAX_VALUE:
        return None
    norm = f"{val:.4f}".rstrip("0").rstrip(".")
    return norm or "0"


def build_hidden_alias_map(items: list[tuple[str, str, str]]) -> dict[str, str]:
    """为所有 visibility == 'hidden' 的测试项分配确定性、幂等的盲测代号（hidden_perf_01 / hidden_func_01）。"""
    perf_real: set[str] = set()
    func_real: set[str] = set()
    alias_map: dict[str, str] = {}
    used_perf: set[str] = set()
    used_func: set[str] = set()
    for name, suite, vis in items:
        if vis != VIS_HIDDEN:
            continue
        if HIDDEN_ALIAS_RE.match(name):
            alias_map[name] = name
            if name.startswith("hidden_perf_"):
                used_perf.add(name)
            else:
                used_func.add(name)
        elif suite in PERF_SUITES:
            perf_real.add(name)
        else:
            func_real.add(name)
    idx_p = 1
    for real_name in sorted(perf_real):
        while f"hidden_perf_{idx_p:02d}" in used_perf:
            idx_p += 1
        alias = f"hidden_perf_{idx_p:02d}"
        alias_map[real_name] = alias
        used_perf.add(alias)
        idx_p += 1
    idx_f = 1
    for real_name in sorted(func_real):
        while f"hidden_func_{idx_f:02d}" in used_func:
            idx_f += 1
        alias = f"hidden_func_{idx_f:02d}"
        alias_map[real_name] = alias
        used_func.add(alias)
        idx_f += 1
    return alias_map


def sanitize_hidden_reason(status: str, raw_reason: str) -> str:
    """对隐藏测试的失败/超时原因做严格防作弊脱敏，绝不泄漏期望值、地址偏移、输入路径或串口日志片段。"""
    if status == ST_PASS:
        return ""
    if status == ST_SKIP:
        return raw_reason
    if status == ST_SKIP_GATED:
        return raw_reason or "skipped by --gate-func"
    if status == "MANUAL":
        return "hidden test repro redacted (anti-cheat)"
    if status == ST_FAIL_WRONG:
        return "hidden test failed (details redacted)"
    if status == ST_FAIL_COMPILE:
        return "hidden test build failed (details redacted)"
    if status == ST_FAIL_SIM:
        return "hidden test sim error (details redacted)"
    if status == ST_TIMEOUT:
        return "hidden test timeout (details redacted)"
    return "hidden test error (details redacted)"


def sanitize_result_for_output(r: TestResult, alias_name: str | None = None) -> TestResult:
    """输出前二次兜底脱敏：确保任何 visibility=hidden 的结果绝不外泄真实题名、路径、原始失败细节或 score 侧信道。"""
    if r.visibility != VIS_HIDDEN:
        return r
    eff_name = alias_name if alias_name else r.name
    return TestResult(
        name=eff_name,
        suite=r.suite,
        rel_dir=f"<hidden>/{eff_name}",
        status=r.status,
        reason=sanitize_hidden_reason(r.status, r.reason),
        cycles=r.cycles,
        instret=r.instret,
        cpi=r.cpi,
        time_100mhz_us=r.time_100mhz_us,
        text_bytes=r.text_bytes,
        data_bytes=r.data_bytes,
        bss_bytes=r.bss_bytes,
        score=None,
        wall_s=r.wall_s,
        bus_wait_cycles=r.bus_wait_cycles,
        stall_cycles=r.stall_cycles,
        flush_events=r.flush_events,
        visibility=VIS_HIDDEN,
        benchmark_tier=r.benchmark_tier,
    )


def sanitize_results_for_output(
    results: list[TestResult],
    alias_map: dict[str, str] | None = None,
) -> list[TestResult]:
    """批量对结果集执行严格盲测匿名化与脱敏。"""
    eff_map = (
        alias_map
        if alias_map is not None
        else build_hidden_alias_map([(r.name, r.suite, r.visibility) for r in results])
    )
    return [
        sanitize_result_for_output(r, alias_name=eff_map.get(r.name))
        for r in results
    ]


def _sanitize_gate_info(gate_info: dict | None, alias_map: dict[str, str]) -> dict | None:
    if gate_info is None:
        return None
    out = dict(gate_info)
    for k in ("failed_func_tests", "skipped_perf_tests"):
        if isinstance(out.get(k), list):
            out[k] = [alias_map.get(str(x), str(x)) for x in out[k]]
    return out


@dataclass
class TestResult:
    name: str
    suite: str
    rel_dir: str
    status: str
    reason: str = ""
    cycles: int | None = None
    instret: int | None = None
    cpi: float | None = None
    time_100mhz_us: float | None = None
    text_bytes: int | None = None
    data_bytes: int | None = None
    bss_bytes: int | None = None
    score: str | None = None
    wall_s: float = 0.0
    bus_wait_cycles: int | None = None
    stall_cycles: int | None = None
    flush_events: int | None = None
    visibility: str = VIS_PUBLIC
    benchmark_tier: str = TIER_SHORTENED


def compute_tier_summary(results: list[TestResult]) -> dict:
    """按 benchmark_tier (shortened_sim / formal_hardware) 统计评测档位构成，防估算档与正式档混排。"""
    n_short = sum(1 for r in results if r.benchmark_tier == TIER_SHORTENED)
    n_formal = sum(1 for r in results if r.benchmark_tier == TIER_FORMAL)
    perf_items = [r for r in results if r.suite in PERF_SUITES]
    p_short = sum(1 for r in perf_items if r.benchmark_tier == TIER_SHORTENED)
    p_formal = sum(1 for r in perf_items if r.benchmark_tier == TIER_FORMAL)

    # 若含性能基准，优先以性能基准档位判定主榜档位；否则按全集判定
    basis_short, basis_formal = (p_short, p_formal) if perf_items else (n_short, n_formal)
    if basis_short > 0 and basis_formal > 0:
        eff_tier = TIER_MIXED
    elif basis_formal > 0:
        eff_tier = TIER_FORMAL
    else:
        eff_tier = TIER_SHORTENED
    return {
        "effective_tier": eff_tier,
        "label_zh": TIER_LABELS_ZH[eff_tier],
        "is_mixed": eff_tier == TIER_MIXED,
        "has_shortened": n_short > 0,
        "has_formal": n_formal > 0,
        "shortened_sim_count": n_short,
        "formal_hardware_count": n_formal,
        "perf_shortened_count": p_short,
        "perf_formal_count": p_formal,
    }


def compute_visibility_summary(results: list[TestResult]) -> dict:
    """按 visibility (public / hidden) 拆分统计通过率与功能/性能分层结果。"""
    def _bucket(vis: str) -> dict:
        items = [r for r in results if r.visibility == vis]
        n_pass = sum(1 for r in items if r.status == ST_PASS)
        n_skip = sum(1 for r in items if r.status == ST_SKIP)
        n_gated = sum(1 for r in items if r.status == ST_SKIP_GATED)
        n_fail = sum(1 for r in items if r.status in FAIL_STATES)
        denom = len(items) - n_skip - n_gated
        rate = round(100.0 * n_pass / denom, 1) if denom > 0 else None
        func_items = [r for r in items if r.suite in FUNC_SUITES]
        perf_items = [r for r in items if r.suite in PERF_SUITES]
        return {
            "total": len(items),
            "pass": n_pass,
            "fail": n_fail,
            "skip": n_skip,
            "gated": n_gated,
            "compat_pass_rate_pct": rate,
            "func_total": len(func_items),
            "func_pass": sum(1 for r in func_items if r.status == ST_PASS),
            "perf_total": len(perf_items),
            "perf_pass": sum(1 for r in perf_items if r.status == ST_PASS),
        }

    pub = _bucket(VIS_PUBLIC)
    hid = _bucket(VIS_HIDDEN)
    return {
        "has_hidden": hid["total"] > 0,
        "public": pub,
        "hidden": hid,
    }


BUS_WAIT_RE = re.compile(r"^Bus stall cycles:.*\btotal=(\d+)\b", re.M)
STALL_CYCLES_RE = re.compile(r"^Stall cycles:\s*(\d+)\b", re.M)
FLUSH_EVENTS_RE = re.compile(r"^Flush events:\s*(\d+)\b", re.M)
EXEC_CYCLES_RE = re.compile(r"^Executed cycles:\s*(\d+)\b", re.M)
HOST_TIMER_RE = re.compile(
    r"^Host timer reads:\s*count=(\d+)\s+span=(\d+)(?:\s+samples=([0-9,]+))?",
    re.M,
)


def parse_sim_microarch_counters(sim_out: str) -> dict[str, int | None]:
    """从 sim_stdout.txt 解析可选微架构与总线等待计数器（无输出时返回 None，保持向后兼容）。"""
    m_bus = BUS_WAIT_RE.search(sim_out)
    m_stall = STALL_CYCLES_RE.search(sim_out)
    m_flush = FLUSH_EVENTS_RE.search(sim_out)
    return {
        "bus_wait_cycles": int(m_bus.group(1)) if m_bus else None,
        "stall_cycles": int(m_stall.group(1)) if m_stall else None,
        "flush_events": int(m_flush.group(1)) if m_flush else None,
    }


def parse_host_timer_telemetry(sim_out: str) -> dict[str, Any]:
    """从 sim_stdout.txt 解析主机侧 C++ 底座真实仿真拍数与 MMIO 计时器采样轨迹。"""
    m_exec = EXEC_CYCLES_RE.search(sim_out)
    m_timer = HOST_TIMER_RE.search(sim_out)
    samples: list[int] | None = None
    if m_timer and m_timer.group(3):
        samples = [int(x) for x in m_timer.group(3).split(",") if x]
    return {
        "executed_cycles": int(m_exec.group(1)) if m_exec else None,
        "host_timer_reads": int(m_timer.group(1)) if m_timer else None,
        "host_timer_span": int(m_timer.group(2)) if m_timer else None,
        "host_timer_samples": samples,
    }


def verify_host_timer_integrity(
    reported_cycles: int | None,
    micro_cnt: dict[str, Any],
    cycles_source: str = "mmio_timer",
    tolerance: int = 2,
    *,
    suite: str = "custom",
    require_host_telemetry: bool = False,
) -> str | None:
    """核验被测程序串口上报的周期数与主机 C++ 底座真实仿真拍数/MMIO 采样时间戳是否一致。

    返回 None 表示校验通过；返回非空字符串表示检测到计时异常或疑似篡改原因。
    """
    if reported_cycles is None:
        return None
    if reported_cycles <= 0:
        return f"[ANTI_CHEAT] 上报周期数非法 (cycles={reported_cycles} <= 0)"

    exec_cycles = micro_cnt.get("executed_cycles")
    if require_host_telemetry and exec_cycles is None:
        return "[ANTI_CHEAT] 缺失主机仿真底座真实总拍数遥测 (Executed cycles)"
    if exec_cycles is not None and reported_cycles > exec_cycles:
        return (
            f"[ANTI_CHEAT] 上报周期数 ({reported_cycles}) 超出主机真实仿真总拍数 ({exec_cycles})"
        )

    if cycles_source != "mmio_timer":
        return None

    t_reads = micro_cnt.get("host_timer_reads")
    t_span = micro_cnt.get("host_timer_span")
    t_samples = micro_cnt.get("host_timer_samples")
    if t_reads is None:
        if require_host_telemetry:
            return "[ANTI_CHEAT] 缺失主机仿真底座 MMIO 计时器遥测输出 (Host timer reads)"
        return None

    if t_reads < 2:
        return (
            f"[ANTI_CHEAT] 声明 mmio_timer 计时，但主机底座仅观测到 {t_reads} 次 TIMER_MTIME 读取"
            "（疑似顶层拦截 0x00030000 或伪造串口周期日志）"
        )

    if t_span is not None and reported_cycles > t_span + tolerance:
        return (
            f"[ANTI_CHEAT] 上报周期数 ({reported_cycles}) 超出主机计时器首末采样跨度 ({t_span})"
        )

    # 性能基准赛道 (CoreMark / Embench-IoT / riscv_benchmarks) 强制绑定首末总跨度与真实总执行拍数下界，
    # 彻底封死顶层 RTL 插入早期虚读对 (samples[1]-samples[0]) 或吞掉末次读取刷万倍虚假性能分的攻击
    if suite in PERF_SUITES:
        if t_reads > 8:
            return (
                f"[ANTI_CHEAT] 性能基准预期仅首尾读取 TIMER_MTIME，但主机观测到异常高频读取 ({t_reads} 次 > 8)"
            )
        if t_span is not None:
            span32 = t_span & 0xFFFFFFFF
            if abs(reported_cycles - t_span) > tolerance and abs(reported_cycles - span32) > tolerance:
                return (
                    f"[ANTI_CHEAT] 性能基准上报周期 ({reported_cycles}) 与主机计时器首末总跨度 ({t_span}) 不一致"
                    "（疑似注入中间虚读截断计时窗口）"
                )
        if (
            exec_cycles is not None
            and (exec_cycles - reported_cycles) > 200000
            and reported_cycles * 10 < exec_cycles
        ):
            return (
                f"[ANTI_CHEAT] 性能基准上报周期 ({reported_cycles}) 占主机真实执行总拍数 ({exec_cycles}) 比例异常偏低"
                "（疑似顶层拦截末次 TIMER_MTIME 读取或将核心计算移出计时窗口）"
            )

    if t_samples and len(t_samples) >= 2:
        matched = False
        n = len(t_samples)
        for i in range(n):
            for j in range(i + 1, n):
                delta64 = t_samples[j] - t_samples[i]
                delta32 = delta64 & 0xFFFFFFFF
                if abs(reported_cycles - delta64) <= tolerance or abs(reported_cycles - delta32) <= tolerance:
                    matched = True
                    break
            if matched:
                break
        if not matched and t_span is not None and t_reads > len(t_samples):
            span32 = t_span & 0xFFFFFFFF
            if abs(reported_cycles - t_span) <= tolerance or abs(reported_cycles - span32) <= tolerance:
                matched = True
        if not matched:
            return (
                f"[ANTI_CHEAT] 串口上报周期 ({reported_cycles}) 与主机底座记录的任意两次 MMIO 计时采样差值"
                f"（首末跨度={t_span}）均不匹配，疑似软件层缩放或篡改 timer_read()"
            )
    elif t_span is not None and t_reads == 2 and abs(reported_cycles - t_span) > tolerance:
        return (
            f"[ANTI_CHEAT] 串口上报周期 ({reported_cycles}) 与主机底座两次 MMIO 采样真实跨度 ({t_span}) 不一致"
        )

    return None


def load_validator(schema_path: Path) -> Draft202012Validator:
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def load_core_config(
    core_name: str,
    core_yaml_override: Path | None = None,
    core_isa_override: str | None = None,
) -> CoreConfig:
    yaml_path = core_yaml_override if core_yaml_override else (CORES_DIR / core_name / "core.yaml")
    if not yaml_path.is_file():
        raise FileNotFoundError(f"未找到处理器核配置文件: {yaml_path}")

    try:
        doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ValueError(f"core.yaml 解析失败 ({yaml_path}): {exc}") from exc
    validator = load_validator(CORE_SCHEMA_PATH)
    errs = sorted(validator.iter_errors(doc), key=lambda e: list(e.path))
    if errs:
        details = "; ".join(f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errs)
        raise ValueError(f"core.yaml 校验失败 ({yaml_path}): {details}")

    isa_doc = doc["isa"]
    xlen = int(isa_doc.get("xlen", 32))
    exts = (
        {x.strip() for x in core_isa_override.split(",") if x.strip()}
        if core_isa_override
        else set(isa_doc["extensions"])
    )
    priv_modes = list(isa_doc.get("priv_modes", []))
    isa_base = derive_isa_base(xlen, exts)
    isa_profile = derive_isa_profile(xlen, exts, priv_modes)
    isa_track = isa_doc.get("track") or isa_profile
    standard_isa_class = derive_standard_isa_class(xlen, exts)
    sim = doc["sim"]
    log_file_val = str(sim["log_file"])
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", log_file_val) or ".." in log_file_val:
        raise ValueError(f"core.yaml sim.log_file 包含非法路径字符 ({yaml_path}): {log_file_val!r}")
    run_script = (REPO_ROOT / sim["run_script"]).resolve()
    if not run_script.is_file():
        raise FileNotFoundError(f"core.yaml 声明的仿真脚本不存在: {run_script}")
    mmap_doc = dict(doc.get("memory_map", {}))
    bad_mmap = [
        f"{k}=0x{mmap_doc.get(k):08x} (期望 0x{exp:08x})"
        if isinstance(mmap_doc.get(k), int)
        else f"{k}={mmap_doc.get(k)!r} (期望 0x{exp:08x})"
        for k, exp in STANDARD_MEMORY_MAP.items()
        if mmap_doc.get(k) != exp
    ]
    if bad_mmap:
        raise ValueError(
            f"core.yaml memory_map 偏离平台统一标准地址映射 ({yaml_path}): " + "; ".join(bad_mmap)
        )
    metrics_cfg = doc.get("metrics_support") or {}
    microarch_cfg = doc.get("microarch") or {}

    return CoreConfig(
        name=doc["name"],
        display_name=doc.get("display_name", doc["name"]),
        description=doc["description"],
        yaml_path=yaml_path,
        xlen=xlen,
        default_march=isa_doc["default_march"],
        isa_extensions=exts,
        priv_modes=priv_modes,
        isa_base=isa_base,
        isa_profile=isa_profile,
        isa_track=isa_track,
        standard_isa_class=standard_isa_class,
        architecture=microarch_cfg.get("architecture", "-"),
        language=microarch_cfg.get("language", "-"),
        bus_protocol=str(microarch_cfg.get("bus_protocol", "")),
        backend=sim["backend"],
        run_script=run_script,
        log_file=sim["log_file"],
        timeout_re=re.compile(sim["timeout_regex"]),
        cycle_scale=float(sim.get("cycle_scale", 1.0)),
        env=dict(sim.get("env", {})),
        memory_map=dict(doc.get("memory_map", {})),
        ppa=dict(doc.get("ppa", {})),
        cache_info=derive_cache_info(microarch_cfg),
        cycles_source=str(metrics_cfg.get("cycles_source", "mmio_timer")),
        instret_source=str(metrics_cfg.get("instret_source", "none")),
        provenance=dict(doc.get("provenance") or {}),
        role=str(doc.get("role", "standard")),
    )


def resolve_suite_path(suite_ref: str) -> Path:
    """支持传入完整/相对路径或 platform/suites/ 下的短名（如 smoke / perf）。"""
    cand = Path(suite_ref)
    if cand.is_file():
        return cand.resolve()
    repo_cand = REPO_ROOT / suite_ref
    if repo_cand.is_file():
        return repo_cand.resolve()
    short_stem = suite_ref[:-5] if suite_ref.endswith(".yaml") else suite_ref
    if "/" not in short_stem and "\\" not in short_stem and ".." not in short_stem:
        built_in = (SUITES_DIR / f"{short_stem}.yaml").resolve()
        if built_in.is_relative_to(SUITES_DIR.resolve()) and built_in.is_file():
            return built_in
    raise FileNotFoundError(
        f"未找到测试组合文件: {suite_ref}（亦未在 {safe_rel(SUITES_DIR)}/ 下找到 {short_stem}.yaml）"
    )


def load_suite_config(suite_ref: str) -> SuiteConfig:
    """加载并用 suite.schema.json 严格校验声明式测试组合文件。"""
    yaml_path = resolve_suite_path(suite_ref)
    try:
        doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ValueError(f"suite.yaml 解析失败 ({yaml_path}): {exc}") from exc
    validator = load_validator(SUITE_SCHEMA_PATH)
    errs = sorted(validator.iter_errors(doc), key=lambda e: list(e.path))
    if errs:
        details = "; ".join(f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errs)
        raise ValueError(f"suite.yaml 校验失败 ({yaml_path}): {details}")

    sel = doc["selection"]
    inc_tests = list(sel.get("include_tests") or [])
    exc_tests = list(sel.get("exclude_tests") or [])
    overlap = sorted(set(inc_tests) & set(exc_tests))
    if overlap:
        raise ValueError(f"suite.yaml 逻辑冲突 ({yaml_path}): include_tests 与 exclude_tests 重叠 {overlap}")

    flt = sel.get("filter_regex")
    if flt:
        try:
            re.compile(flt)
        except re.error as exc:
            raise ValueError(f"suite.yaml 非法 filter_regex ({yaml_path}): {exc}") from exc

    exp = doc.get("expect") or {}
    min_t = exp.get("min_tests")
    max_t = exp.get("max_tests")
    if min_t is not None and max_t is not None and min_t > max_t:
        raise ValueError(f"suite.yaml 断言冲突 ({yaml_path}): min_tests ({min_t}) > max_tests ({max_t})")

    defaults = doc.get("defaults") or {}
    return SuiteConfig(
        name=doc["name"],
        display_name=doc["display_name"],
        category=doc["category"],
        description=doc["description"],
        yaml_path=yaml_path,
        include_suites=list(sel.get("include_suites") or []),
        include_tests=inc_tests,
        exclude_tests=exc_tests,
        isa_subset=list(sel.get("isa_subset") or []),
        filter_regex=flt,
        exact_tests=exp.get("exact_tests"),
        min_tests=min_t,
        max_tests=max_t,
        timeout_s=defaults.get("timeout_s"),
        estimated_wall_s=defaults.get("estimated_wall_s"),
        gate_role=defaults.get("gate_role", "none"),
        dimensions=list(doc.get("dimensions") or []),
    )


def apply_suite_selection(
    all_tasks: list[tuple[Path, dict]],
    suite_cfg: SuiteConfig,
) -> list[tuple[Path, dict]]:
    """按 SuiteConfig 规则从全仓已校验测试中筛选目标子集并核验引用与数量断言。"""
    known_names = {doc["name"] for _, doc in all_tasks}
    for label, names in (("include_tests", suite_cfg.include_tests), ("exclude_tests", suite_cfg.exclude_tests)):
        missing = sorted(n for n in names if n not in known_names)
        if missing:
            raise ValueError(
                f"测试组合 {suite_cfg.name} ({safe_rel(suite_cfg.yaml_path)}) 的 {label} 引用了未知测试: {missing}"
            )

    inc_suites = set(suite_cfg.include_suites)
    inc_tests = set(suite_cfg.include_tests)
    exc_tests = set(suite_cfg.exclude_tests)
    isa_subset = set(suite_cfg.isa_subset)
    rx = re.compile(suite_cfg.filter_regex) if suite_cfg.filter_regex else None

    selected: list[tuple[Path, dict]] = []
    for yp, doc in all_tasks:
        tname = doc["name"]
        tsuite = doc["suite"]
        if inc_suites or inc_tests:
            if (tsuite not in inc_suites) and (tname not in inc_tests):
                continue
        if tname in exc_tests:
            continue
        if isa_subset:
            reqs = set(doc.get("isa", {}).get("requires") or [])
            if not reqs.issubset(isa_subset):
                continue
        if rx is not None:
            rel = safe_rel(yp.parent)
            if not (rx.search(tname) or rx.search(rel)):
                continue
        selected.append((yp, doc))

    cnt = len(selected)
    if suite_cfg.exact_tests is not None and cnt != suite_cfg.exact_tests:
        raise ValueError(
            f"测试组合 {suite_cfg.name} 断言失败：expect.exact_tests={suite_cfg.exact_tests}，实际选中 {cnt} 项"
        )
    if suite_cfg.min_tests is not None and cnt < suite_cfg.min_tests:
        raise ValueError(
            f"测试组合 {suite_cfg.name} 断言失败：expect.min_tests={suite_cfg.min_tests}，实际选中 {cnt} 项"
        )
    if suite_cfg.max_tests is not None and cnt > suite_cfg.max_tests:
        raise ValueError(
            f"测试组合 {suite_cfg.name} 断言失败：expect.max_tests={suite_cfg.max_tests}，实际选中 {cnt} 项"
        )
    selected.sort(key=lambda item: (SUITE_ORDER.get(item[1]["suite"], 99), item[1]["name"]))
    return selected


def discover_yamls(bench_root: Path) -> list[Path]:
    return sorted(bench_root.rglob("test.yaml"))


def parse_size_file(size_path: Path) -> tuple[int | None, int | None, int | None]:
    if size_path.is_symlink() or not size_path.is_file():
        return None, None, None
    lines = [ln.strip() for ln in size_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None, None, None
    parts = lines[1].split()
    if len(parts) < 3:
        return None, None, None
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None, None, None


def _resolve_within_dir(base_dir: Path, rel_str: str) -> Path | None:
    """将相对路径安全解析至 base_dir 内部，防止路径穿越或绝对路径逃逸。"""
    base_res = base_dir.resolve()
    target = (base_res / rel_str).resolve()
    if not target.is_relative_to(base_res):
        return None
    return target


def _parse_hex_input_file(hex_path: Path) -> bytes:
    """将十六进制输入文本（每行 32-bit 十六进制字或空格分隔十六进制字节，支持 # 注释）转为小端原始字节。"""
    out = bytearray()
    for lineno, raw in enumerate(hex_path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        for tok in line.split():
            clean = tok[2:] if tok.lower().startswith("0x") else tok
            try:
                val = int(clean, 16)
            except ValueError as exc:
                raise ValueError(f"{hex_path.name}:{lineno} 非法 hex 项 '{tok}'") from exc
            if len(clean) <= 2:
                out.append(val & 0xFF)
            elif len(clean) <= 8:
                out.extend(val.to_bytes(4, "little"))
            else:
                raise ValueError(f"{hex_path.name}:{lineno} hex 项超出 32-bit 宽度 '{tok}'")
    return bytes(out)


def _parse_signature_lines(sig_path: Path) -> list[str]:
    words: list[str] = []
    for lineno, raw in enumerate(sig_path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            val = int(line, 16)
        except ValueError as exc:
            raise ValueError(f"{sig_path.name}:{lineno} invalid hex '{line}'") from exc
        if val < 0 or val > 0xFFFFFFFF:
            raise ValueError(f"{sig_path.name}:{lineno} out of 32-bit range '{line}'")
        words.append(f"{val:08x}")
    return words


def evaluate_memory_check(
    doc: dict,
    test_dir: Path,
    dump_path: Path,
    write_actual_sig: bool = True,
) -> tuple[str, str]:
    """执行 memory_compare（逐字节比对）或 signature（RISCOF 32-bit 十六进制行比对）。"""
    chk = doc["check"]
    mode = chk["mode"]
    base_addr = int(chk.get("dump_addr", 0))
    expected_dump_len = int(chk.get("dump_length", 0))
    if dump_path.is_symlink():
        return ST_FAIL_SIM, f"blocked symlink memory dump: {dump_path.name}"
    if not dump_path.is_file():
        return ST_FAIL_SIM, f"missing memory dump: {dump_path.name}"
    got_bytes = dump_path.read_bytes()
    if expected_dump_len > 0 and len(got_bytes) != expected_dump_len:
        return ST_FAIL_WRONG, f"dump len mismatch: got={len(got_bytes)}B expected={expected_dump_len}B"

    if mode == "memory_compare":
        exp_path = _resolve_within_dir(test_dir, chk["expected_file"])
        if exp_path is None or not exp_path.is_file():
            return ST_FAIL_SIM, f"missing or invalid expected_file: {chk['expected_file']}"
        exp_bytes = exp_path.read_bytes()
        if len(got_bytes) != len(exp_bytes):
            return ST_FAIL_WRONG, f"mem len mismatch: got={len(got_bytes)}B exp={len(exp_bytes)}B"
        for off, (gb, eb) in enumerate(zip(got_bytes, exp_bytes)):
            if gb != eb:
                return ST_FAIL_WRONG, f"mem mismatch @0x{base_addr + off:08x} (off={off}): got=0x{gb:02x} exp=0x{eb:02x}"
        return ST_PASS, ""

    if mode == "signature":
        ref_path = _resolve_within_dir(test_dir, chk["signature_ref"])
        if ref_path is None or not ref_path.is_file():
            return ST_FAIL_SIM, f"missing or invalid signature_ref: {chk['signature_ref']}"
        if len(got_bytes) % 4 != 0:
            return ST_FAIL_WRONG, f"sig dump not 4-byte aligned: {len(got_bytes)}B"
        got_words = [
            f"{int.from_bytes(got_bytes[i : i + 4], 'little'):08x}"
            for i in range(0, len(got_bytes), 4)
        ]
        if write_actual_sig:
            actual_sig_path = dump_path.parent / "actual.sig"
            actual_sig_path.write_text("\n".join(got_words) + "\n", encoding="utf-8", newline="\n")
        try:
            exp_words = _parse_signature_lines(ref_path)
        except ValueError as exc:
            return ST_FAIL_SIM, f"invalid signature_ref: {exc}"
        if len(got_words) != len(exp_words):
            return ST_FAIL_WRONG, f"sig lines mismatch: got={len(got_words)} exp={len(exp_words)}"
        for idx, (gw, ew) in enumerate(zip(got_words, exp_words)):
            if gw != ew:
                return ST_FAIL_WRONG, f"sig mismatch line {idx + 1} @0x{base_addr + idx * 4:08x}: got={gw} exp={ew}"
        return ST_PASS, ""

    return ST_FAIL_SIM, f"unsupported check mode: {mode}"


def parse_log_metrics(
    doc: dict,
    log_path: Path,
    test_dir: Path | None = None,
    dump_path: Path | None = None,
    write_actual_sig: bool = True,
) -> tuple[str, str, int | None, int | None, str | None]:
    """根据 test.yaml 的 check/metrics 规则解析日志与内存结果区，返回 (status, reason, cycles, instret, score)。"""
    cycles = None
    instret = None
    score = None
    flags = re.M
    text = ""
    if log_path.is_symlink():
        return ST_FAIL_SIM, "blocked symlink UART log", None, None, None
    if log_path.is_file():
        text = log_path.read_text(encoding="utf-8", errors="replace")
        metrics = doc.get("metrics", {})
        if metrics.get("cycles_regex"):
            m = re.search(metrics["cycles_regex"], text, flags)
            if m:
                cycles = int(m.group(1), 16)
        if metrics.get("instret_regex"):
            m = re.search(metrics["instret_regex"], text, flags)
            if m:
                instret = int(m.group(1), 16)
        if metrics.get("score_regex"):
            m = re.search(metrics["score_regex"], text, flags)
            if m:
                score = validate_score_value(m.group(1))

    chk = doc["check"]
    mode = chk.get("mode", "uart_regex")
    if mode in ("memory_compare", "signature"):
        if test_dir is None or dump_path is None:
            return ST_FAIL_SIM, "internal error: missing test_dir/dump_path", cycles, instret, score
        st, rsn = evaluate_memory_check(doc, test_dir, dump_path, write_actual_sig=write_actual_sig)
        return st, rsn, cycles, instret, score

    if not log_path.is_file():
        return ST_FAIL_SIM, "missing UART log", None, None, None

    fail_rx = chk.get("fail_regex")
    pass_rx = chk.get("pass_regex")
    if fail_rx and re.search(fail_rx, text, flags):
        m_fail = re.search(fail_rx, text, flags)
        snippet = m_fail.group(0).strip() if m_fail else "fail_regex matched"
        return ST_FAIL_WRONG, snippet, cycles, instret, score
    if pass_rx and re.search(pass_rx, text, flags):
        return ST_PASS, "", cycles, instret, score
    return ST_FAIL_SIM, "no pass/fail match in UART log", cycles, instret, score


def safe_rel(path: Path) -> str:
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def run_one(
    yaml_path: Path,
    doc: dict,
    core_cfg: CoreConfig,
    out_root: Path,
    default_timeout_s: float,
    no_run: bool,
    ibex_trace: bool,
    mem_latency: int | None = None,
    mem_stall_seed: int | None = None,
    mem_stall_max: int | None = None,
    opt_override: str | None = None,
    sandbox_cfg: SandboxConfig | None = None,
) -> TestResult:
    name = doc["name"]
    suite = doc["suite"]
    visibility = str(doc.get("visibility") or VIS_PUBLIC)
    benchmark_tier = str(doc.get("benchmark_tier") or TIER_SHORTENED)
    if benchmark_tier not in VALID_TIERS:
        benchmark_tier = TIER_SHORTENED
    is_hidden = visibility == VIS_HIDDEN
    test_dir = yaml_path.parent.resolve()
    rel_dir = f"<hidden>/{name}" if is_hidden else safe_rel(test_dir)
    out_root = out_root.resolve()

    def _make_res(status: str, reason: str = "", **kwargs) -> TestResult:
        final_reason = sanitize_hidden_reason(status, reason) if is_hidden else reason
        return TestResult(
            name=name,
            suite=suite,
            rel_dir=rel_dir,
            status=status,
            reason=final_reason,
            visibility=visibility,
            benchmark_tier=benchmark_tier,
            **kwargs,
        )

    chk_cfg = doc.get("check", {})
    raw_dump_name: str | None = None
    if chk_cfg.get("mode") in ("memory_compare", "signature"):
        raw_dump_name = str(chk_cfg.get("dump_file") or "mem_dump.bin")
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", raw_dump_name):
            return _make_res(ST_FAIL_COMPILE, f"invalid dump_file name: {raw_dump_name}")

    # 1) ISA 兼容性检查 -> SKIP_INCOMPATIBLE
    requires = set(doc["isa"].get("requires", []))
    missing = sorted(requires - core_cfg.isa_extensions)
    if missing:
        return _make_res(ST_SKIP, f"missing ISA: {','.join(missing)}")

    t0 = time.monotonic()

    # 防作弊隔离：隐藏测试（not no_run）全程在独立临时目录编译与仿真，结束后自动彻底销毁
    # .elf/.dis/.bin/.hex/.log/sim_stdout/mem_dump/临时输入副本，严禁在 build/<core>/<name>/ 落盘残留。
    with contextlib.ExitStack() as stack:
        if is_hidden and not no_run:
            tmp_dir_parent = (
                sandbox_temp_base_dir(resolve_effective_docker_bin(sandbox_cfg.docker_bin), REPO_ROOT)
                if (sandbox_cfg is not None and sandbox_cfg.mode == "docker")
                else None
            )
            work_out_root = Path(
                stack.enter_context(tempfile.TemporaryDirectory(prefix=f".hidden_{name}_", dir=tmp_dir_parent))
            ).resolve()
        else:
            work_out_root = out_root
        out_dir = work_out_root / name
        run_dir = out_dir / "run"
        log_path = run_dir / core_cfg.log_file
        sim_stdout_path = run_dir / "sim_stdout.txt"
        size_path = out_dir / f"{name}.size.txt"
        elf_path = out_dir / f"{name}.elf"
        dump_path: Path | None = (run_dir / raw_dump_name).resolve() if raw_dump_name is not None else None

        # 2) 构建 + 仿真（除非指定 --no-run 复用已有产物）
        if not no_run:
            use_docker_sandbox = sandbox_cfg is not None and sandbox_cfg.mode == "docker"
            if os.name == "nt" and not use_docker_sandbox:
                return _make_res(ST_FAIL_SIM, "请在 WSL/Linux 环境执行仿真（或使用 --sandbox docker / --no-run 复用已有日志）")
            try:
                safe_core_env = validate_core_env(core_cfg.env)
            except ValueError as exc:
                wall = round(time.monotonic() - t0, 2)
                return _make_res(ST_FAIL_SIM, str(exc)[:140], wall_s=wall)
            env = os.environ.copy()
            for stale_key in (
                "LOAD_DATA", "DUMP_MEM", "EXTRA_CFLAGS", "CM_ITERS", "EMBENCH_GSF",
                "WAVE", "WAVE_FILE", "MEM_LATENCY", "MEM_STALL_SEED", "MEM_STALL_MAX",
            ):
                env.pop(stale_key, None)
            for ek, ev in safe_core_env.items():
                env[ek] = ev
            env["OUT_ROOT"] = str(work_out_root)
            env["CORE_NAME"] = core_cfg.name
            env["CORE_LOG_FILE"] = core_cfg.log_file
            env["ARCH"] = resolve_effective_march(doc["isa"]["march"], core_cfg)
            # 仅在性能极限榜 (--board extreme --opt-override) 下允许覆盖 C 程序编译优化级别；汇编单测保持原配置
            eff_opt = doc["build"]["opt"]
            if opt_override and doc["suite"] == "bench":
                eff_opt = opt_override
            env["OPT"] = eff_opt
            env["IBEX_TRACE"] = "1" if ibex_trace else "0"
            extra_list: list[str] = list(doc["build"].get("extra_cflags") or [])
            has_csr_instret = (
                ("Zicsr" in core_cfg.isa_extensions or "Zicntr" in core_cfg.isa_extensions)
                and core_cfg.instret_source != "none"
            )
            if not has_csr_instret:
                extra_list.append("-DBENCH_NO_CSR")
            elif core_cfg.instret_source == "minstret" and "-DBENCH_CSR_MINSTRET" not in extra_list:
                extra_list.append("-DBENCH_CSR_MINSTRET")
            if extra_list:
                env["EXTRA_CFLAGS"] = " ".join(extra_list)
            defines = doc["build"].get("defines", {})
            if "ITERATIONS" in defines:
                env["CM_ITERS"] = str(defines["ITERATIONS"])
            if "GLOBAL_SCALE_FACTOR" in defines:
                env["EMBENCH_GSF"] = str(defines["GLOBAL_SCALE_FACTOR"])
            inputs_cfg = doc.get("inputs") or []
            if inputs_cfg:
                load_items: list[str] = []
                for idx, item in enumerate(inputs_cfg):
                    inp_path = _resolve_within_dir(test_dir, item["file"])
                    if inp_path is None or not inp_path.is_file():
                        return _make_res(ST_FAIL_COMPILE, f"invalid or missing input file: {item['file']}")
                    fmt = str(item.get("format", "binary")).lower()
                    if fmt == "hex":
                        try:
                            hex_bytes = _parse_hex_input_file(inp_path)
                        except ValueError as exc:
                            return _make_res(ST_FAIL_COMPILE, f"invalid hex input: {exc}")
                        run_dir.mkdir(parents=True, exist_ok=True)
                        tmp_bin = run_dir / f".input_{idx}.bin"
                        tmp_bin.write_bytes(hex_bytes)
                        effective_inp = tmp_bin.resolve()
                    else:
                        effective_inp = inp_path
                    load_items.append(f"{effective_inp}@0x{int(item['addr']):08x}")
                env["LOAD_DATA"] = ";".join(load_items)
            if dump_path is not None:
                dump_path.unlink(missing_ok=True)
                (run_dir / "actual.sig").unlink(missing_ok=True)
                d_addr = int(chk_cfg["dump_addr"])
                d_len = int(chk_cfg["dump_length"])
                env["DUMP_MEM"] = f"0x{d_addr:08x}:{d_len}:{dump_path}"

            mem_cfg = doc.get("memory") or {}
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
            if eff_latency > 0:
                env["MEM_LATENCY"] = str(eff_latency)
            if eff_stall_seed > 0:
                env["MEM_STALL_SEED"] = str(eff_stall_seed)
            if eff_stall_max is not None:
                env["MEM_STALL_MAX"] = str(eff_stall_max)

            wait_scale = 1.0 + eff_latency + ((eff_stall_max if eff_stall_max is not None else 3) * 0.75 if eff_stall_seed > 0 else 0.0)
            scaled_cycles = max(1, int(round(doc["run"]["max_cycles"] * core_cfg.cycle_scale * wait_scale)))
            timeout_s = float(doc["run"].get("timeout_s", default_timeout_s))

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
                        work_out_root=work_out_root,
                        core_name=core_cfg.name,
                        core_env=core_cfg.env,
                        exec_env=env,
                        timeout_s=timeout_s,
                    )
                except (FileNotFoundError, ValueError) as exc:
                    wall = round(time.monotonic() - t0, 2)
                    return _make_res(ST_FAIL_SIM, str(exc)[:140], wall_s=wall)

                if sres.timed_out:
                    wall = round(time.monotonic() - t0, 2)
                    return _make_res(ST_TIMEOUT, f"wall-clock timeout > {timeout_s:.1f}s (sandbox)", wall_s=wall)
                if sres.violation_kind:
                    wall = round(time.monotonic() - t0, 2)
                    text_b, data_b, bss_b = parse_size_file(size_path)
                    return _make_res(
                        ST_FAIL_SIM,
                        (sres.violation_reason or sres.violation_kind)[:140],
                        text_bytes=text_b,
                        data_bytes=data_b,
                        bss_bytes=bss_b,
                        wall_s=wall,
                    )
                proc_rc = sres.returncode
                proc_stdout = sres.stdout
                proc_stderr = sres.stderr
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
                    wall = round(time.monotonic() - t0, 2)
                    return _make_res(ST_TIMEOUT, f"wall-clock timeout > {timeout_s:.1f}s", wall_s=wall)
                proc_rc = proc.returncode
                proc_stdout = proc.stdout
                proc_stderr = proc.stderr

            if proc_rc != 0:
                wall = round(time.monotonic() - t0, 2)
                text_b, data_b, bss_b = parse_size_file(size_path)
                if not sim_stdout_path.is_symlink() and sim_stdout_path.is_file():
                    sim_out = sim_stdout_path.read_text(encoding="utf-8", errors="replace")
                    m_to = core_cfg.timeout_re.search(sim_out)
                    if m_to:
                        return _make_res(
                            ST_TIMEOUT,
                            m_to.group(0),
                            text_bytes=text_b,
                            data_bytes=data_b,
                            bss_bytes=bss_b,
                            wall_s=wall,
                        )
                err_lines = [ln.strip() for ln in (proc_stderr or proc_stdout or "").splitlines() if ln.strip()]
                err_key = next((ln for ln in err_lines if "error:" in ln.lower() or "[error]" in ln.lower()), "")
                msg = (err_key or (err_lines[-1] if err_lines else f"exit={proc_rc}"))[:100]
                if not elf_path.is_file():
                    return _make_res(ST_FAIL_COMPILE, msg, wall_s=wall)
                return _make_res(
                    ST_FAIL_SIM,
                    msg,
                    text_bytes=text_b,
                    data_bytes=data_b,
                    bss_bytes=bss_b,
                    wall_s=wall,
                )

        wall = round(time.monotonic() - t0, 2)
        text_b, data_b, bss_b = parse_size_file(size_path)

        # 3) 检查仿真周期上限超时（sim_stdout.txt 匹配 core.yaml 声明的 timeout_regex）并提取总线/微架构计数器
        if sim_stdout_path.is_symlink() or elf_path.is_symlink():
            return _make_res(ST_FAIL_SIM, "blocked symlink artifact in simulation output", wall_s=wall)
        sim_out = ""
        if sim_stdout_path.is_file():
            sim_out = sim_stdout_path.read_text(encoding="utf-8", errors="replace")
            m_to = core_cfg.timeout_re.search(sim_out)
            if m_to:
                micro_cnt = parse_sim_microarch_counters(sim_out)
                return _make_res(
                    ST_TIMEOUT,
                    m_to.group(0),
                    text_bytes=text_b,
                    data_bytes=data_b,
                    bss_bytes=bss_b,
                    wall_s=wall,
                    bus_wait_cycles=micro_cnt["bus_wait_cycles"],
                    stall_cycles=micro_cnt["stall_cycles"],
                    flush_events=micro_cnt["flush_events"],
                )
        micro_cnt = parse_sim_microarch_counters(sim_out) if sim_out else {
            "bus_wait_cycles": None,
            "stall_cycles": None,
            "flush_events": None,
        }

        host_telemetry = parse_host_timer_telemetry(sim_out) if sim_out else {
            "executed_cycles": None,
            "host_timer_reads": None,
            "host_timer_span": None,
            "host_timer_samples": None,
        }

        # 4) 解析串口日志 / 内存结果区 / 签名与性能指标（隐藏用例关闭 actual.sig 落盘并对失败原因强脱敏）
        status, reason, cycles, instret, score = parse_log_metrics(
            doc, log_path, test_dir=test_dir, dump_path=dump_path, write_actual_sig=(not no_run and not is_hidden)
        )
        if status == ST_PASS and cycles is not None:
            must_have_telemetry = (not no_run) and (
                core_cfg.run_script.name in ("run_axi4_core.sh", "run_picorv32.sh")
            )
            timer_err = verify_host_timer_integrity(
                cycles,
                host_telemetry,
                cycles_source=core_cfg.cycles_source,
                suite=suite,
                require_host_telemetry=must_have_telemetry,
            )
            if timer_err:
                status = ST_FAIL_SIM
                reason = sanitize_hidden_reason(status, timer_err) if is_hidden else timer_err
                cycles = None
                score = None
        cpi = round(cycles / instret, 3) if (cycles is not None and instret and instret > 0) else None
        time_100mhz_us = round(cycles / 100.0, 2) if cycles is not None else None

        return _make_res(
            status,
            reason,
            cycles=cycles,
            instret=instret,
            cpi=cpi,
            time_100mhz_us=time_100mhz_us,
            text_bytes=text_b,
            data_bytes=data_b,
            bss_bytes=bss_b,
            score=score,
            wall_s=wall,
            bus_wait_cycles=micro_cnt["bus_wait_cycles"],
            stall_cycles=micro_cnt["stall_cycles"],
            flush_events=micro_cnt["flush_events"],
        )


def evaluate_certification(
    results: list[TestResult],
    gate_info: dict | None = None,
) -> dict:
    """按「功能合规认证 vs 性能评测打分分离」原则计算单核认证资格与分层统计。"""
    func_res = [r for r in results if r.suite in FUNC_SUITES]
    perf_res = [r for r in results if r.suite in PERF_SUITES]

    func_pass = sum(1 for r in func_res if r.status == ST_PASS)
    func_skip = sum(1 for r in func_res if r.status == ST_SKIP)
    func_failed = [r.name for r in func_res if r.status in FAIL_STATES]

    perf_pass = sum(1 for r in perf_res if r.status == ST_PASS)
    perf_skip = sum(1 for r in perf_res if r.status == ST_SKIP)
    perf_gated = sum(1 for r in perf_res if r.status == ST_SKIP_GATED)
    perf_failed = [r.name for r in perf_res if r.status in FAIL_STATES]

    all_failed = [r.name for r in results if r.status in FAIL_STATES]

    func_compat_denom = len(func_res) - func_skip
    func_compat_pct = round(100.0 * func_pass / func_compat_denom, 1) if func_compat_denom > 0 else None

    if func_failed or all_failed:
        status = CERT_DISQUALIFIED
    elif func_compat_denom == 0:
        status = CERT_UNVERIFIED
    else:
        status = CERT_CERTIFIED

    return {
        "status": status,
        "eligible_for_rank": status != CERT_DISQUALIFIED,
        "func_total": len(func_res),
        "func_pass": func_pass,
        "func_skip": func_skip,
        "func_fail": len(func_failed),
        "func_compat_rate_pct": func_compat_pct,
        "perf_total": len(perf_res),
        "perf_pass": perf_pass,
        "perf_skip": perf_skip,
        "perf_gated": perf_gated,
        "perf_fail": len(perf_failed),
        "failed_func_tests": func_failed,
        "failed_perf_tests": perf_failed,
        "gate_enabled": bool(gate_info and gate_info.get("enabled")),
        "gate_blocked": bool(gate_info and gate_info.get("blocked")),
    }


def format_markdown_table(
    results: list[TestResult],
    core_cfg: CoreConfig,
    suite_cfg: SuiteConfig | None = None,
    gate_info: dict | None = None,
    rerun_summary: dict | None = None,
    sandbox_cfg: SandboxConfig | None = None,
) -> str:
    alias_map = build_hidden_alias_map([(r.name, r.suite, r.visibility) for r in results])
    results = sanitize_results_for_output(results, alias_map=alias_map)
    gate_info = _sanitize_gate_info(gate_info, alias_map)
    counts = {st: 0 for st in ALL_STATES}
    gated_cnt = 0
    for r in results:
        if r.status == ST_SKIP_GATED:
            gated_cnt += 1
        else:
            counts[r.status] = counts.get(r.status, 0) + 1
    isa_str = ",".join(sorted(core_cfg.isa_extensions))
    cert = evaluate_certification(results, gate_info=gate_info)
    cert_zh = {
        CERT_CERTIFIED: "✅ CERTIFIED（功能合规认证通过）",
        CERT_DISQUALIFIED: f"⚠️ DISQUALIFIED（未过功能合规门禁：{', '.join(cert['failed_func_tests'] or cert['failed_perf_tests'])}）",
        CERT_UNVERIFIED: "ℹ️ UNVERIFIED（未含功能合规组，仅性能参考）",
    }[cert["status"]]

    lines = [
        f"# RISC-V 评测汇总表（DUT: `{core_cfg.display_name}` / ISA Profile: `{core_cfg.isa_profile}`）",
        "",
        f"- 生成时间：`{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`",
        f"- ISA 赛道：`{core_cfg.isa_track}`（基础架构 `{core_cfg.isa_base}` · 扩展 `{isa_str}`）",
        f"- 微架构：`{core_cfg.architecture}` | 后端：`{core_cfg.backend}` | 配置文件：`{safe_rel(core_cfg.yaml_path)}`",
        f"- 合规认证状态：**{cert_zh}**"
        + (f"（`--gate-func` 已拦停并跳过 {gated_cnt} 项性能基准）" if cert["gate_blocked"] else ""),
    ]
    if suite_cfg is not None:
        lines.append(
            f"- 测试组合：`{suite_cfg.name}`（{suite_cfg.display_name} · `category={suite_cfg.category}` · `{safe_rel(suite_cfg.yaml_path)}`）"
        )
    if sandbox_cfg is not None and sandbox_cfg.mode == "docker":
        lines.append(
            f"- 沙箱隔离：Docker（`{sandbox_cfg.image}` · `--network=none` · `--read-only` · "
            f"CPU=`{sandbox_cfg.cpus}` · MEM=`{sandbox_cfg.normalized_memory}` · "
            f"PIDs=`{sandbox_cfg.pids_limit}` · FSIZE=`{sandbox_cfg.fsize}` · DISK=`{sandbox_cfg.disk_mb}MB`）"
        )
    if rerun_summary is not None:
        lines.append(
            f"- 批量重跑合并：重跑 **{rerun_summary['rerun_count']}** 项，修复 **{len(rerun_summary['recovered_tests'])}** 项"
            + (f"（`{', '.join(rerun_summary['recovered_tests'])}`）" if rerun_summary["recovered_tests"] else "")
            + (f"，仍失败 `{', '.join(rerun_summary['remaining_failed_tests'])}`" if rerun_summary["remaining_failed_tests"] else "，剩余失败 0 项")
        )
    stat_bits = " | ".join(f"`{st}`={counts[st]}" for st in ALL_STATES)
    if gated_cnt:
        stat_bits += f" | `{ST_SKIP_GATED}`={gated_cnt}"
    vis_summary = compute_visibility_summary(results)
    if vis_summary["has_hidden"]:
        pub_s, hid_s = vis_summary["public"], vis_summary["hidden"]
        pub_pct = f"{pub_s['compat_pass_rate_pct']:.1f}%" if pub_s["compat_pass_rate_pct"] is not None else "-"
        hid_pct = f"{hid_s['compat_pass_rate_pct']:.1f}%" if hid_s["compat_pass_rate_pct"] is not None else "-"
        lines.append(
            f"- 公开 / 隐藏分项：公开集 `{pub_s['pass']}/{pub_s['total']}` ({pub_pct}) | "
            f"🔒 隐藏集 `{hid_s['pass']}/{hid_s['total']}` ({hid_pct})（隐藏用例失败严格脱敏，不输出输入与期望值）"
        )
    tier_summary = compute_tier_summary(results)
    lines.append(
        f"- 评测档位：**{tier_summary['label_zh']}**（`shortened_sim`={tier_summary['shortened_sim_count']} · `formal_hardware`={tier_summary['formal_hardware_count']}）"
    )
    lines.extend([
        f"- 6 态统计：总计 **{len(results)}** | {stat_bits}",
        "",
        "| 程序名 | 层级 | 状态 | 周期 (`CYCLES`) | 退休指令 | CPI | 100MHz 耗时 (us) | `.text` (B) | 得分 | 备注 |",
        "| :--- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ])
    for r in results:
        r = sanitize_result_for_output(r)
        cyc = f"{r.cycles:,}" if r.cycles is not None else "-"
        ins = f"{r.instret:,}" if r.instret is not None else "-"
        cpi = f"{r.cpi:.3f}" if r.cpi is not None else "-"
        tus = f"{r.time_100mhz_us:,.2f}" if r.time_100mhz_us is not None else "-"
        txt = f"{r.text_bytes:,}" if r.text_bytes is not None else "-"
        scr = r.score or "-"
        rsn = r.reason or "-"
        name_cell = f"`{r.name}` 🔒" if r.visibility == VIS_HIDDEN else f"`{r.name}`"
        lines.append(
            f"| {name_cell} | `{r.suite}` | **{r.status}** | {cyc} | {ins} | {cpi} | {tus} | {txt} | {scr} | {rsn} |"
        )
    lines.append("")
    return "\n".join(lines)


def print_terminal_summary(
    core_cfg: CoreConfig,
    results: list[TestResult],
    total_wall_s: float,
    gate_info: dict | None = None,
) -> None:
    alias_map = build_hidden_alias_map([(r.name, r.suite, r.visibility) for r in results])
    results = sanitize_results_for_output(results, alias_map=alias_map)
    gate_info = _sanitize_gate_info(gate_info, alias_map)
    isa_str = ",".join(sorted(core_cfg.isa_extensions))
    cert = evaluate_certification(results, gate_info=gate_info)
    print(
        f"\n=== DUT: {core_cfg.display_name} ({core_cfg.name} | Profile={core_cfg.isa_profile} | "
        f"Track={core_cfg.isa_track} | ISA={isa_str} | Cert={cert['status']}) ==="
    )
    hdr = f"{'Name':<18} {'Suite':<7} {'Status':<18} {'Cycles':>10} {'Instret':>10} {'CPI':>7} {'100MHz(us)':>11} {'Text(B)':>8} {'Score':>7}  Reason"
    print(hdr)
    print("-" * len(hdr))
    for r in results:
        cyc = f"{r.cycles}" if r.cycles is not None else "-"
        ins = f"{r.instret}" if r.instret is not None else "-"
        cpi = f"{r.cpi:.3f}" if r.cpi is not None else "-"
        tus = f"{r.time_100mhz_us:.2f}" if r.time_100mhz_us is not None else "-"
        txt = f"{r.text_bytes}" if r.text_bytes is not None else "-"
        scr = r.score or "-"
        disp_name = f"{r.name}[H]" if r.visibility == VIS_HIDDEN else r.name
        print(f"{disp_name:<18} {r.suite:<7} {r.status:<18} {cyc:>10} {ins:>10} {cpi:>7} {tus:>11} {txt:>8} {scr:>7}  {r.reason}")
    print("-" * len(hdr))
    counts = {st: sum(1 for r in results if r.status == st) for st in ALL_STATES}
    gated_cnt = sum(1 for r in results if r.status == ST_SKIP_GATED)
    summary = "  ".join(f"{st}={counts[st]}" for st in ALL_STATES)
    if gated_cnt:
        summary += f"  {ST_SKIP_GATED}={gated_cnt}"
    print(f"TOTAL={len(results)}  WALL={total_wall_s:.2f}s  CERT={cert['status']}  |  {summary}")
    vis_summary = compute_visibility_summary(results)
    if vis_summary["has_hidden"]:
        pub_s, hid_s = vis_summary["public"], vis_summary["hidden"]
        pub_pct = f"{pub_s['compat_pass_rate_pct']:.1f}%" if pub_s["compat_pass_rate_pct"] is not None else "-"
        hid_pct = f"{hid_s['compat_pass_rate_pct']:.1f}%" if hid_s["compat_pass_rate_pct"] is not None else "-"
        print(
            f"VISIBILITY: PUBLIC={pub_s['pass']}/{pub_s['total']} ({pub_pct})  |  "
            f"HIDDEN={hid_s['pass']}/{hid_s['total']} ({hid_pct}) [anti-cheat redacted]"
        )


def write_outputs(
    results: list[TestResult],
    core_cfg: CoreConfig,
    total_wall_s: float,
    json_path: Path | None,
    csv_path: Path | None,
    md_path: Path | None,
    suite_cfg: SuiteConfig | None = None,
    gate_info: dict | None = None,
    rerun_summary: dict | None = None,
    sandbox_cfg: SandboxConfig | None = None,
) -> None:
    alias_map = build_hidden_alias_map([(r.name, r.suite, r.visibility) for r in results])
    results = sanitize_results_for_output(results, alias_map=alias_map)
    gate_info = _sanitize_gate_info(gate_info, alias_map)
    counts = {st: sum(1 for r in results if r.status == st) for st in ALL_STATES}
    gated_cnt = sum(1 for r in results if r.status == ST_SKIP_GATED)
    if gated_cnt:
        counts[ST_SKIP_GATED] = gated_cnt
    cert = evaluate_certification(results, gate_info=gate_info)
    vis_summary = compute_visibility_summary(results)
    if json_path:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "core": core_cfg.name,
            "display_name": core_cfg.display_name,
            "architecture": core_cfg.architecture,
            "core_yaml": safe_rel(core_cfg.yaml_path),
            "xlen": core_cfg.xlen,
            "default_march": core_cfg.default_march,
            "core_isa": sorted(core_cfg.isa_extensions),
            "priv_modes": core_cfg.priv_modes,
            "isa_base": core_cfg.isa_base,
            "isa_profile": core_cfg.isa_profile,
            "isa_track": core_cfg.isa_track,
            "isa_probe": load_isa_probe_summary(core_cfg.name),
            "suite_profile": suite_cfg.to_profile_dict(len(results)) if suite_cfg is not None else None,
            "certification": cert,
            "visibility_summary": vis_summary,
            "tier_summary": compute_tier_summary(results),
            "func_gate": gate_info,
            "rerun_summary": rerun_summary,
            "sandbox": sandbox_cfg.to_dict() if sandbox_cfg is not None else {"mode": "none"},
            "total_wall_s": round(total_wall_s, 2),
            "counts": counts,
            "results": [asdict(r) for r in results],
        }
        tmp_json = json_path.with_name(f".{json_path.name}.tmp.{os.getpid()}")
        tmp_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp_json, json_path)
    if csv_path:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        fields = list(asdict(results[0]).keys()) if results else list(TestResult.__dataclass_fields__.keys())
        with csv_path.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in results:
                w.writerow(asdict(r))
    if md_path:
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(
            format_markdown_table(
                results,
                core_cfg,
                suite_cfg=suite_cfg,
                gate_info=gate_info,
                rerun_summary=rerun_summary,
                sandbox_cfg=sandbox_cfg,
            ),
            encoding="utf-8",
            newline="\n",
        )


def _run_task_batch(
    core_cfg: CoreConfig,
    batch: list[tuple[Path, dict]],
    out_root: Path,
    jobs: int,
    timeout_s: float,
    no_run: bool,
    ibex_trace: bool,
    mem_latency: int | None = None,
    mem_stall_seed: int | None = None,
    mem_stall_max: int | None = None,
    opt_override: str | None = None,
    sandbox_cfg: SandboxConfig | None = None,
) -> list[TestResult]:
    if not batch:
        return []
    out: list[TestResult] = []
    max_workers = max(1, min(jobs, len(batch)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(
                run_one, yp, doc, core_cfg, out_root, timeout_s, no_run, ibex_trace,
                mem_latency, mem_stall_seed, mem_stall_max, opt_override, sandbox_cfg,
            )
            for yp, doc in batch
        ]
        for fut in concurrent.futures.as_completed(futs):
            out.append(fut.result())
    return out


def run_single_core(
    core_cfg: CoreConfig,
    tasks: list[tuple[Path, dict]],
    schema_errors: list[TestResult],
    out_root: Path,
    jobs: int,
    timeout_s: float,
    no_run: bool,
    ibex_trace: bool,
    gate_func: bool = False,
    mem_latency: int | None = None,
    mem_stall_seed: int | None = None,
    mem_stall_max: int | None = None,
    opt_override: str | None = None,
    sandbox_cfg: SandboxConfig | None = None,
) -> tuple[list[TestResult], float, dict]:
    t_all = time.monotonic()
    results: list[TestResult] = list(schema_errors)

    if gate_func:
        func_tasks = [(yp, doc) for yp, doc in tasks if doc["suite"] in FUNC_SUITES]
        perf_tasks = [(yp, doc) for yp, doc in tasks if doc["suite"] in PERF_SUITES]
        other_tasks = [(yp, doc) for yp, doc in tasks if doc["suite"] not in FUNC_SUITES and doc["suite"] not in PERF_SUITES]

        stage1 = func_tasks + other_tasks
        if stage1:
            print(f"[GATE] {core_cfg.name}: 阶段 1/2 — 执行功能合规组 ({len(stage1)} 项)...")
        stage1_res = _run_task_batch(
            core_cfg, stage1, out_root, jobs, timeout_s, no_run, ibex_trace,
            mem_latency, mem_stall_seed, mem_stall_max, opt_override, sandbox_cfg,
        )
        results.extend(stage1_res)

        failed_func = sorted(r.name for r in results if r.suite not in PERF_SUITES and r.status in FAIL_STATES)
        if failed_func:
            reason_tail = ", ".join(failed_func[:3]) + ("..." if len(failed_func) > 3 else "")
            print(
                f"[GATE] {core_cfg.name}: 功能合规门禁 FAILED（失败 {len(failed_func)} 项: {', '.join(failed_func)}），"
                f"已中止并跳过耗时性能基准组（{len(perf_tasks)} 项）！"
            )
            for yp, doc in perf_tasks:
                t_vis = str(doc.get("visibility") or VIS_PUBLIC)
                t_tier = str(doc.get("benchmark_tier") or TIER_SHORTENED)
                t_rel = f"<hidden>/{doc['name']}" if t_vis == VIS_HIDDEN else safe_rel(yp.parent)
                results.append(
                    TestResult(
                        name=doc["name"],
                        suite=doc["suite"],
                        rel_dir=t_rel,
                        status=ST_SKIP_GATED,
                        reason=f"gated by --gate-func (failed: {reason_tail})",
                        visibility=t_vis,
                        benchmark_tier=t_tier if t_tier in VALID_TIERS else TIER_SHORTENED,
                    )
                )
            gate_info = {
                "enabled": True,
                "blocked": True,
                "passed": False,
                "failed_func_tests": failed_func,
                "skipped_perf_count": len(perf_tasks),
                "skipped_perf_tests": [doc["name"] for _, doc in perf_tasks],
            }
        else:
            f_pass = sum(1 for r in stage1_res if r.status == ST_PASS)
            f_skip = sum(1 for r in stage1_res if r.status == ST_SKIP)
            has_ran_func = any(r.suite in FUNC_SUITES and r.status != ST_SKIP for r in stage1_res)
            if perf_tasks:
                if has_ran_func:
                    print(
                        f"[GATE] {core_cfg.name}: 功能合规门禁 PASS（PASS={f_pass}, SKIP={f_skip}），"
                        f"阶段 2/2 — 放行性能基准组 ({len(perf_tasks)} 项)..."
                    )
                else:
                    print(
                        f"[GATE] {core_cfg.name}: 当前组合未包含可执行功能项（PASS={f_pass}, SKIP={f_skip}），"
                        f"阶段 2/2 — 直接执行性能基准组 ({len(perf_tasks)} 项)..."
                    )
                results.extend(
                    _run_task_batch(
                        core_cfg, perf_tasks, out_root, jobs, timeout_s, no_run, ibex_trace,
                        mem_latency, mem_stall_seed, mem_stall_max, opt_override, sandbox_cfg,
                    )
                )
            else:
                print(f"[GATE] {core_cfg.name}: 功能合规门禁 PASS（PASS={f_pass}, SKIP={f_skip}，无待执行性能项）")
            gate_info = {
                "enabled": True,
                "blocked": False,
                "passed": True if has_ran_func else None,
                "failed_func_tests": [],
                "skipped_perf_count": 0,
                "skipped_perf_tests": [],
            }
    else:
        results.extend(
            _run_task_batch(
                core_cfg, tasks, out_root, jobs, timeout_s, no_run, ibex_trace,
                mem_latency, mem_stall_seed, mem_stall_max, opt_override, sandbox_cfg,
            )
        )
        failed_func = sorted(r.name for r in results if r.suite in FUNC_SUITES and r.status in FAIL_STATES)
        gate_info = {
            "enabled": False,
            "blocked": False,
            "passed": len(failed_func) == 0,
            "failed_func_tests": failed_func,
            "skipped_perf_count": 0,
            "skipped_perf_tests": [],
        }

    results.sort(key=lambda r: (SUITE_ORDER.get(r.suite, 99), r.name))
    total_wall = time.monotonic() - t_all
    return results, total_wall, gate_info


def discover_all_cores(include_ablation: bool = False) -> list[str]:
    """自动发现 cores/*/core.yaml（默认仅包含 role=standard 正式打榜核，若存在 ibex 排首位）。"""
    names: list[str] = []
    for p in sorted((REPO_ROOT / "cores").glob("*/core.yaml")):
        if not include_ablation:
            try:
                doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                if doc.get("role", "standard") == "ablation":
                    continue
            except Exception:
                pass
        names.append(p.parent.name)
    if "ibex" in names:
        names.remove("ibex")
        names.insert(0, "ibex")
    return names


def _probe_tool_version(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0, errors="replace")
        out = (proc.stdout or proc.stderr or "").strip()
        return out.splitlines()[0] if out else ""
    except Exception:
        return ""


def _geomean(vals: list[float]) -> float | None:
    pos = [v for v in vals if v > 0]
    if not pos:
        return None
    return math.exp(sum(math.log(x) for x in pos) / len(pos))


def build_comparison_report(
    cfgs: list[CoreConfig],
    all_res: list[list[TestResult]],
    suite_cfg: SuiteConfig | None = None,
    gate_infos: list[dict] | None = None,
    sandbox_cfg: SandboxConfig | None = None,
) -> tuple[str, dict]:
    shared_alias_map = build_hidden_alias_map(
        [(r.name, r.suite, r.visibility) for res in all_res for r in res]
    )
    all_res = [sanitize_results_for_output(res, alias_map=shared_alias_map) for res in all_res]
    if gate_infos is not None:
        gate_infos = [_sanitize_gate_info(g, shared_alias_map) for g in gate_infos]
    base_cfg = cfgs[0]
    maps = [{r.name: r for r in res} for res in all_res]
    order = [r.name for r in all_res[0]]
    core_names = [c.name for c in cfgs]
    gate_map = {
        c.name: (gate_infos[idx] if gate_infos and idx < len(gate_infos) else None)
        for idx, c in enumerate(cfgs)
    }
    cert_map = {
        c.name: evaluate_certification(res, gate_info=gate_map[c.name])
        for c, res in zip(cfgs, all_res)
    }

    # 全体 N 核共同 PASS 交集 + 每个核相对基线核的配对共同 PASS
    all_common_names: list[str] = []
    pair_ratios: dict[str, list[float]] = {cn: [] for cn in core_names}
    all_common_ratios: dict[str, list[float]] = {cn: [] for cn in core_names}
    suite_pair_ratios: dict[str, dict[str, list[float]]] = {cn: {} for cn in core_names}
    all_common_cpis: dict[str, list[float]] = {cn: [] for cn in core_names}
    pass_cpis: dict[str, list[float]] = {cn: [] for cn in core_names}
    rows_json: list[dict] = []

    for name in order:
        r_base = maps[0][name]
        row_obj: dict = {
            "name": name,
            "suite": r_base.suite,
            "visibility": r_base.visibility,
            "benchmark_tier": r_base.benchmark_tier,
        }
        cycle_ratios: dict[str, float | None] = {}
        all_pass = True

        for cfg, m in zip(cfgs, maps):
            r = sanitize_result_for_output(m[name])
            row_obj[cfg.name] = asdict(r)
            if r.status == ST_PASS and r.cpi is not None:
                pass_cpis[cfg.name].append(r.cpi)
            if r.status != ST_PASS or not r.cycles:
                all_pass = False

            if cfg.name == base_cfg.name:
                cycle_ratios[cfg.name] = 1.0 if (r.status == ST_PASS and r.cycles) else None
            elif r_base.status == ST_PASS and r.status == ST_PASS and r_base.cycles and r.cycles:
                rt = r.cycles / r_base.cycles
                cycle_ratios[cfg.name] = round(rt, 3)
                pair_ratios[cfg.name].append(rt)
                suite_pair_ratios[cfg.name].setdefault(r_base.suite, []).append(rt)
            else:
                cycle_ratios[cfg.name] = None

        if all_pass:
            all_common_names.append(name)
            for cfg, m in zip(cfgs, maps):
                r = m[name]
                if r.cpi is not None:
                    all_common_cpis[cfg.name].append(r.cpi)
                if cfg.name == base_cfg.name:
                    all_common_ratios[cfg.name].append(1.0)
                elif r_base.cycles and r.cycles:
                    all_common_ratios[cfg.name].append(r.cycles / r_base.cycles)

        row_obj["cycle_ratios"] = cycle_ratios
        item_scores: dict[str, float | None] = {}
        if r_base.suite in PERF_SUITES:
            score_scale = {
                "kind": "perf_relative_100",
                "baseline_core": base_cfg.name,
                "reference_full": 100.0,
                "uncapped": True,
                "formula": "100 * baseline_cycles / dut_cycles",
            }
            for cfg, m in zip(cfgs, maps):
                r = m[name]
                if r.status == ST_PASS and r_base.status == ST_PASS and r.cycles and r_base.cycles:
                    item_scores[cfg.name] = 100.0 if cfg.name == base_cfg.name else round(100.0 * r_base.cycles / r.cycles, 1)
                elif r.status in (ST_SKIP, ST_SKIP_GATED):
                    item_scores[cfg.name] = None
                elif r.status in FAIL_STATES:
                    item_scores[cfg.name] = 0.0
                else:
                    item_scores[cfg.name] = None
        else:
            score_scale = {
                "kind": "func_pass_fail",
                "full_score": 1.0,
                "formula": "PASS=1/1, FAIL=0/1, SKIP=不计分母",
            }
            for cfg, m in zip(cfgs, maps):
                r = m[name]
                if r.status == ST_PASS:
                    item_scores[cfg.name] = 1.0
                elif r.status in (ST_SKIP, ST_SKIP_GATED):
                    item_scores[cfg.name] = None
                else:
                    item_scores[cfg.name] = 0.0
        row_obj["item_scores"] = item_scores
        row_obj["score_scale"] = score_scale
        if len(cfgs) == 2:
            row_obj["cycle_ratio_b_over_a"] = cycle_ratios[cfgs[1].name]
        rows_json.append(row_obj)

    counts = {
        cfg.name: {
            **{st: sum(1 for r in res if r.status == st) for st in ALL_STATES},
            **({ST_SKIP_GATED: gated_c} if (gated_c := sum(1 for r in res if r.status == ST_SKIP_GATED)) else {}),
        }
        for cfg, res in zip(cfgs, all_res)
    }
    avg_cpi = {
        cn: (
            round(sum(all_common_cpis[cn]) / len(all_common_cpis[cn]), 3)
            if all_common_cpis[cn]
            else (round(sum(pass_cpis[cn]) / len(pass_cpis[cn]), 3) if pass_cpis[cn] else None)
        )
        for cn in core_names
    }
    gm_over_base = {
        cn: (
            (1.0 if counts[base_cfg.name][ST_PASS] > 0 else None)
            if cn == base_cfg.name
            else (round(gm, 3) if (gm := _geomean(pair_ratios[cn])) else None)
        )
        for cn in core_names
    }
    gm_all_common = {
        cn: (
            (1.0 if all_common_names else None)
            if cn == base_cfg.name
            else (round(gm, 3) if (gm := _geomean(all_common_ratios[cn])) else None)
        )
        for cn in core_names
    }
    pairwise_common_pass = {
        cn: (counts[base_cfg.name][ST_PASS] if cn == base_cfg.name else len(pair_ratios[cn]))
        for cn in core_names
    }

    # --- 公平性契约自动核验 (Fairness Contract) ---
    base_mmap = base_cfg.memory_map
    mmap_consistent = all(c.memory_map == base_mmap for c in cfgs)
    suite_counts = {
        sk: sum(1 for r in all_res[0] if r.suite == sk)
        for sk in ("isa", "custom", "bench")
    }
    bench_names = [r.name for r in all_res[0] if r.suite == "bench"]
    embench_names = [
        r.name for r in all_res[0]
        if r.suite == "bench" and not r.name.startswith("coremark")
    ]
    instret_checks: list[dict] = []
    for cfg, m in zip(cfgs[1:], maps[1:]):
        exact_cnt = 0
        compared_cnt = 0
        max_rel_diff = 0.0
        for bn in bench_names:
            r0, r1 = maps[0][bn], m[bn]
            if r0.status == ST_PASS and r1.status == ST_PASS and r0.instret and r1.instret:
                compared_cnt += 1
                if r0.instret == r1.instret:
                    exact_cnt += 1
                diff = abs(r1.instret - r0.instret) / r0.instret
                if diff > max_rel_diff:
                    max_rel_diff = diff
        same_isa = (cfg.isa_base == base_cfg.isa_base) and (cfg.role == "standard")
        scope = "same_isa" if same_isa else "cross_isa_ablation"
        note = ""
        if not same_isa:
            if "M" not in cfg.isa_extensions and "M" in base_cfg.isa_extensions:
                note = "跨 ISA 消融：无硬件 M 扩展，编译期降级为 libgcc 软件乘除，指令数膨胀属预期现象"
            else:
                note = f"扩展消融对照（{cfg.isa_profile} vs {base_cfg.isa_profile}）"
        instret_checks.append({
            "core": cfg.name,
            "baseline": base_cfg.name,
            "role": cfg.role,
            "isa_profile": cfg.isa_profile,
            "baseline_isa_profile": base_cfg.isa_profile,
            "same_isa_track": same_isa,
            "contract_scope": scope,
            "compared_bench": compared_cnt,
            "exact_match": exact_cnt,
            "max_rel_diff_pct": round(max_rel_diff * 100.0, 4),
            "note": note,
        })

    probe_map = {cfg.name: load_isa_probe_summary(cfg.name) for cfg in cfgs}
    prov_map = {cfg.name: load_provenance_summary_for_core(cfg.name) for cfg in cfgs}
    core_profiles = {
        cfg.name: {
            "xlen": cfg.xlen,
            "default_march": cfg.default_march,
            "isa_base": cfg.isa_base,
            "isa_profile": cfg.isa_profile,
            "isa_track": cfg.isa_track,
            "standard_isa_class": cfg.standard_isa_class,
            "bus_protocol": cfg.bus_protocol,
            "cycles_source": cfg.cycles_source,
            "instret_source": cfg.instret_source,
            "provenance": cfg.provenance,
            "provenance_attestation": prov_map[cfg.name],
            "extensions": sorted(cfg.isa_extensions),
            "priv_modes": cfg.priv_modes,
            "isa_probe": probe_map[cfg.name],
        }
        for cfg in cfgs
    }

    fairness_contract = {
        "freq_mhz": 100,
        "timing_source": "mmio_timer (TIMER_MTIME @ 0x00030000)",
        "compiler_policy": "标准榜统一 -O2（消除多编译档位重复计权）；性能极限榜允许不同编译优化方式",
        "bus_protocol_target": "AXI4 (兼容 AXI4-Lite 单拍子集)",
        "standard_isa_classes": list(STANDARD_ISA_CLASSES),
        "total_programs": len(order),
        "all_common_pass": len(all_common_names),
        "perf_programs": len(bench_names),
        "suite_counts": suite_counts,
        "memory_map_consistent": mmap_consistent,
        "memory_map": {k: f"0x{v:08x}" for k, v in base_mmap.items()},
        "toolchain": {
            "gcc": _probe_tool_version(["riscv64-unknown-elf-gcc", "--version"]),
            "verilator": _probe_tool_version(["verilator", "--version"]),
            "ghdl": _probe_tool_version(["ghdl", "--version"]),
        },
        "instret_consistency": instret_checks,
        "isa_tracks": sorted({c.isa_track for c in cfgs}),
        "isa_probe_checks": {cn: probe_map[cn] for cn in core_names if probe_map[cn] is not None},
        "provenance_attestations": {cn: prov_map[cn] for cn in core_names if prov_map[cn] is not None},
        "scoring_formula": {
            "default_weights": {"perf": 0.65, "compliance": 0.25, "code_density": 0.10},
            "perf_definition": "100 / geomean_perf_cycle_ratio (baseline = 100.0，严格剥离功能短单测，仅基于统一 -O2 性能基准组共同 PASS 交集计算几何平均)",
            "compliance_definition": "L1 核心功能合规组 (28 项：RV32I 榜 18 项 / RV32IM 榜 27 项 / RV32IMC 榜 28 项含 rv32uc_rvc) 专责认证资格（CERTIFIED=零缺陷正式上榜；DISQUALIFIED=含功能失败，不占正式名次、仅作性能参考）；合规分按兼容集正确率 100 * PASS/(TOTAL-SKIP) 计分",
            "code_density_definition": "100 * geomean(base_text_bytes / core_text_bytes) over common bench workloads",
            "coremark_disclaimer": "CoreMark/MHz 为统一 MMIO 计时下的周期级仿真估算值（标准榜统一 -O2 1 轮，极限榜可选 -Os/-O3，未达 EEMBC ≥10s 官方申报时长要求），仅用于平台内横向对比，非官方认证成绩",
        },
    }

    def _compute_leaderboard_subset(
        sub_indices: list[int],
    ) -> tuple[list[dict], str, int, int, str]:
        """针对给定参评核子集（全榜或单赛道）：
        1) 性能分 (perf_score) 严格基于性能基准组 (bench = CoreMark + Embench-IoT) 共同 PASS 交集几何平均计算；
        2) 功能组 (isa + custom) 专责合规认证资格（CERTIFIED 获正式名次，DISQUALIFIED 标为未认证参考并保留性能数据）。
        """
        sub_cfgs = [cfgs[i] for i in sub_indices]
        sub_res_list = [all_res[i] for i in sub_indices]
        sub_maps = [maps[i] for i in sub_indices]
        sub_base = sub_cfgs[0]
        sub_base_map = sub_maps[0]

        # 全体共同 PASS 交集（仅供参考统计）
        sub_common: list[str] = []
        sub_ratios: dict[str, list[float]] = {c.name: [] for c in sub_cfgs}
        sub_cpis: dict[str, list[float]] = {c.name: [] for c in sub_cfgs}
        for name in order:
            if all(m[name].status == ST_PASS and m[name].cycles for m in sub_maps):
                sub_common.append(name)
                bcyc = sub_base_map[name].cycles or 1
                for c, m in zip(sub_cfgs, sub_maps):
                    r = m[name]
                    if r.cpi is not None:
                        sub_cpis[c.name].append(r.cpi)
                    sub_ratios[c.name].append(1.0 if c.name == sub_base.name else (r.cycles / bcyc))

        # 严格性能组共同 PASS 交集（仅 CoreMark + Embench-IoT；排除被 --gate-func 拦停未跑性能的核，避免清零正常核交集）
        perf_order = [n for n in order if sub_maps[0][n].suite in PERF_SUITES]
        perf_active = [
            idx for idx, m in enumerate(sub_maps)
            if any(m[n].status == ST_PASS and m[n].cycles for n in perf_order)
        ]
        perf_base_idx = 0 if 0 in perf_active else (perf_active[0] if perf_active else 0)
        perf_base_cfg = sub_cfgs[perf_base_idx]
        perf_base_map = sub_maps[perf_base_idx]

        sub_perf_common: list[str] = []
        sub_perf_ratios: dict[str, list[float]] = {c.name: [] for c in sub_cfgs}
        sub_perf_cpis: dict[str, list[float]] = {c.name: [] for c in sub_cfgs}
        if perf_order and perf_active:
            for name in perf_order:
                if all(sub_maps[idx][name].status == ST_PASS and sub_maps[idx][name].cycles for idx in perf_active):
                    sub_perf_common.append(name)
                    bcyc = perf_base_map[name].cycles or 1
                    for idx in perf_active:
                        c = sub_cfgs[idx]
                        r = sub_maps[idx][name]
                        if r.cpi is not None:
                            sub_perf_cpis[c.name].append(r.cpi)
                        sub_perf_ratios[c.name].append(1.0 if c.name == perf_base_cfg.name else (r.cycles / bcyc))

        perf_basis = "perf_bench" if sub_perf_common else "all_common_fallback"
        sub_has_hidden = any(sub_maps[0][n].visibility == VIS_HIDDEN for n in order)

        def _compute_vis_split(vis_kind: str) -> dict[str, dict]:
            """计算公开集 (public) 或隐藏集 (hidden) 各自的独立得分与通过率，用于排行榜双维展示。"""
            v_order = [n for n in order if sub_maps[0][n].visibility == vis_kind]
            if not v_order:
                return {
                    c.name: {
                        "total": 0, "pass": 0, "fail": 0, "skip": 0,
                        "perf_score": None, "compliance_score": None, "composite_score": None,
                    }
                    for c in sub_cfgs
                }
            v_perf_order = [n for n in v_order if sub_maps[0][n].suite in PERF_SUITES]
            v_func_order = [n for n in v_order if sub_maps[0][n].suite in FUNC_SUITES]
            v_perf_active = [
                i for i, m in enumerate(sub_maps)
                if any(m[n].status == ST_PASS and m[n].cycles for n in v_perf_order)
            ]
            v_pbase_idx = 0 if 0 in v_perf_active else (v_perf_active[0] if v_perf_active else 0)
            v_pbase_cfg = sub_cfgs[v_pbase_idx]
            v_pbase_map = sub_maps[v_pbase_idx]
            v_perf_common: list[str] = []
            v_perf_ratios: dict[str, list[float]] = {c.name: [] for c in sub_cfgs}
            if v_perf_order and v_perf_active:
                for n in v_perf_order:
                    if all(sub_maps[i][n].status == ST_PASS and sub_maps[i][n].cycles for i in v_perf_active):
                        v_perf_common.append(n)
                        bcyc = v_pbase_map[n].cycles or 1
                        for i in v_perf_active:
                            cname = sub_cfgs[i].name
                            v_perf_ratios[cname].append(1.0 if cname == v_pbase_cfg.name else (sub_maps[i][n].cycles / bcyc))
            out_map: dict[str, dict] = {}
            for i, (c, m) in enumerate(zip(sub_cfgs, sub_maps)):
                cname = c.name
                v_pass = sum(1 for n in v_order if m[n].status == ST_PASS)
                v_skip = sum(1 for n in v_order if m[n].status == ST_SKIP)
                v_gated = sum(1 for n in v_order if m[n].status == ST_SKIP_GATED)
                v_fail = sum(1 for n in v_order if m[n].status in FAIL_STATES)
                f_pass = sum(1 for n in v_func_order if m[n].status == ST_PASS)
                f_skip = sum(1 for n in v_func_order if m[n].status == ST_SKIP)
                f_denom = len(v_func_order) - f_skip
                all_denom = len(v_order) - v_skip - v_gated
                v_comp = (
                    round(100.0 * f_pass / f_denom, 1)
                    if f_denom > 0
                    else (round(100.0 * v_pass / all_denom, 1) if all_denom > 0 else None)
                )
                v_perf_pass = sum(1 for n in v_perf_order if m[n].status == ST_PASS)
                v_perf_denom = len(v_perf_order) - sum(
                    1 for n in v_perf_order if m[n].status in (ST_SKIP, ST_SKIP_GATED)
                )
                v_ps: float | None = None
                if v_perf_common and i in v_perf_active:
                    v_gm = 1.0 if cname == v_pbase_cfg.name else _geomean(v_perf_ratios[cname])
                    if v_gm and v_gm > 0:
                        raw_ps = 100.0 / v_gm
                        if v_perf_denom > 0 and v_perf_pass < v_perf_denom:
                            raw_ps *= v_perf_pass / v_perf_denom
                        v_ps = round(raw_ps, 1)
                elif v_perf_denom > 0 and v_perf_pass == 0:
                    # 隐藏/公开性能组存在必测项但该核全数失败时，性能分与密度分归零，防止跳过性能分反拿高分
                    v_ps = 0.0
                v_txt_r = [
                    v_pbase_map[n].text_bytes / m[n].text_bytes
                    for n in v_perf_order
                    if v_pbase_map[n].status == ST_PASS and m[n].status == ST_PASS
                    and v_pbase_map[n].text_bytes and m[n].text_bytes
                ]
                v_txt_gm = _geomean(v_txt_r)
                if v_perf_denom > 0 and v_perf_pass == 0:
                    v_dens = 0.0
                else:
                    v_dens = round(100.0 * v_txt_gm, 1) if v_txt_gm else 100.0
                if v_ps is not None and v_comp is not None:
                    v_score = round(0.65 * v_ps + 0.25 * v_comp + 0.10 * v_dens, 1)
                elif v_ps is not None:
                    v_score = v_ps
                else:
                    v_score = v_comp
                out_map[cname] = {
                    "total": len(v_order),
                    "pass": v_pass,
                    "fail": v_fail,
                    "skip": v_skip,
                    "perf_score": v_ps,
                    "compliance_score": v_comp,
                    "composite_score": v_score,
                }
            return out_map

        pub_split = _compute_vis_split(VIS_PUBLIC)
        hid_split = _compute_vis_split(VIS_HIDDEN)

        entries: list[dict] = []
        for idx, (c, res, m) in enumerate(zip(sub_cfgs, sub_res_list, sub_maps)):
            cn = c.name
            cert = cert_map[cn]
            c_pass = counts[cn][ST_PASS]
            c_skip = counts[cn][ST_SKIP]
            c_gated = counts[cn].get(ST_SKIP_GATED, 0)
            c_fail = sum(counts[cn].get(st, 0) for st in FAIL_STATES)
            compat_denom = max(1, len(res) - c_skip - c_gated)
            compat_rate = c_pass / compat_denom
            full_rate = c_pass / max(1, len(res))

            # 若包含功能组，合规分严格按功能组兼容正确率计分；无功能组时按全集兼容正确率
            if cert["func_compat_rate_pct"] is not None:
                compliance_score = cert["func_compat_rate_pct"]
            else:
                compliance_score = round(100.0 * compat_rate, 1)

            gm_all = (
                (1.0 if sub_common else None)
                if cn == sub_base.name
                else (round(g, 3) if (g := _geomean(sub_ratios[cn])) else None)
            )
            if perf_basis == "perf_bench":
                if idx in perf_active:
                    gm_perf = (
                        (1.0 if sub_perf_common else None)
                        if cn == perf_base_cfg.name
                        else (round(g, 3) if (g := _geomean(sub_perf_ratios[cn])) else None)
                    )
                else:
                    gm_perf = None
                active_gm = gm_perf
                active_cpi = (
                    round(sum(sub_perf_cpis[cn]) / len(sub_perf_cpis[cn]), 3)
                    if sub_perf_cpis[cn]
                    else (round(sum(sub_cpis[cn]) / len(sub_cpis[cn]), 3) if sub_cpis[cn] else avg_cpi[cn])
                )
            else:
                gm_perf = None
                active_gm = gm_all
                active_cpi = (
                    round(sum(sub_cpis[cn]) / len(sub_cpis[cn]), 3)
                    if sub_cpis[cn]
                    else avg_cpi[cn]
                )

            perf_score = round(100.0 / active_gm, 1) if (active_gm and active_gm > 0) else 0.0

            emb_ratios = []
            for en in embench_names:
                r0, r1 = perf_base_map[en], m[en]
                if r0.status == ST_PASS and r1.status == ST_PASS and r0.cycles and r1.cycles:
                    emb_ratios.append(r0.cycles / r1.cycles)
            emb_gm = _geomean(emb_ratios)
            embench_perf_score = round(100.0 * emb_gm, 1) if emb_gm else None

            txt_ratios = []
            for bn in bench_names:
                r0, r1 = perf_base_map[bn], m[bn]
                if r0.status == ST_PASS and r1.status == ST_PASS and r0.text_bytes and r1.text_bytes:
                    txt_ratios.append(r0.text_bytes / r1.text_bytes)
            txt_gm = _geomean(txt_ratios)
            if txt_gm:
                code_density_score = round(100.0 * txt_gm, 1)
            elif not bench_names:
                code_density_score = 100.0 if c_pass > 0 else 0.0
            else:
                code_density_score = 0.0

            cm2 = float(m["coremark_o2"].score) if ("coremark_o2" in m and m["coremark_o2"].score) else None
            cm3 = float(m["coremark_o3"].score) if ("coremark_o3" in m and m["coremark_o3"].score) else None
            composite = round(0.65 * perf_score + 0.25 * compliance_score + 0.10 * code_density_score, 1)

            entries.append({
                "rank": None,
                "core": cn,
                "display_name": c.display_name,
                "role": c.role,
                "architecture": c.architecture,
                "language": c.language,
                "isa_base": c.isa_base,
                "isa_profile": c.isa_profile,
                "isa_track": c.isa_track,
                "standard_isa_class": c.standard_isa_class,
                "bus_protocol": c.bus_protocol,
                "isa_extensions": sorted(c.isa_extensions),
                "priv_modes": c.priv_modes,
                "has_cache": bool(c.cache_info.get("has_cache", False)),
                "cache_label": str(c.cache_info.get("label", "无 Cache")),
                "cache": c.cache_info,
                "isa_probe": probe_map[cn],
                "certification": cert["status"],
                "eligible_for_rank": cert["eligible_for_rank"],
                "gate_blocked": cert["gate_blocked"],
                "failed_func_tests": cert["failed_func_tests"],
                "failed_perf_tests": cert["failed_perf_tests"],
                "func_pass_count": cert["func_pass"],
                "func_skip_count": cert["func_skip"],
                "func_fail_count": cert["func_fail"],
                "func_total_count": cert["func_total"],
                "perf_pass_count": cert["perf_pass"],
                "perf_gated_count": cert["perf_gated"],
                "perf_total_count": cert["perf_total"],
                "perf_common_count": len(sub_perf_common),
                "perf_basis": perf_basis,
                "composite_score": composite,
                "perf_score": perf_score,
                "embench_perf_score": embench_perf_score,
                "compliance_score": compliance_score,
                "code_density_score": code_density_score,
                "perf_cycle_ratio": gm_perf,
                "cycle_ratio_all_common": active_gm,
                "cycle_ratio_full_common": gm_all,
                "cycle_ratio_pairwise": gm_over_base[cn],
                "avg_cpi": active_cpi,
                "coremark_o2": cm2,
                "coremark_o3": cm3,
                "pass_count": c_pass,
                "skip_count": c_skip,
                "gated_count": c_gated,
                "fail_count": c_fail,
                "total_count": len(res),
                "compat_pass_rate_pct": round(compat_rate * 100.0, 1),
                "full_pass_rate_pct": round(full_rate * 100.0, 1),
                "has_hidden": sub_has_hidden,
                "public_score": pub_split[cn]["composite_score"],
                "public_perf_score": pub_split[cn]["perf_score"],
                "public_compliance_score": pub_split[cn]["compliance_score"],
                "public_pass_count": pub_split[cn]["pass"],
                "public_total_count": pub_split[cn]["total"],
                "hidden_score": hid_split[cn]["composite_score"] if sub_has_hidden else None,
                "hidden_perf_score": hid_split[cn]["perf_score"] if sub_has_hidden else None,
                "hidden_compliance_score": hid_split[cn]["compliance_score"] if sub_has_hidden else None,
                "hidden_pass_count": hid_split[cn]["pass"] if sub_has_hidden else 0,
                "hidden_total_count": hid_split[cn]["total"] if sub_has_hidden else 0,
                "ppa": c.ppa or None,
            })

        # 双轨排序：正式认证核（CERTIFIED/UNVERIFIED）获正式名次，未过功能门禁核（DISQUALIFIED）排在下方不占正式名次
        entries.sort(
            key=lambda x: (
                0 if x["eligible_for_rank"] else 1,
                -x["composite_score"],
                -x["perf_score"],
                x["fail_count"],
            )
        )
        rank_seq = 0
        for entry in entries:
            if entry["eligible_for_rank"]:
                rank_seq += 1
                entry["rank"] = rank_seq
            else:
                entry["rank"] = None
        return entries, perf_base_cfg.name if perf_basis == "perf_bench" else sub_base.name, len(sub_common), len(sub_perf_common), perf_basis

    # --- 综合排行榜与双榜（基础标准榜 + 性能极限榜）+ 按 ISA 赛道分榜 ---
    leaderboard, open_base_name, open_all_common_cnt, open_perf_common_cnt, open_perf_basis = _compute_leaderboard_subset(
        list(range(len(cfgs)))
    )

    # 基础标准榜：严格按 RV32I / RV32IM / RV32IMC 三类 ISA 分榜归类，统一 -O2 + 外置 MMIO 计时 + L1 功能门禁
    std_indices = [i for i, c in enumerate(cfgs) if c.role == "standard" and ("I" in c.isa_extensions)]
    if not std_indices:
        std_indices = [i for i, c in enumerate(cfgs) if c.role == "standard"]
    if not std_indices:
        std_indices = list(range(len(cfgs)))
    std_lb, std_base_name, std_common_cnt, std_perf_common_cnt, std_perf_basis = _compute_leaderboard_subset(std_indices)

    std_sub_boards: dict[str, dict] = {}
    for cls in STANDARD_ISA_CLASSES:
        cls_meta = STANDARD_ISA_CLASS_META[cls]
        cls_indices = [i for i in std_indices if cfgs[i].standard_isa_class == cls]
        if cls_indices:
            c_lb, c_base, c_common, c_perf_cnt, c_perf_basis = _compute_leaderboard_subset(cls_indices)
        else:
            c_lb, c_base, c_common, c_perf_cnt, c_perf_basis = [], None, 0, 0, "perf_bench"
        std_sub_boards[cls] = {
            "isa_class": cls,
            "label": cls_meta["label"],
            "func_suite": cls_meta["func_suite"],
            "func_count": cls_meta["func_count"],
            "func_desc": cls_meta["func_desc"],
            "compiler_policy": "uniform_O2",
            "timing_source": "mmio_timer",
            "baseline": c_base,
            "cores": [cfgs[i].name for i in cls_indices],
            "common_pass_count": c_common,
            "perf_common_count": c_perf_cnt,
            "perf_total_count": len(bench_names),
            "perf_basis": c_perf_basis,
            "leaderboard": c_lb,
        }

    boards = {
        "standard": {
            "id": "standard",
            "title": "标准榜（RV32I / RV32IM / RV32IMC 三类分榜）",
            "subtitle": "正式参评核按 ISA 扩展自动纳入 RV32I / RV32IM / RV32IMC 三大独立标准分榜 · 统一 -O2 编译 · 统一 MMIO 计时 · L1 功能门禁",
            "standard_isa": "RV32I / RV32IM / RV32IMC",
            "compiler_policy": "uniform_O2",
            "timing_source": "mmio_timer",
            "baseline": std_base_name,
            "cores": [cfgs[i].name for i in std_indices],
            "common_pass_count": std_common_cnt,
            "perf_common_count": std_perf_common_cnt,
            "perf_total_count": len(bench_names),
            "perf_basis": std_perf_basis,
            "leaderboard": std_lb,
            "sub_boards": std_sub_boards,
        },
        "open": {
            "id": "open",
            "title": "性能极限榜",
            "subtitle": "全开放探索榜 · 允许不同编译优化方式（如 -O3/-Os/自定参数）、跨 ISA 扩展、Cache 与消融变体展示性能上限",
            "compiler_policy": "multi_opt_allowed",
            "timing_source": "mmio_timer",
            "baseline": open_base_name,
            "cores": core_names,
            "common_pass_count": open_all_common_cnt,
            "perf_common_count": open_perf_common_cnt,
            "perf_total_count": len(bench_names),
            "perf_basis": open_perf_basis,
            "leaderboard": leaderboard,
        },
    }

    track_buckets: dict[str, list[int]] = {}
    for i, c in enumerate(cfgs):
        track_buckets.setdefault(c.isa_track, []).append(i)
    track_leaderboards: dict[str, dict] = {}
    for trk, idxs in track_buckets.items():
        sub_lb, sub_base_name, sub_common_cnt, sub_perf_cnt, sub_perf_basis = _compute_leaderboard_subset(idxs)
        track_leaderboards[trk] = {
            "track": trk,
            "kind": "profile",
            "baseline": sub_base_name,
            "cores": [cfgs[i].name for i in idxs],
            "common_pass_count": sub_common_cnt,
            "perf_common_count": sub_perf_cnt,
            "perf_total_count": len(bench_names),
            "perf_basis": sub_perf_basis,
            "leaderboard": sub_lb,
        }

    std_role_count = sum(1 for c in cfgs if c.role == "standard")
    has_ablation = any(c.role == "ablation" for c in cfgs)
    # 仅当参评列表中包含 >=2 个正式核且混入消融核（如 5 核全量视图）时，拆分为「正式标准榜 + 消融对照副表」
    has_mixed_ablation = (std_role_count >= 2) and has_ablation

    same_isa_checks = [c for c in instret_checks if c["same_isa_track"]]
    same_isa_summary = (
        f" · 同 ISA 正式核指令流自证 = **{'✅ 100% 零误差' if all(c['exact_match'] == c['compared_bench'] and c['compared_bench'] > 0 for c in same_isa_checks) else '⚠️ 存在偏差'}**"
        if same_isa_checks
        else ""
    )

    has_cm3 = any(lb.get("coremark_o3") is not None for lb in leaderboard)
    has_hidden_any = any(maps[0][n].visibility == VIS_HIDDEN for n in order)
    vis_summary_map = {c.name: compute_visibility_summary(res) for c, res in zip(cfgs, all_res)}

    def _format_lb_row(lb: dict, show_rank: bool = True) -> str:
        if has_cm3:
            if lb["coremark_o2"] is not None or lb["coremark_o3"] is not None:
                cm2_s = f"{lb['coremark_o2']:.3f}" if lb["coremark_o2"] is not None else "-"
                cm3_s = f"{lb['coremark_o3']:.3f}" if lb["coremark_o3"] is not None else "-"
                cm_s = f"{cm2_s} / {cm3_s}"
            else:
                cm_s = "-"
        else:
            cm_s = f"{lb['coremark_o2']:.3f}" if lb["coremark_o2"] is not None else "-"
        if lb["certification"] == CERT_DISQUALIFIED:
            func_bad = lb.get("failed_func_tests") or []
            perf_bad = lb.get("failed_perf_tests") or []
            bad_names = ", ".join(func_bad or perf_bad)
            bad_tail = f" ({bad_names})" if bad_names else ""
            if lb.get("gate_blocked"):
                flag = f"🚫 功能门禁拦停·跳过性能组{bad_tail}"
            elif func_bad:
                flag = f"⚠️ 未过功能门禁·仅性能参考{bad_tail}"
            else:
                flag = f"⚠️ 性能测试存在失败·仅参考{bad_tail}"
        elif lb["certification"] == CERT_UNVERIFIED:
            flag = "ℹ️ 未含功能组·仅性能横评"
        elif lb["skip_count"] == 0:
            flag = "✅ 正式上榜 (100% 全通)"
        else:
            flag = f"✅ 正式上榜 (跳过不兼容 {lb['skip_count']} 项)"

        ratio_s = f"{lb['cycle_ratio_all_common']:.2f}x" if lb["cycle_ratio_all_common"] is not None else "-"
        cpi_s = f"{lb['avg_cpi']:.3f}" if lb["avg_cpi"] is not None else "-"
        if lb.get("func_total_count", 0) > 0:
            comp_num = lb["func_pass_count"]
            comp_den = lb["func_total_count"] - lb["func_skip_count"]
            comp_cell = f"{lb['compliance_score']:.1f} (功能 `{comp_num}/{comp_den}` · 全集 {lb['full_pass_rate_pct']:.1f}%)"
        else:
            compat_tot = lb["total_count"] - lb["skip_count"] - lb.get("gated_count", 0)
            comp_cell = f"{lb['compliance_score']:.1f} (`{lb['pass_count']}/{compat_tot}`)"

        if not show_rank:
            rank_cell = "消融"
        elif lb["rank"] is not None:
            rank_cell = f"**#{lb['rank']}**"
        else:
            rank_cell = "⚠️ 参考"

        perf_cell = f"{lb['perf_score']:.1f}" if lb["cycle_ratio_all_common"] is not None else "-"
        comp_score_cell = f"**{lb['composite_score']:.1f}**" if lb["eligible_for_rank"] else f"*{lb['composite_score']:.1f}*"
        cache_cell = lb.get("cache_label") or "无 Cache"
        vis_cells = ""
        if has_hidden_any:
            pub_sc = f"{lb['public_score']:.1f}" if lb.get("public_score") is not None else "-"
            hid_sc = f"{lb['hidden_score']:.1f}" if lb.get("hidden_score") is not None else "-"
            vis_cells = (
                f" {pub_sc} (`{lb.get('public_pass_count', 0)}/{lb.get('public_total_count', 0)}`) |"
                f" {hid_sc} (`{lb.get('hidden_pass_count', 0)}/{lb.get('hidden_total_count', 0)}`) |"
            )
        return (
            f"| {rank_cell} | `{lb['core']}` ({lb['display_name']}) | **`{lb['isa_profile']}`** | {cache_cell} | {comp_score_cell} |{vis_cells} "
            f"{perf_cell} | {ratio_s} | {cpi_s} | "
            f"{cm_s} | {comp_cell} | "
            f"{lb['code_density_score']:.1f} | {flag} |"
        )

    ab_role_count = sum(1 for c in cfgs if c.role == "ablation")
    title_cores = " vs ".join(f"`{c.display_name}`" for c in cfgs)
    if ab_role_count == 0:
        mode_zh = "双核" if len(cfgs) == 2 else f"{len(cfgs)} 核"
        report_heading = f"# RISC-V {mode_zh}横向实测打榜报告（{title_cores}）"
        tracks_summary = " · ".join(f"`{t}` ({len(track_buckets[t])} 核)" for t in track_buckets)
    elif has_mixed_ablation:
        report_heading = f"# RISC-V {std_role_count} 核 + {ab_role_count} 消融配置横向实测报告（共 {len(cfgs)} 组 DUT：{title_cores}）"
        tracks_summary = " · ".join(f"`{t}` ({len(track_buckets[t])} 组配置)" for t in track_buckets)
    else:
        report_heading = f"# RISC-V `{base_cfg.name}` {len(cfgs)} 档扩展消融对照报告（{title_cores}）"
        tracks_summary = " · ".join(f"`{t}` ({len(track_buckets[t])} 档)" for t in track_buckets)
    lines = [
        report_heading,
        "",
        f"- 生成时间：`{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`",
        f"- 统一频率与计时口径：`100 MHz`（`1 us = 100 cycles`），全量采用 **MMIO `TIMER_MTIME` (`0x00030000`)** 计时；标准榜统一 `-O2` 编译并按 `RV32I / RV32IM / RV32IMC` 三类分榜；性能基线核：`{base_cfg.name}` (`100.0` 分 / `1.00x`)。",
        f"- ISA 赛道分布：{tracks_summary}",
    ]
    if suite_cfg is not None:
        lines.append(
            f"- 测试组合：`{suite_cfg.name}`（{suite_cfg.display_name} · `category={suite_cfg.category}` · `{safe_rel(suite_cfg.yaml_path)}`）"
        )
    if sandbox_cfg is not None and sandbox_cfg.mode == "docker":
        lines.append(
            f"- 沙箱隔离：Docker（`{sandbox_cfg.image}` · `--network=none` · `--read-only` · "
            f"CPU=`{sandbox_cfg.cpus}` · MEM=`{sandbox_cfg.normalized_memory}` · "
            f"PIDs=`{sandbox_cfg.pids_limit}` · FSIZE=`{sandbox_cfg.fsize}` · DISK=`{sandbox_cfg.disk_mb}MB`）"
        )
    cm_policy_note = (
        "表中 `CoreMark/MHz` 为统一 MMIO 计时周期级仿真估算值（含 `-O2` 1 轮与极限榜 `-O3` 10 轮，未达 EEMBC ≥10s 官方申报时长要求），仅作同平台横向参考，**非官方可申报成绩**。"
        if has_cm3
        else "表中 `CoreMark/MHz` 为统一 MMIO 计时与统一 `-O2`（1 轮）周期级仿真估算值（未达 EEMBC ≥10s 官方申报时长要求），仅作同平台横向参考，**非官方可申报成绩**。"
    )
    lines.extend([
        f"- 公平性自动核验：内存映射 6 项全核一致 = **{'✅ PASS' if mmap_consistent else '⚠️ MISMATCH'}** · 性能基准共同 PASS = **{open_perf_common_cnt}/{len(bench_names)} 项**（全体共同 PASS **{len(all_common_names)}/{len(order)} 项**）{same_isa_summary}。",
        f"- **评分口径与满分/标杆说明**：① **功能合规分**（**满分 `100.0 / 100`**，L1 门禁 `RV32I=18项` / `RV32IM·IMC=27项`，每个兼容功能用例 **满分 `1/1`**，全部通过才获 `✅ 正式上榜`）；② **同频速度分**（**参考标杆 `{base_cfg.name} = 100.0 分`**，无硬上限，仅基于性能基准组 `bench` 共同 PASS 交集几何平均计算，超过 `100.0` 即超越基线核）；③ **代码密度分**（**参考标杆 `{base_cfg.name} = 100.0 分`**）；④ **综合分** = `65% × 速度分 + 25% × 合规分 + 10% × 代码密度分`（基线标杆 `100.0`）。",
        "- **功能合规认证与性能打分分离**：L1 功能组（`isa + custom`）专责认证资格——100% 兼容通过授予正式名次（`CERTIFIED`），含功能失败核标为 **⚠️ 未过功能门禁·仅性能参考**（`DISQUALIFIED`，不占正式名次但完整保留实测性能数据）。",
        f"- CoreMark 声明：{cm_policy_note}",
        "",
    ])

    cm_col_hdr = "CoreMark (`-O2` / `-O3`, 仿真估算*)" if has_cm3 else "CoreMark (`-O2`, 仿真估算*)"
    vis_hdr = " 公开分 | 🔒 隐藏分 |" if has_hidden_any else ""
    vis_align = " ---: | ---: |" if has_hidden_any else ""
    lb_hdr = [
        f"| 排名 | 处理器核 | ISA Profile | Cache 结构 | 综合分 |{vis_hdr} 同频速度分 | 周期比 (越低越快) | 均值 CPI | {cm_col_hdr} | 合规分 (兼容通过 · 覆盖率) | 代码密度分 | 状态标注 |",
        f"| :---: | :--- | :---: | :---: | ---: |{vis_align} ---: | ---: | ---: | :---: | :---: | ---: | :--- |",
    ]

    if has_mixed_ablation:
        lines.extend([
            f"## 🏆 正式打榜核综合排行榜（标准榜 · 统一 -O2，共同 PASS **{std_common_cnt}/{len(order)}**；权重 65% 速度 + 25% 合规 + 10% 代码密度）",
            "",
            *lb_hdr,
        ])
        for lb in std_lb:
            lines.append(_format_lb_row(lb, show_rank=True))

        ablation_set = {c.name for c in cfgs if c.role == "ablation"} | {base_cfg.name}
        ablation_indices = [i for i, c in enumerate(cfgs) if c.name in ablation_set]
        ab_lb, _, ab_common_cnt, ab_perf_cnt, _ = _compute_leaderboard_subset(ablation_indices)
        lines.extend([
            "",
            f"## 🔬 同核扩展消融对照表（`role=ablation` 不参与正式核总排名 · 性能交集 **{ab_perf_cnt}/{len(bench_names)}** · 全体交集 **{ab_common_cnt}/{len(order)}**）",
            "",
            f"| 角色 | 处理器核 | ISA Profile | Cache 结构 | 综合分 | 同频速度分 | 周期比 (越低越快) | 均值 CPI | {cm_col_hdr} | 合规分 (兼容通过 · 覆盖率) | 代码密度分 | 状态标注 |",
            "| :---: | :--- | :---: | :---: | ---: | ---: | ---: | ---: | :---: | :---: | ---: | :--- |",
        ])
        for lb in ab_lb:
            lines.append(_format_lb_row(lb, show_rank=(lb["role"] == "standard")))
    else:
        board_title = (
            "## 🔬 同核扩展消融对照榜（默认均衡权重：65% 同频速度 + 25% 功能合规 + 10% 代码密度）"
            if has_ablation
            else "## 🏆 综合排行榜（标准榜 · 统一 -O2，默认均衡权重：65% 同频速度 + 25% 功能合规 + 10% 代码密度）"
        )
        lines.extend([board_title, "", *lb_hdr])
        for lb in leaderboard:
            lines.append(_format_lb_row(lb, show_rank=True))

    # 标准榜三类 ISA 分榜摘要（RV32I / RV32IM / RV32IMC）
    if std_role_count >= 1:
        lines.extend(["", "### 🏛️ 标准榜三类 ISA 独立分榜（按提交核扩展自动归类 · 统一 -O2 & MMIO 计时）", ""])
        for cls in STANDARD_ISA_CLASSES:
            sb = std_sub_boards[cls]
            if sb["leaderboard"]:
                rank_bits = " > ".join(
                    (f"#{e['rank']} `{e['core']}`" if e["rank"] is not None else f"[参考] `{e['core']}`")
                    + (
                        f" ({e['composite_score']:.1f}分, {e['cycle_ratio_all_common']:.2f}x)"
                        if e["cycle_ratio_all_common"] is not None
                        else f" ({e['composite_score']:.1f}分)"
                    )
                    for e in sb["leaderboard"]
                )
                lines.append(
                    f"- **`{cls}` 标准榜**（{len(sb['cores'])} 核 · L1 功能门禁 `{sb['func_count']}` 项 · 榜内基线 `{sb['baseline']}`）：{rank_bits}"
                )
            else:
                lines.append(
                    f"- **`{cls}` 标准榜**（0 核 · L1 功能门禁 `{sb['func_count']}` 项：{sb['func_desc']}）：*暂无正式核提交*"
                )

    if len(track_buckets) > 1:
        lines.extend(["", "### 🏷️ 按 ISA 赛道分榜摘要（赛内共同 PASS 交集独立归一化）", ""])
        for trk, tinfo in track_leaderboards.items():
            if tinfo["kind"] != "profile":
                continue
            rank_bits = " > ".join(
                (
                    f"#{e['rank']} `{e['core']}`"
                    if e["rank"] is not None
                    else f"[参考] `{e['core']}`"
                )
                + (
                    f" ({e['composite_score']:.1f}分, {e['cycle_ratio_all_common']:.2f}x)"
                    if e["cycle_ratio_all_common"] is not None
                    else f" ({e['composite_score']:.1f}分)"
                )
                for e in tinfo["leaderboard"]
            )
            lines.append(
                f"- 赛道 **`{trk}`**（{len(tinfo['cores'])} 核 · 赛内共同 PASS **{tinfo['common_pass_count']}/{len(order)}** · 基线 `{tinfo['baseline']}`）：{rank_bits}"
            )

    lines.extend([
        "",
        "## 一、被测核规格与 6 态总览",
        "",
        "| 维度 | " + " | ".join(f"`{c.name}` ({c.display_name})" for c in cfgs) + " |",
        "| :--- | " + " | ".join(":---" for _ in cfgs) + " |",
        "| ISA Profile / 赛道 | " + " | ".join(f"**`{c.isa_profile}`**" for c in cfgs) + " |",
        "| 微架构 | " + " | ".join(c.architecture for c in cfgs) + " |",
        "| ISA 扩展 | " + " | ".join(f"`{','.join(sorted(c.isa_extensions))}`" for c in cfgs) + " |",
        "| 特权模式 | " + " | ".join(f"`{','.join(c.priv_modes) or '无 (仅用户计数器)'}`" for c in cfgs) + " |",
        "| 仿真后端 | " + " | ".join(f"`{c.backend}`" for c in cfgs) + " |",
        "| 6 态结果 | " + " | ".join(
            f"`PASS={counts[c.name][ST_PASS]}` / `SKIP={counts[c.name][ST_SKIP]}`"
            + (f" / `GATED={counts[c.name][ST_SKIP_GATED]}`" if counts[c.name].get(ST_SKIP_GATED) else "")
            + f" / `FAIL={sum(counts[c.name].get(st, 0) for st in FAIL_STATES)}`"
            for c, res in zip(cfgs, all_res)
        ) + " |",
        "| 共同 PASS 均值 CPI | " + " | ".join(f"`{avg_cpi[c.name]:.3f}`" if avg_cpi[c.name] else "-" for c in cfgs) + " |",
        f"| 相对 `{base_cfg.name}` 几何平均周期比 | " + " | ".join(
            f"**{gm_all_common[c.name]:.2f}x**" if gm_all_common[c.name] else "-"
            for c in cfgs
        ) + " |",
        "",
        f"## 二、共同 PASS 性能摘要（全体共同 PASS = **{len(all_common_names)} / {len(order)}**，基线 `{base_cfg.name}` = `1.00x`）",
        "",
    ])

    for cfg in cfgs[1:]:
        vals = pair_ratios[cfg.name]
        gm = _geomean(vals)
        if gm is not None:
            gm_all = gm_all_common[cfg.name]
            extra_all = f"；全体 {len(all_common_names)} 项交集为 **{gm_all:.2f}x**" if (len(cfgs) > 2 and gm_all) else ""
            lines.append(
                f"- `{cfg.name}` vs `{base_cfg.name}`（配对共同 PASS **{len(vals)}/{len(order)}**）："
                f"几何平均周期比 **{gm:.2f}x**（范围 `{min(vals):.2f}x ~ {max(vals):.2f}x`{extra_all}）"
            )
            for st_name in ("isa", "custom", "bench"):
                svals = suite_pair_ratios[cfg.name].get(st_name, [])
                sgm = _geomean(svals)
                if sgm is not None:
                    lines.append(f"  - `{st_name}` 层（{len(svals)} 项）：几何平均 **{sgm:.2f}x**（`{min(svals):.2f}x ~ {max(svals):.2f}x`）")

    for cm in ("coremark_os", "coremark_o2", "coremark_o3"):
        scores_str = []
        for cfg, m in zip(cfgs, maps):
            if cm in m and m[cm].score:
                scores_str.append(f"`{cfg.name}` = **{float(m[cm].score):.3f}**")
        if scores_str:
            iter_note = "ITERATIONS=10" if cm == "coremark_o3" else "ITERATIONS=1"
            lines.append(f"- `{cm}` CoreMark/MHz（仿真估算·非官方，{iter_note}）：" + " vs ".join(scores_str))

    for cfg, res in zip(cfgs, all_res):
        skipped = [r for r in res if r.status == ST_SKIP]
        if skipped:
            names_str = ", ".join(f"`{r.name}` ({r.reason})" for r in skipped)
            lines.append(f"- `{cfg.name}` 自动跳过不兼容项（{len(skipped)} 项）：{names_str}")

    lines.extend(["", "## 三、全量逐程序对比明细（含单项得分与满分/标杆参考）", ""])
    lines.append(
        f"> **单项满分/标杆**：功能组（`isa`/`custom`）每项满分 **`1/1`**（`SKIP` 不计分母）；"
        f"性能组（`bench`）每项以基线核 `{base_cfg.name}` = **`100.0` 分标杆**（`100 × 基线周期 / 被测周期`，无上限，`>100` 即超越基线）。"
    )
    lines.append("")
    hdr_cols = ["程序名", "层级"]
    align_cols = [":---", ":---:"]
    for cfg in cfgs:
        hdr_cols.extend([f"`{cfg.name}` 状态", f"`{cfg.name}` 周期", f"`{cfg.name}` CPI"])
        align_cols.extend([":---:", "---:", "---:"])
        if cfg.name != base_cfg.name:
            hdr_cols.append(f"周期比 (`{cfg.name}/{base_cfg.name}`)")
            align_cols.append("---:")
    hdr_cols.extend([f"单项得分 / 满分标杆 (`{base_cfg.name}=100` 或 `1/1`)", "专项分 (CoreMark/MHz)"])
    align_cols.extend(["---:", "---:"])
    lines.append("| " + " | ".join(hdr_cols) + " |")
    lines.append("| " + " | ".join(align_cols) + " |")

    for row_obj in rows_json:
        name = row_obj["name"]
        r_base = maps[0][name]
        name_lbl = f"`{name}` 🔒" if r_base.visibility == VIS_HIDDEN else f"`{name}`"
        row_cells = [name_lbl, f"`{r_base.suite}`"]
        scores = []
        item_score_cells = []
        item_scores = row_obj.get("item_scores") or {}
        for cfg, m in zip(cfgs, maps):
            r = m[name]
            cyc = f"{r.cycles:,}" if r.cycles is not None else "-"
            cpi = f"{r.cpi:.3f}" if r.cpi is not None else "-"
            row_cells.extend([f"`{r.status}`", cyc, cpi])
            if cfg.name != base_cfg.name:
                rt = (r.cycles / r_base.cycles) if (r_base.status == ST_PASS and r.status == ST_PASS and r_base.cycles and r.cycles) else None
                row_cells.append(f"**{rt:.2f}x**" if rt is not None else "-")
            scores.append(r.score or "-")
            sc = item_scores.get(cfg.name)
            if r_base.suite in PERF_SUITES:
                item_score_cells.append(f"{sc:.1f}" if sc is not None else "-")
            else:
                if sc is None:
                    item_score_cells.append("SKIP")
                else:
                    item_score_cells.append(f"{int(sc)}/1")
        if r_base.suite in PERF_SUITES:
            row_cells.append(" / ".join(item_score_cells) + " (标杆 100)")
        else:
            row_cells.append(" / ".join(item_score_cells))
        row_cells.append(" / ".join(scores) if any(s != "-" for s in scores) else "-")
        lines.append("| " + " | ".join(row_cells) + " |")

    flat_all_res = [r for res in all_res for r in res]
    cmp_tier_summary = compute_tier_summary(flat_all_res)
    fairness_contract["benchmark_tier"] = cmp_tier_summary["effective_tier"]
    fairness_contract["tier_summary"] = cmp_tier_summary
    lines.append("")
    summary_json: dict = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "baseline": base_cfg.name,
        "perf_baseline": open_base_name,
        "cores": core_names,
        "suite_profile": suite_cfg.to_profile_dict(len(order)) if suite_cfg is not None else None,
        "tier_summary": cmp_tier_summary,
        "common_pass_count": len(all_common_names),
        "all_common_pass_count": len(all_common_names),
        "perf_common_pass_count": open_perf_common_cnt,
        "perf_total_count": len(bench_names),
        "perf_basis": open_perf_basis,
        "certifications": cert_map,
        "has_hidden": has_hidden_any,
        "visibility_summary": vis_summary_map,
        "func_gates": gate_map,
        "sandbox": sandbox_cfg.to_dict() if sandbox_cfg is not None else {"mode": "none"},
        "pairwise_common_pass": pairwise_common_pass,
        "geomean_cycle_ratio_over_baseline": gm_over_base,
        "geomean_cycle_ratio_all_common": gm_all_common,
        "avg_cpi": avg_cpi,
        "counts": counts,
        "core_profiles": core_profiles,
        "isa_tracks": list(track_leaderboards.keys()),
        "fairness_contract": fairness_contract,
        "boards": boards,
        "leaderboard": leaderboard,
        "track_leaderboards": track_leaderboards,
        "rows": rows_json,
    }
    if len(cfgs) == 2:
        summary_json["geomean_cycle_ratio_b_over_a"] = gm_over_base[cfgs[1].name]
    return "\n".join(lines), summary_json


def _deserialize_result(raw: dict) -> TestResult:
    """将 results.json 中的结果字典还原为 TestResult 对象。"""
    return TestResult(
        name=str(raw["name"]),
        suite=str(raw.get("suite", "unknown")),
        rel_dir=str(raw.get("rel_dir", "")),
        status=str(raw.get("status", ST_FAIL_SIM)),
        reason=str(raw.get("reason", "")),
        cycles=raw.get("cycles"),
        instret=raw.get("instret"),
        cpi=raw.get("cpi"),
        time_100mhz_us=raw.get("time_100mhz_us"),
        text_bytes=raw.get("text_bytes"),
        data_bytes=raw.get("data_bytes"),
        bss_bytes=raw.get("bss_bytes"),
        score=raw.get("score"),
        wall_s=float(raw.get("wall_s") or 0.0),
        bus_wait_cycles=raw.get("bus_wait_cycles"),
        stall_cycles=raw.get("stall_cycles"),
        flush_events=raw.get("flush_events"),
        visibility=str(raw.get("visibility") or VIS_PUBLIC),
        benchmark_tier=str(raw.get("benchmark_tier") or TIER_SHORTENED),
    )


def print_terminal_comparison(
    cfgs: list[CoreConfig],
    all_res: list[list[TestResult]],
    cmp_json: dict | None = None,
) -> None:
    base_cfg = cfgs[0]
    maps = [{r.name: r for r in res} for res in all_res]
    print(f"\n=== LEADERBOARD COMPARISON: {' vs '.join(f'{c.name}[{c.isa_profile}]' for c in cfgs)} (baseline={base_cfg.name}) ===")
    parts = [f"{'Name':<16} {'Suite':<6}"]
    for cfg in cfgs:
        parts.append(f"{cfg.name:<10} {'Cycles':>10} {'CPI':>6}" + (f" {'Ratio':>6}" if cfg.name != base_cfg.name else ""))
    hdr = " | ".join(parts)
    print(hdr)
    print("-" * len(hdr))

    all_common = 0
    pair_ratios: dict[str, list[float]] = {c.name: [] for c in cfgs[1:]}
    for r0 in all_res[0]:
        name = r0.name
        r_base = maps[0][name]
        row_parts = [f"{name:<16} {r0.suite:<6}"]
        ok_all = True
        for cfg, m in zip(cfgs, maps):
            r = m[name]
            if r.status == ST_PASS:
                st_short = "PASS"
            elif r.status == ST_SKIP:
                st_short = "SKIP"
            elif r.status == ST_SKIP_GATED:
                st_short = "GATED"
            else:
                st_short = r.status[:10]
            cyc = f"{r.cycles}" if r.cycles is not None else "-"
            cpi = f"{r.cpi:.3f}" if r.cpi is not None else "-"
            if r.status != ST_PASS or not r.cycles:
                ok_all = False
            if cfg.name == base_cfg.name:
                row_parts.append(f"{st_short:<10} {cyc:>10} {cpi:>6}")
            else:
                if r_base.status == ST_PASS and r.status == ST_PASS and r_base.cycles and r.cycles:
                    rt = r.cycles / r_base.cycles
                    pair_ratios[cfg.name].append(rt)
                    rat = f"{rt:.2f}x"
                else:
                    rat = "-"
                row_parts.append(f"{st_short:<10} {cyc:>10} {cpi:>6} {rat:>6}")
        if ok_all:
            all_common += 1
        print(" | ".join(row_parts))

    print("-" * len(hdr))
    summary_bits = [f"ALL COMMON PASS={all_common}/{len(all_res[0])}"]
    for cfg in cfgs[1:]:
        gm = _geomean(pair_ratios[cfg.name])
        if gm is not None:
            summary_bits.append(f"GEOMEAN({cfg.name}/{base_cfg.name})={gm:.2f}x ({len(pair_ratios[cfg.name])} pairs)")
    print("  |  ".join(summary_bits))

    if cmp_json and cmp_json.get("leaderboard"):
        print("\n--- 双轨排行榜摘要（功能合规认证 vs 严格性能组打分） ---")
        for lb in cmp_json["leaderboard"]:
            rk = f"#{lb['rank']}" if lb["rank"] is not None else "[参考]"
            rat = f"{lb['cycle_ratio_all_common']:.2f}x" if lb["cycle_ratio_all_common"] is not None else "-"
            ps = f"{lb['perf_score']:.1f}" if lb["cycle_ratio_all_common"] is not None else "-"
            func_bad = lb.get("failed_func_tests") or []
            perf_bad = lb.get("failed_perf_tests") or []
            if lb["certification"] == CERT_CERTIFIED:
                tag = "CERTIFIED(正式上榜)"
            elif lb["certification"] == CERT_UNVERIFIED:
                tag = "UNVERIFIED(仅性能)"
            elif lb.get("gate_blocked"):
                tag = f"GATE_BLOCKED(门禁拦停: {','.join(func_bad)})"
            elif func_bad:
                tag = f"DISQUALIFIED(未过功能门禁: {','.join(func_bad)})"
            else:
                tag = f"DISQUALIFIED(性能项失败: {','.join(perf_bad)})"
            vis_extra = ""
            if cmp_json.get("has_hidden"):
                pub_s = f"{lb['public_score']:.1f}" if lb.get("public_score") is not None else "-"
                hid_s = f"{lb['hidden_score']:.1f}" if lb.get("hidden_score") is not None else "-"
                vis_extra = (
                    f"  Pub={pub_s}({lb.get('public_pass_count', 0)}/{lb.get('public_total_count', 0)})"
                    f"  Hid={hid_s}({lb.get('hidden_pass_count', 0)}/{lb.get('hidden_total_count', 0)})"
                )
            print(
                f"  {rk:<6} {lb['core']:<14} [{lb['isa_profile']:<8}]  "
                f"Composite={lb['composite_score']:>5.1f}{vis_extra}  Perf={ps:>5} ({rat})  "
                f"Comp={lb['compliance_score']:>5.1f}  | {tag}"
            )


def main() -> int:
    ap = argparse.ArgumentParser(description="RISC-V 评测平台多核批量调度、6 态汇总与横向对比引擎")
    ap.add_argument("--bench-dir", type=Path, default=REPO_ROOT / "bench", help="主仓公开测试根目录（默认 bench/）")
    ap.add_argument(
        "--extra-bench-dir",
        action="append",
        type=Path,
        default=[],
        help="挂载主仓外/私有隐藏测试目录（可重复指定；未显式声明 visibility 时默认按 hidden 防作弊脱敏处理）",
    )
    ap.add_argument("--core", default=None, help="单核模式：被测核名称，读取 cores/<core>/core.yaml（默认 picorv32；--rerun-failed 时自动从 results.json 推断）")
    ap.add_argument("--core-yaml", type=Path, default=None, help="可选：手动指定 core.yaml 路径")
    ap.add_argument("--core-isa", default=None, help="可选：覆盖 core.yaml 中的扩展集合，逗号分隔（如 I,Zicsr）")
    ap.add_argument(
        "--gate-func",
        action="store_true",
        help="开启严格功能门禁：先执行功能组 (isa+custom)，若有 FAIL/TIMEOUT 即中止该核并跳过耗时性能组 (bench)",
    )
    ap.add_argument(
        "--rerun-failed",
        type=Path,
        default=None,
        help="批量失败重跑：读取已有单核 results.json，仅重跑其中的失败/超时/门禁跳过用例，并合并刷新 JSON/CSV/MD/HTML 报告",
    )
    ap.add_argument(
        "--compare",
        default="",
        help="多核横向对比/打榜模式：逗号分隔 2 个及以上核名（如 ibex,neorv32,picorv32）或填 all 自动发现正式核",
    )
    ap.add_argument(
        "--include-ablation",
        action="store_true",
        help="配合 --compare all 使用：同时纳入 role=ablation 的扩展消融对照核",
    )
    ap.add_argument(
        "--track",
        default="",
        help="按 ISA 赛道过滤参评核（用于 --compare，逗号分隔，如 RV32IMC / RV32IM / RV32I）",
    )
    ap.add_argument(
        "--verify-isa",
        action="store_true",
        help="评测前自动运行硬件探针 platform/isa_probe.py 核验每个核的真实扩展是否与 core.yaml 一致（发现虚报扩展时终止）",
    )
    ap.add_argument(
        "--provenance",
        action="store_true",
        help="评测完成后自动调用 platform/provenance.py 生成场景 A 不可变 provenance.json（绑定 rtl_tree_sha256 / adapter / 仿真器 / ELF / CI Run ID）",
    )
    ap.add_argument(
        "--snapshot-dir",
        type=Path,
        default=None,
        help="配合 --provenance 使用：同时打包并归档确定性只读源码快照 (rtl_snapshot_<core>_<sha12>.tar.gz + .sha256) 至指定目录",
    )
    ap.add_argument(
        "--provenance-strict",
        action="store_true",
        help="配合 --provenance 使用：严格要求上游 RTL 含 .git 且 Commit 与 core.yaml 一致、洁净且存在仿真器二进制",
    )
    ap.add_argument(
        "--suite-file",
        default="",
        help="声明式测试组合 YAML 路径或内置短名（如 smoke / func / func_rv32i / perf / perf_extreme / rv32i / full）",
    )
    ap.add_argument(
        "--board",
        choices=("standard", "extreme"),
        default="standard",
        help="打榜模式：standard=标准榜（默认，统一 -O2，自动剔除 coremark_os/coremark_o3 极限档）；extreme=性能极限榜（允许多编译优化对比与 --opt-override）",
    )
    ap.add_argument(
        "--opt-override",
        choices=("O0", "O1", "O2", "O3", "Os"),
        default=None,
        help="仅限 --board extreme 使用：覆盖全部 C 性能基准的编译优化等级（标准榜严禁覆盖，固定统一 -O2）",
    )
    ap.add_argument("--suite", default="", help="仅运行指定层级，逗号分隔（如 isa,custom,bench；可与 --suite-file 叠加求交）")
    ap.add_argument("--filter", default="", help="按程序名或路径正则过滤（可与 --suite-file 叠加求交）")
    ap.add_argument("--list-tests", action="store_true", help="仅列出匹配到的测试程序清单并退出，不执行编译仿真")
    ap.add_argument("-j", "--jobs", type=int, default=4, help="并行工作数（默认 4）")
    ap.add_argument("--timeout", type=float, default=None, help="单测默认墙钟超时秒数（默认取 suite 配置或 180）")
    ap.add_argument("--no-run", action="store_true", help="跳过编译仿真，仅复用 build/<core>/ 已有日志重算汇总")
    ap.add_argument("--ibex-trace", action="store_true", help="开启 Ibex 逐指令 trace_core_*.log（默认关闭以提速）")
    ap.add_argument(
        "--mem-latency",
        type=int,
        default=None,
        help="覆盖 SRAM 额外访存等待周期数（0=默认 1 周期基线，>0 模拟多周期片外存储延迟；自动放大 max_cycles）",
    )
    ap.add_argument(
        "--mem-stall-seed",
        type=int,
        default=None,
        help="覆盖确定性随机总线反压种子（非 0 开启 xorshift32 随机等待，用于验证总线反压握手正确性）",
    )
    ap.add_argument(
        "--mem-stall-max",
        type=int,
        default=None,
        help="覆盖随机反压单次最大额外等待拍数（默认 3，仅 --mem-stall-seed 非 0 时生效）",
    )
    ap.add_argument("--out-root", type=Path, default=None, help="单核产物根目录（默认 build/<core>）")
    ap.add_argument("--json", type=Path, default=None, help="单核 JSON 报告路径（默认 build/<core>/results.json）")
    ap.add_argument("--csv", type=Path, default=None, help="单核 CSV 报告路径（默认 build/<core>/summary.csv）")
    ap.add_argument("--markdown", type=Path, default=None, help="单核 Markdown 报告路径（默认 build/<core>/summary.md）")
    ap.add_argument("--compare-md", type=Path, default=None, help="双核对比 Markdown 路径（默认 build/compare_<a>_vs_<b>.md）")
    ap.add_argument("--compare-json", type=Path, default=None, help="双核对比 JSON 路径（默认 build/compare_<a>_vs_<b>.json）")
    ap.add_argument(
        "--html",
        nargs="?",
        const="AUTO",
        default="AUTO",
        help="自定义离线交互式 HTML 报告路径（默认自动生成：对比模式 build/report.html，单核 build/<core>/report.html）",
    )
    ap.add_argument(
        "--no-html",
        action="store_true",
        help="禁用默认自动生成 HTML 可视化报告",
    )
    ap.add_argument(
        "--record-history",
        action="store_true",
        help="评测完成后自动调用 platform/history.py 将结果 JSON 追加记入不可变历史账本（默认 history/leaderboard_history.jsonl）",
    )
    ap.add_argument(
        "--history-file",
        type=Path,
        default=REPO_ROOT / "history" / "leaderboard_history.jsonl",
        help="历史快照 JSONL 账本路径（默认 history/leaderboard_history.jsonl）",
    )
    ap.add_argument(
        "--history-label",
        default=None,
        help="配合 --record-history 使用：为本次历史快照附加人类可读标签（如 v0.2.0）",
    )
    ap.add_argument(
        "--history-note",
        default="",
        help="配合 --record-history 使用：为本次历史快照附加备注",
    )
    ap.add_argument(
        "--no-history",
        action="store_true",
        help="不在生成的 HTML 报告中嵌入「历史演进」页签",
    )
    ap.add_argument(
        "--report-audience",
        choices=("contestant", "maintainer"),
        default="contestant",
        help="自动生成的 HTML 报告视角：contestant=默认极简参赛者视角（不含静态覆盖热力图与动态画像）；maintainer=维护者完整分析视角",
    )
    ap.add_argument(
        "--sandbox",
        choices=("none", "docker"),
        default="none",
        help="执行隔离模式：none=宿主机/WSL 直接运行（默认）；docker=断网/只读/资源硬配额 Docker 容器沙箱",
    )
    ap.add_argument(
        "--sandbox-image",
        default=DEFAULT_SANDBOX_IMAGE,
        help=f"Docker 沙箱镜像名（默认 {DEFAULT_SANDBOX_IMAGE}，由 docker/Dockerfile.eval 构建）",
    )
    ap.add_argument(
        "--sandbox-cpus",
        type=float,
        default=2.0,
        help="Docker 沙箱单容器 CPU 核数硬配额（默认 2.0）",
    )
    ap.add_argument(
        "--sandbox-memory",
        default="1g",
        help="Docker 沙箱单容器内存硬配额，同时锁定 memory-swap 禁 Swap 绕过（默认 1g）",
    )
    ap.add_argument(
        "--sandbox-pids",
        type=int,
        default=128,
        help="Docker 沙箱单容器最大进程/线程数上限 --pids-limit（默认 128）",
    )
    ap.add_argument(
        "--sandbox-fsize",
        default="128m",
        help="Docker 沙箱单文件体积硬上限 --ulimit fsize（默认 128m，防失控日志/波形写爆盘）",
    )
    ap.add_argument(
        "--sandbox-disk-mb",
        type=int,
        default=256,
        help="Docker 沙箱可写 /scratch tmpfs 盘容量上限 MB（默认 256，防多文件喷洒写爆盘）",
    )
    ap.add_argument(
        "--sandbox-tmpfs-mb",
        type=int,
        default=64,
        help="Docker 沙箱 /tmp tmpfs 容量上限 MB（默认 64）",
    )
    args = ap.parse_args()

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
    if sandbox_cfg.mode == "docker" and not args.no_run and not args.list_tests:
        sb_ok, sb_info = verify_sandbox_ready(sandbox_cfg)
        if not sb_ok:
            print(f"[ERROR] Docker 沙箱不可用: {sb_info}", file=sys.stderr)
            return 1
        print(
            f"[INFO] Docker 沙箱隔离已启用 ({sb_info}): --network=none --read-only "
            f"cpus={sandbox_cfg.cpus} mem={sandbox_cfg.normalized_memory} "
            f"pids={sandbox_cfg.pids_limit} fsize={sandbox_cfg.fsize} disk={sandbox_cfg.disk_mb}m"
        )

    def _maybe_record_history(result_json_path: Path, board_hint: str | None = None) -> bool:
        if not args.record_history:
            return True
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        from history import record_snapshot  # noqa: PLC0415

        try:
            rec, appended = record_snapshot(
                input_path=result_json_path,
                history_path=args.history_file.resolve(),
                board=board_hint,
                label=args.history_label,
                note=args.history_note or "",
                skip_if_unchanged=True,
                provenance_dir=result_json_path.parent,
            )
            tag = "OK " if appended else "SKIP"
            verb = "已追加" if appended else "内容未变更已跳过"
            print(
                f"[{tag}] 历史快照{verb}: {safe_rel(args.history_file.resolve())} "
                f"(id={rec['snapshot_id']}, sha256={rec['record_sha256'][:12]}...)"
            )
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] 写入历史快照失败: {exc}", file=sys.stderr)
            return False
    if args.opt_override and args.board != "extreme":
        print(
            "[ERROR] 标准榜统一锁定 -O2 编译方式，不允许使用 --opt-override；如需探索不同编译方式，请同时指定 --board extreme",
            file=sys.stderr,
        )
        return 1
    for flag, val in (
        ("--mem-latency", args.mem_latency),
        ("--mem-stall-seed", args.mem_stall_seed),
        ("--mem-stall-max", args.mem_stall_max),
    ):
        if val is not None and val < 0:
            print(f"[ERROR] {flag} 不能为负数: {val}", file=sys.stderr)
            return 1

    suite_cfg: SuiteConfig | None = None
    if args.suite_file:
        try:
            suite_cfg = load_suite_config(args.suite_file)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    effective_timeout = (
        args.timeout
        if args.timeout is not None
        else (suite_cfg.timeout_s if (suite_cfg is not None and suite_cfg.timeout_s is not None) else 180.0)
    )

    test_validator = load_validator(TEST_SCHEMA_PATH)
    suite_filter = {x.strip() for x in args.suite.split(",") if x.strip()}
    try:
        name_rx = re.compile(args.filter) if args.filter else None
    except re.error as exc:
        print(f"[ERROR] 非法 --filter 正则表达式: {exc}", file=sys.stderr)
        return 1

    extra_dirs: list[Path] = []
    for ed in (args.extra_bench_dir or []):
        ed_res = ed.expanduser().resolve()
        if not ed_res.is_dir():
            print(f"[ERROR] --extra-bench-dir 目录不存在: {ed}", file=sys.stderr)
            return 1
        extra_dirs.append(ed_res)

    yaml_sources: list[tuple[Path, bool]] = [(yp, False) for yp in discover_yamls(args.bench_dir)]
    for ed_res in extra_dirs:
        yaml_sources.extend((yp, True) for yp in discover_yamls(ed_res))

    public_valid_tasks: list[tuple[Path, dict]] = []
    extra_valid_tasks: list[tuple[Path, dict]] = []
    all_valid_tasks: list[tuple[Path, dict]] = []
    all_schema_errors: list[TestResult] = []
    seen_test_names: dict[str, Path] = {}

    for yp, from_extra in yaml_sources:
        rel = f"<hidden>/{yp.parent.name}" if from_extra else safe_rel(yp.parent)
        vis_default = VIS_HIDDEN if from_extra else VIS_PUBLIC
        try:
            doc = yaml.safe_load(yp.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            all_schema_errors.append(
                TestResult(
                    name=yp.parent.name,
                    suite="unknown",
                    rel_dir=rel,
                    status=ST_FAIL_COMPILE,
                    reason=sanitize_hidden_reason(ST_FAIL_COMPILE, f"yaml invalid: {str(exc)[:80]}") if from_extra else f"yaml invalid: {str(exc)[:80]}",
                    visibility=vis_default,
                )
            )
            continue
        errs = list(test_validator.iter_errors(doc))
        if errs:
            tname = doc.get("name", yp.parent.name) if isinstance(doc, dict) else yp.parent.name
            vis_err = str(doc.get("visibility") or vis_default) if isinstance(doc, dict) else vis_default
            raw_msg = f"schema invalid: {errs[0].message[:80]}"
            all_schema_errors.append(
                TestResult(
                    name=tname,
                    suite=doc.get("suite", "unknown") if isinstance(doc, dict) else "unknown",
                    rel_dir=f"<hidden>/{tname}" if vis_err == VIS_HIDDEN else safe_rel(yp.parent),
                    status=ST_FAIL_COMPILE,
                    reason=sanitize_hidden_reason(ST_FAIL_COMPILE, raw_msg) if vis_err == VIS_HIDDEN else raw_msg,
                    visibility=vis_err,
                )
            )
            continue
        doc["visibility"] = str(doc.get("visibility") or vis_default)
        tname = doc["name"]
        if tname in seen_test_names:
            print(
                f"[ERROR] 检测到重名测试程序 '{tname}'（公开集与 --extra-bench-dir 不允许重名覆盖）",
                file=sys.stderr,
            )
            return 1
        seen_test_names[tname] = yp
        all_valid_tasks.append((yp, doc))
        if from_extra:
            extra_valid_tasks.append((yp, doc))
        else:
            public_valid_tasks.append((yp, doc))

    # 若指定了 --suite-file / --suite / --filter，仅纳入命中的 schema_errors，避免无关目录污染
    schema_errors: list[TestResult] = []
    for se in all_schema_errors:
        if suite_cfg is not None:
            inc_s = set(suite_cfg.include_suites)
            inc_t = set(suite_cfg.include_tests)
            exc_t = set(suite_cfg.exclude_tests)
            if (inc_s or inc_t) and (se.suite not in inc_s) and (se.name not in inc_t):
                continue
            if se.name in exc_t:
                continue
            if suite_cfg.filter_regex:
                srx = re.compile(suite_cfg.filter_regex)
                if not (srx.search(se.name) or srx.search(se.rel_dir)):
                    continue
        if suite_filter and se.suite not in suite_filter:
            continue
        if name_rx and not (name_rx.search(se.name) or name_rx.search(se.rel_dir)):
            continue
        schema_errors.append(se)

    if suite_cfg is not None:
        extra_names = {d["name"] for _, d in extra_valid_tasks}
        suite_refs_extra = bool(
            (set(suite_cfg.include_tests) | set(suite_cfg.exclude_tests)) & extra_names
        )
        suite_from_extra = any(
            suite_cfg.yaml_path.resolve().is_relative_to(ed) for ed in extra_dirs
        )
        pub_suites = {d["suite"] for _, d in public_valid_tasks}
        suite_only_extra_suites = bool(
            suite_cfg.include_suites
            and not suite_cfg.include_tests
            and set(suite_cfg.include_suites).isdisjoint(pub_suites)
        )
        try:
            if extra_valid_tasks and not (suite_refs_extra or suite_from_extra or suite_only_extra_suites):
                pub_selected = apply_suite_selection(public_valid_tasks, suite_cfg)
                extra_selected = [
                    (yp, doc) for yp, doc in extra_valid_tasks
                    if (args.board != "standard" or str(doc.get("board_scope", "standard")) != "extreme")
                    and (not suite_cfg.include_suites or doc["suite"] in suite_cfg.include_suites)
                    and (
                        not suite_cfg.isa_subset
                        or set(doc.get("isa", {}).get("requires") or []).issubset(set(suite_cfg.isa_subset))
                    )
                ]
                candidate_tasks = pub_selected + extra_selected
            else:
                extra_selected = []
                candidate_tasks = apply_suite_selection(all_valid_tasks, suite_cfg)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        extra_note = (
            f" + 外部隐藏挂载 {len(extra_selected)} 项"
            if (extra_selected and not (suite_refs_extra or suite_from_extra or suite_only_extra_suites))
            else ""
        )
        print(
            f"[INFO] 已加载测试组合: {suite_cfg.name} ({suite_cfg.display_name}, "
            f"category={suite_cfg.category}, 选中 {len(candidate_tasks)} 项{extra_note}) <- {safe_rel(suite_cfg.yaml_path)}"
        )
    else:
        if args.board == "standard" and not args.filter:
            candidate_tasks = [
                (yp, doc) for yp, doc in all_valid_tasks
                if str(doc.get("board_scope", "standard")) != "extreme"
            ]
        else:
            candidate_tasks = all_valid_tasks

    tasks: list[tuple[Path, dict]] = []
    for yp, doc in candidate_tasks:
        if suite_filter and doc["suite"] not in suite_filter:
            continue
        rel = f"<hidden>/{doc['name']}" if doc.get("visibility") == VIS_HIDDEN else safe_rel(yp.parent)
        if name_rx and not (name_rx.search(doc["name"]) or name_rx.search(rel)):
            continue
        tasks.append((yp, doc))

    tasks.sort(key=lambda item: (SUITE_ORDER.get(item[1]["suite"], 99), item[1]["name"]))

    if suite_cfg is not None and (suite_filter or name_rx):
        print(f"[INFO] 叠加命令行过滤后剩余 {len(tasks)} 项测试")

    if not tasks and not schema_errors and args.rerun_failed is None:
        print("[ERROR] 未匹配到任何 test.yaml", file=sys.stderr)
        return 1

    if args.list_tests:
        by_suite: dict[str, int] = {}
        for idx, (yp, doc) in enumerate(tasks, 1):
            st = doc["suite"]
            by_suite[st] = by_suite.get(st, 0) + 1
            reqs = ",".join(doc.get("isa", {}).get("requires") or []) or "-"
            is_h = doc.get("visibility") == VIS_HIDDEN
            loc = f"<hidden>/{doc['name']}" if is_h else safe_rel(yp.parent)
            vtag = "[hidden]" if is_h else "[public]"
            print(f"{idx:2d}. [{st:<6}] {vtag} {doc['name']:<18} req=[{reqs:<9}] {loc}")
        breakdown = ", ".join(f"{k}={v}" for k, v in sorted(by_suite.items(), key=lambda kv: SUITE_ORDER.get(kv[0], 99)))
        print(f"TOTAL={len(tasks)} ({breakdown})")
        return 0

    # 批量失败重跑模式（--rerun-failed <results.json>）
    if args.rerun_failed is not None:
        if args.compare:
            print("[ERROR] --rerun-failed 仅支持单核 results.json，不能与 --compare 同时使用", file=sys.stderr)
            return 1
        prev_json_path = args.rerun_failed.resolve()
        if not prev_json_path.is_file():
            print(f"[ERROR] 未找到待重跑的报告文件: {args.rerun_failed}", file=sys.stderr)
            return 1
        try:
            prev_data = json.loads(prev_json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[ERROR] 无法解析 JSON 报告 ({prev_json_path}): {exc}", file=sys.stderr)
            return 1
        if (
            not isinstance(prev_data, dict)
            or not isinstance(prev_data.get("results"), list)
            or "core" not in prev_data
        ):
            print(
                f"[ERROR] {prev_json_path} 不是有效的单核 results.json（请勿传入 compare_*.json）",
                file=sys.stderr,
            )
            return 1

        inferred_core = str(prev_data["core"])
        if args.core and args.core != inferred_core:
            print(
                f"[ERROR] --core {args.core} 与 {prev_json_path} 中记录的核名 {inferred_core} 不一致",
                file=sys.stderr,
            )
            return 1
        target_core = args.core or inferred_core

        eff_core_yaml = args.core_yaml
        if eff_core_yaml is None and isinstance(prev_data.get("core_yaml"), str):
            cand_cy = (REPO_ROOT / prev_data["core_yaml"]).resolve()
            if cand_cy.is_file():
                eff_core_yaml = cand_cy
        eff_core_isa = args.core_isa
        if eff_core_isa is None and isinstance(prev_data.get("core_isa"), list) and prev_data["core_isa"]:
            eff_core_isa = ",".join(str(x) for x in prev_data["core_isa"])

        try:
            core_cfg = load_core_config(target_core, eff_core_yaml, eff_core_isa)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        if args.verify_isa:
            if str(Path(__file__).resolve().parent) not in sys.path:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
            from isa_probe import print_probe_report, run_hardware_isa_probe  # noqa: PLC0415

            try:
                rep = run_hardware_isa_probe(core_cfg, jobs=args.jobs, sandbox_cfg=sandbox_cfg)
            except (FileNotFoundError, ValueError) as exc:
                print(f"[ERROR] 硬件 ISA 自动探针执行失败 ({core_cfg.name}): {exc}", file=sys.stderr)
                return 1
            print_probe_report(rep)
            if rep["status"] == "FAIL_MISMATCH":
                print("[ERROR] 硬件 ISA 自动探针发现 core.yaml 存在虚报扩展/特权级，终止重跑！", file=sys.stderr)
                return 1

        try:
            prev_results = [_deserialize_result(r) for r in prev_data["results"]]
        except (KeyError, TypeError, ValueError) as exc:
            print(f"[ERROR] results.json 中的结果条目格式损坏 ({prev_json_path}): {exc}", file=sys.stderr)
            return 1

        rerun_targets = list(
            dict.fromkeys(r.name for r in prev_results if r.status in (*FAIL_STATES, ST_SKIP_GATED))
        )
        if not rerun_targets:
            c_pass = sum(1 for r in prev_results if r.status == ST_PASS)
            c_skip = sum(1 for r in prev_results if r.status == ST_SKIP)
            print(
                f"[INFO] {safe_rel(prev_json_path)} 中无失败/超时/门禁跳过用例"
                f"（PASS={c_pass}, SKIP={c_skip}），无需重跑。"
            )
            return 0

        kept_cnt = len(prev_results) - len(rerun_targets)
        print(
            f"[INFO] --rerun-failed 从 {safe_rel(prev_json_path)} 检出 {len(rerun_targets)} 项待重跑用例: "
            f"{', '.join(rerun_targets)}（保留原有 {kept_cnt} 项 PASS/SKIP 结果）"
        )
        task_map = {doc["name"]: (yp, doc) for yp, doc in all_valid_tasks}
        schema_err_map = {r.name: r for r in all_schema_errors}
        rerun_tasks: list[tuple[Path, dict]] = []
        rerun_schema_errs: list[TestResult] = []
        missing_names: list[str] = []
        for tn in rerun_targets:
            if tn in task_map:
                rerun_tasks.append(task_map[tn])
            elif tn in schema_err_map:
                rerun_schema_errs.append(schema_err_map[tn])
            else:
                missing_names.append(tn)
        if missing_names:
            print(
                f"[ERROR] 以下待重跑用例在 {args.bench_dir} 中未找到: {missing_names}"
                "（如含外部隐藏测试，请同时传入 --extra-bench-dir）",
                file=sys.stderr,
            )
            return 1

        if args.out_root is not None:
            out_root = args.out_root.resolve()
        else:
            default_core_out = (REPO_ROOT / "build" / core_cfg.name).resolve()
            has_local_runs = any((prev_json_path.parent / r.name).is_dir() for r in prev_results)
            if prev_json_path.parent == default_core_out or has_local_runs or not default_core_out.is_dir():
                out_root = prev_json_path.parent.resolve()
            else:
                out_root = default_core_out
        json_path = args.json.resolve() if args.json is not None else prev_json_path
        csv_path = args.csv.resolve() if args.csv is not None else (prev_json_path.parent / "summary.csv")
        md_path = args.markdown.resolve() if args.markdown is not None else (prev_json_path.parent / "summary.md")

        # 若原报告记录了 suite_profile，尝试回载以便在刷新后的报告中保留组合元信息并对齐默认超时
        rerun_suite_cfg = suite_cfg
        if rerun_suite_cfg is None and isinstance(prev_data.get("suite_profile"), dict):
            sp_file = prev_data["suite_profile"].get("file")
            if sp_file:
                try:
                    rerun_suite_cfg = load_suite_config(str(sp_file))
                except Exception:
                    rerun_suite_cfg = None
        rerun_timeout = (
            args.timeout
            if args.timeout is not None
            else (
                rerun_suite_cfg.timeout_s
                if (rerun_suite_cfg is not None and rerun_suite_cfg.timeout_s is not None)
                else effective_timeout
            )
        )

        rerun_res, rerun_wall, rerun_gate = run_single_core(
            core_cfg,
            rerun_tasks,
            rerun_schema_errs,
            out_root,
            args.jobs,
            rerun_timeout,
            args.no_run,
            args.ibex_trace,
            gate_func=args.gate_func,
            mem_latency=args.mem_latency,
            mem_stall_seed=args.mem_stall_seed,
            mem_stall_max=args.mem_stall_max,
            opt_override=args.opt_override,
            sandbox_cfg=sandbox_cfg,
        )
        print_terminal_summary(core_cfg, rerun_res, rerun_wall, gate_info=rerun_gate)

        merged_map = {r.name: r for r in prev_results}
        for nr in rerun_res:
            merged_map[nr.name] = nr
        merged_results = sorted(merged_map.values(), key=lambda r: (SUITE_ORDER.get(r.suite, 99), r.name))

        recovered = [nr.name for nr in rerun_res if nr.status in (ST_PASS, ST_SKIP)]
        still_bad = [r.name for r in merged_results if r.status in (*FAIL_STATES, ST_SKIP_GATED)]
        prev_wall = float(prev_data.get("total_wall_s") or 0.0)
        rerun_summary = {
            "source_json": safe_rel(prev_json_path),
            "rerun_count": len(rerun_targets),
            "rerun_tests": rerun_targets,
            "recovered_tests": recovered,
            "remaining_failed_tests": still_bad,
            "rerun_wall_s": round(rerun_wall, 2),
        }
        merged_failed_func = sorted(r.name for r in merged_results if r.suite not in PERF_SUITES and r.status in FAIL_STATES)
        merged_gated_tests = sorted(r.name for r in merged_results if r.status == ST_SKIP_GATED)
        merged_gate = {
            "enabled": bool(args.gate_func or (prev_data.get("func_gate") or {}).get("enabled")),
            "blocked": len(merged_gated_tests) > 0,
            "passed": (len(merged_failed_func) == 0 and len(merged_gated_tests) == 0),
            "failed_func_tests": merged_failed_func,
            "skipped_perf_count": len(merged_gated_tests),
            "skipped_perf_tests": merged_gated_tests,
        }
        write_outputs(
            merged_results,
            core_cfg,
            round(prev_wall + rerun_wall, 2),
            json_path,
            csv_path,
            md_path,
            suite_cfg=rerun_suite_cfg,
            gate_info=merged_gate,
            rerun_summary=rerun_summary,
            sandbox_cfg=sandbox_cfg,
        )
        m_counts = {st: sum(1 for r in merged_results if r.status == st) for st in ALL_STATES}
        m_cert = evaluate_certification(merged_results, gate_info=merged_gate)
        print(
            f"\n[ OK ] 合并刷新完成 ({safe_rel(json_path)}): TOTAL={len(merged_results)} | "
            f"PASS={m_counts[ST_PASS]} SKIP={m_counts[ST_SKIP]} RECOVERED={len(recovered)} "
            f"REMAINING_BAD={len(still_bad)} | CERT={m_cert['status']}"
        )
        if json_path is not None:
            if not _maybe_record_history(json_path, board_hint="extreme" if args.board == "extreme" else None):
                return 1
        if not args.no_html and json_path is not None:
            html_out = (json_path.parent / "report.html") if args.html in (None, "AUTO") else Path(args.html).resolve()
            if str(Path(__file__).resolve().parent) not in sys.path:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
            from report import generate_report_file  # noqa: PLC0415

            cov_json = REPO_ROOT / "build" / "coverage_matrix.json"
            dyn_json = json_path.parent / "dynamic_profile.json"
            if not dyn_json.exists():
                dyn_json = REPO_ROOT / "build" / "dynamic_profile.json"
            hist_arg = args.history_file.resolve() if (not args.no_history and args.history_file.resolve().is_file()) else None
            generate_report_file(
                json_path,
                html_out,
                coverage_path=cov_json if cov_json.exists() else None,
                history_path=hist_arg,
                enable_history=not args.no_history,
                dynamic_profile_path=dyn_json if dyn_json.exists() else None,
                audience=args.report_audience,
            )
            print(f"[ OK ] 可视化报告已同步刷新: {safe_rel(html_out)}")
        return 0 if not still_bad else 1

    # 多核横向对比 / 打榜模式（支持 2..N 核及 --compare all）
    if args.compare:
        if args.compare.strip().lower() == "all":
            core_names = discover_all_cores(include_ablation=args.include_ablation)
        else:
            core_names = [x.strip() for x in args.compare.split(",") if x.strip()]
        if len(core_names) < 2:
            print("[ERROR] --compare 至少需要 2 个核名（例如 --compare ibex,neorv32,picorv32 或 --compare all）", file=sys.stderr)
            return 1
        try:
            cfgs = [load_core_config(cn) for cn in core_names]
        except (FileNotFoundError, ValueError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        if args.track:
            wanted_tracks = {t.strip().upper() for t in args.track.split(",") if t.strip()}
            cfgs = [
                c for c in cfgs
                if c.isa_track.upper() in wanted_tracks
                or c.isa_profile.upper() in wanted_tracks
                or c.isa_base.upper() in wanted_tracks
                or c.standard_isa_class.upper() in wanted_tracks
            ]
            if not cfgs:
                print(f"[ERROR] --track {args.track} 未匹配到任何参评核", file=sys.stderr)
                return 1
            if len(cfgs) < 2:
                print(
                    f"[WARN] --track {args.track} 仅匹配到 1 个核 ({cfgs[0].name}[{cfgs[0].isa_profile}])，自动切换为单核模式输出。"
                )
                core_cfg = cfgs[0]
                if args.verify_isa:
                    if str(Path(__file__).resolve().parent) not in sys.path:
                        sys.path.insert(0, str(Path(__file__).resolve().parent))
                    from isa_probe import print_probe_report, run_hardware_isa_probe  # noqa: PLC0415

                    try:
                        rep = run_hardware_isa_probe(core_cfg, jobs=args.jobs, sandbox_cfg=sandbox_cfg)
                    except (FileNotFoundError, ValueError) as exc:
                        print(f"[ERROR] 硬件 ISA 自动探针执行失败 ({core_cfg.name}): {exc}", file=sys.stderr)
                        return 1
                    print_probe_report(rep)
                    if rep["status"] == "FAIL_MISMATCH":
                        print("[ERROR] 硬件 ISA 自动探针发现 core.yaml 存在虚报扩展/特权级，终止评测！", file=sys.stderr)
                        return 1
                out_root = (args.out_root or (REPO_ROOT / "build" / core_cfg.name)).resolve()
                results, total_wall, gate_info = run_single_core(
                    core_cfg, tasks, schema_errors, out_root, args.jobs, effective_timeout, args.no_run, args.ibex_trace,
                    gate_func=args.gate_func,
                    mem_latency=args.mem_latency,
                    mem_stall_seed=args.mem_stall_seed,
                    mem_stall_max=args.mem_stall_max,
                    opt_override=args.opt_override,
                    sandbox_cfg=sandbox_cfg,
                )
                print_terminal_summary(core_cfg, results, total_wall, gate_info=gate_info)
                write_outputs(
                    results, core_cfg, total_wall,
                    out_root / "results.json", out_root / "summary.csv", out_root / "summary.md",
                    suite_cfg=suite_cfg,
                    gate_info=gate_info,
                    sandbox_cfg=sandbox_cfg,
                )
                bad = [r for r in results if r.status not in (ST_PASS, ST_SKIP)]
                return 0 if not bad else 1

        if args.verify_isa:
            if str(Path(__file__).resolve().parent) not in sys.path:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
            from isa_probe import print_probe_report, run_hardware_isa_probe  # noqa: PLC0415

            probe_failed = False
            for cfg in cfgs:
                try:
                    rep = run_hardware_isa_probe(cfg, jobs=args.jobs, sandbox_cfg=sandbox_cfg)
                except (FileNotFoundError, ValueError) as exc:
                    print(f"[ERROR] 硬件 ISA 自动探针执行失败 ({cfg.name}): {exc}", file=sys.stderr)
                    return 1
                print_probe_report(rep)
                if rep["status"] == "FAIL_MISMATCH":
                    probe_failed = True
            if probe_failed:
                print("[ERROR] 硬件 ISA 自动探针发现 core.yaml 存在虚报扩展/特权级，终止打榜！", file=sys.stderr)
                return 1

        all_res: list[list[TestResult]] = []
        all_gates: list[dict] = []
        any_bad = False
        for cfg in cfgs:
            out_root = REPO_ROOT / "build" / cfg.name
            res, wall, ginfo = run_single_core(
                cfg, tasks, schema_errors, out_root, args.jobs, effective_timeout, args.no_run, args.ibex_trace,
                gate_func=args.gate_func,
                mem_latency=args.mem_latency,
                mem_stall_seed=args.mem_stall_seed,
                mem_stall_max=args.mem_stall_max,
                opt_override=args.opt_override,
                sandbox_cfg=sandbox_cfg,
            )
            print_terminal_summary(cfg, res, wall, gate_info=ginfo)
            write_outputs(
                res,
                cfg,
                wall,
                out_root / "results.json",
                out_root / "summary.csv",
                out_root / "summary.md",
                suite_cfg=suite_cfg,
                gate_info=ginfo,
                sandbox_cfg=sandbox_cfg,
            )
            if args.provenance:
                try:
                    emit_core_provenance(
                        cfg,
                        out_root,
                        out_root / "results.json",
                        snapshot_dir=args.snapshot_dir,
                        strict=args.provenance_strict,
                    )
                except Exception as exc:  # noqa: BLE001
                    print(f"[ERROR] 场景 A 溯源生成失败 ({cfg.name}): {exc}", file=sys.stderr)
                    return 1
            all_res.append(res)
            all_gates.append(ginfo)
            if any(r.status not in (ST_PASS, ST_SKIP) for r in res):
                any_bad = True

        md_text, cmp_json = build_comparison_report(
            cfgs, all_res, suite_cfg=suite_cfg, gate_infos=all_gates, sandbox_cfg=sandbox_cfg
        )
        print_terminal_comparison(cfgs, all_res, cmp_json=cmp_json)

        stem = (
            f"compare_{'_vs_'.join(c.name for c in cfgs)}"
            if len(cfgs) <= 4
            else f"compare_all_{len(cfgs)}cores"
        )
        cmp_md_path = args.compare_md or (REPO_ROOT / "build" / f"{stem}.md")
        cmp_json_path = args.compare_json or (REPO_ROOT / "build" / f"{stem}.json")
        cmp_md_path.parent.mkdir(parents=True, exist_ok=True)
        cmp_md_path.write_text(md_text, encoding="utf-8", newline="\n")
        cmp_json_path.write_text(json.dumps(cmp_json, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        print(f"\n[ OK ] 对比报告已生成: {safe_rel(cmp_md_path)}  |  {safe_rel(cmp_json_path)}")
        if not _maybe_record_history(cmp_json_path, board_hint="extreme" if args.board == "extreme" else None):
            return 1
        if not args.no_html:
            html_out = (REPO_ROOT / "build" / "report.html") if args.html in (None, "AUTO") else Path(args.html)
            if str(Path(__file__).resolve().parent) not in sys.path:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
            from report import generate_report_file  # noqa: PLC0415

            cov_json = REPO_ROOT / "build" / "coverage_matrix.json"
            cov_arg = cov_json if cov_json.exists() else None
            global_dyn = REPO_ROOT / "build" / "dynamic_profile.json"
            global_dyn_arg = global_dyn if global_dyn.exists() else None
            hist_arg = args.history_file.resolve() if (not args.no_history and args.history_file.resolve().is_file()) else None
            for cfg in cfgs:
                per_core_json = REPO_ROOT / "build" / cfg.name / "results.json"
                if per_core_json.exists():
                    core_dyn = REPO_ROOT / "build" / cfg.name / "dynamic_profile.json"
                    generate_report_file(
                        per_core_json,
                        REPO_ROOT / "build" / cfg.name / "report.html",
                        coverage_path=cov_arg,
                        history_path=hist_arg,
                        enable_history=not args.no_history,
                        dynamic_profile_path=core_dyn if core_dyn.exists() else global_dyn_arg,
                        audience=args.report_audience,
                    )
            generate_report_file(
                cmp_json_path,
                html_out,
                coverage_path=cov_arg,
                history_path=hist_arg,
                enable_history=not args.no_history,
                dynamic_profile_path=global_dyn_arg,
                audience=args.report_audience,
            )
            print(f"[ OK ] 可视化报告已生成: {safe_rel(html_out)}（并同步刷新各核 build/<core>/report.html）")
        return 0 if not any_bad else 1

    # 单核运行模式
    try:
        core_cfg = load_core_config(args.core or "picorv32", args.core_yaml, args.core_isa)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if args.verify_isa:
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        from isa_probe import print_probe_report, run_hardware_isa_probe  # noqa: PLC0415

        try:
            rep = run_hardware_isa_probe(core_cfg, jobs=args.jobs, sandbox_cfg=sandbox_cfg)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[ERROR] 硬件 ISA 自动探针执行失败 ({core_cfg.name}): {exc}", file=sys.stderr)
            return 1
        print_probe_report(rep)
        if rep["status"] == "FAIL_MISMATCH":
            print("[ERROR] 硬件 ISA 自动探针发现 core.yaml 存在虚报扩展/特权级，终止评测！", file=sys.stderr)
            return 1

    out_root = (args.out_root or (REPO_ROOT / "build" / core_cfg.name)).resolve()
    json_path = args.json.resolve() if args.json is not None else (out_root / "results.json")
    csv_path = args.csv.resolve() if args.csv is not None else (out_root / "summary.csv")
    md_path = args.markdown.resolve() if args.markdown is not None else (out_root / "summary.md")

    results, total_wall, gate_info = run_single_core(
        core_cfg, tasks, schema_errors, out_root, args.jobs, effective_timeout, args.no_run, args.ibex_trace,
        gate_func=args.gate_func,
        mem_latency=args.mem_latency,
        mem_stall_seed=args.mem_stall_seed,
        mem_stall_max=args.mem_stall_max,
        opt_override=args.opt_override,
        sandbox_cfg=sandbox_cfg,
    )
    print_terminal_summary(core_cfg, results, total_wall, gate_info=gate_info)
    write_outputs(
        results,
        core_cfg,
        total_wall,
        json_path,
        csv_path,
        md_path,
        suite_cfg=suite_cfg,
        gate_info=gate_info,
        sandbox_cfg=sandbox_cfg,
    )
    if args.provenance:
        try:
            emit_core_provenance(
                core_cfg,
                out_root,
                json_path,
                snapshot_dir=args.snapshot_dir,
                strict=args.provenance_strict,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] 场景 A 溯源生成失败 ({core_cfg.name}): {exc}", file=sys.stderr)
            return 1
    if json_path is not None:
        if not _maybe_record_history(json_path, board_hint="extreme" if args.board == "extreme" else None):
            return 1
    if not args.no_html and json_path is not None:
        html_out = (out_root / "report.html") if args.html in (None, "AUTO") else Path(args.html)
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        from report import generate_report_file  # noqa: PLC0415

        cov_json = REPO_ROOT / "build" / "coverage_matrix.json"
        dyn_json = out_root / "dynamic_profile.json"
        if not dyn_json.exists():
            dyn_json = REPO_ROOT / "build" / "dynamic_profile.json"
        hist_arg = args.history_file.resolve() if (not args.no_history and args.history_file.resolve().is_file()) else None
        generate_report_file(
            json_path,
            html_out,
            coverage_path=cov_json if cov_json.exists() else None,
            history_path=hist_arg,
            enable_history=not args.no_history,
            dynamic_profile_path=dyn_json if dyn_json.exists() else None,
            audience=args.report_audience,
        )
        print(f"[ OK ] 可视化报告已生成: {safe_rel(html_out)}")

    bad = [r for r in results if r.status not in (ST_PASS, ST_SKIP)]
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
