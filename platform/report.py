#!/usr/bin/env python3
"""RISC-V 评测平台离线交互式可视化报告生成器 (report.py)

功能：
  1. 支持双核横向对比模式（读取 build/compare_<a>_vs_<b>.json）与单核模式（读取 results.json）；
  2. 自动融合 cores/<core>/core.yaml 规格元数据、build/coverage_matrix.json 静态指令覆盖数据
     以及失败用例的真实仿真日志片段；
  3. 零外部 CDN 依赖，生成完全自包含的单文件交互式 HTML 报告（内嵌响应式 SVG 图表、
     54 指令 × 4 层静态覆盖热力图、10 维微架构压力分布、失败诊断面板与可筛选/排序明细表）。

用法示例：
  python3 platform/report.py
  python3 platform/report.py --compare-json build/compare_ibex_vs_picorv32.json -o build/report.html
  python3 platform/report.py --results-json build/ibex/results.json -o build/ibex/report.html
"""

from __future__ import annotations

import argparse
import html
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None

PLATFORM_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLATFORM_DIR.parent
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

from isa_coverage import RV32I_GROUPS, RV32M_ALL, ZICSR_ALL  # noqa: E402

STATUS_ORDER = [
    "PASS",
    "FAIL_WRONG_RESULT",
    "FAIL_COMPILE",
    "FAIL_SIM_ERROR",
    "TIMEOUT",
    "SKIP_INCOMPATIBLE",
    "SKIP_FUNC_GATE",
]

DIM_LABELS = {
    "alu": "ALU 算术逻辑",
    "mul_div": "乘除法 (RV32M)",
    "load_store": "访存 (Load/Store)",
    "branch": "条件分支",
    "csr": "CSR / 特权系统",
    "hazard_data": "数据冒险 (RAW)",
    "hazard_load_use": "Load-Use 停顿",
    "hazard_control": "控制冒险 / 冲刷",
    "corner_case": "边界与异常",
    "real_workload": "真实综合负载",
}

LAYER_META = [
    ("isa", "ISA 合规层 (riscv-tests)", 20),
    ("coremark", "工业基准层 (CoreMark)", 3),
    ("embench", "嵌入式内核层 (Embench-IoT)", 17),
    ("riscv_bench", "经典性能集 (riscv-tests/benchmarks)", 5),
    ("perf_micro", "性能微基准 (perf_micro)", 4),
    ("custom", "自编合规专项 (Custom)", 11),
]


def safe_rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _parse_simple_core_yaml(text: str) -> dict[str, Any]:
    """当系统 Python 未安装 PyYAML 时的轻量 core.yaml 解析兜底。"""
    doc: dict[str, Any] = {"microarch": {}, "isa": {}, "sim": {}, "metrics_support": {}, "source": {}}
    section = ""
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0 and stripped.endswith(":"):
            section = stripped[:-1].strip()
            continue
        if ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if val.startswith("[") and val.endswith("]"):
            parsed: Any = [x.strip().strip('"').strip("'") for x in val[1:-1].split(",") if x.strip()]
        else:
            parsed = val
        if indent == 0:
            doc[key] = parsed
        elif indent == 2 and section in doc and isinstance(doc[section], dict):
            doc[section][key] = parsed
    return doc


CANONICAL_STD_EXTS = ("I", "E", "M", "A", "F", "D", "C", "B")
PRIV_MODE_ORDER = ("M", "S", "U")


def derive_isa_base(xlen: int, extensions: list[str] | set[str]) -> str:
    ext_set = set(extensions)
    letters = "".join(e for e in CANONICAL_STD_EXTS if e in ext_set) or "I"
    return f"RV{xlen}{letters}"


def derive_isa_profile(xlen: int, extensions: list[str] | set[str], priv_modes: list[str] | None = None) -> str:
    _ = priv_modes
    return derive_isa_base(xlen, extensions)


def derive_standard_isa_class(xlen: int, extensions: list[str] | set[str]) -> str:
    ext_set = set(extensions)
    has_m = "M" in ext_set
    has_c = "C" in ext_set
    if has_m and has_c:
        return f"RV{xlen}IMC"
    if has_m:
        return f"RV{xlen}IM"
    if has_c:
        return f"RV{xlen}IC"
    return f"RV{xlen}I"


def load_isa_probe_meta(core_name: str) -> dict[str, Any] | None:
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


def load_provenance_meta(core_name: str, source_dir: Path | None = None) -> dict[str, Any] | None:
    try:
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        from provenance import load_provenance_summary  # noqa: PLC0415

        if source_dir is not None:
            cand = load_provenance_summary(core_name, build_dir=source_dir)
            if cand is not None:
                return cand
        return load_provenance_summary(core_name)
    except Exception:
        return None


def load_core_meta(core_name: str) -> dict[str, Any]:
    """读取 cores/<core>/core.yaml，缺失时返回最小占位字典。"""
    yaml_path = REPO_ROOT / "cores" / core_name / "core.yaml"
    probe_meta = load_isa_probe_meta(core_name)
    prov_meta = load_provenance_meta(core_name)
    if not yaml_path.exists():
        return {
            "name": core_name,
            "display_name": core_name,
            "role": "standard",
            "description": "",
            "architecture": "-",
            "language": "-",
            "xlen": 32,
            "extensions": [],
            "priv_modes": [],
            "isa_base": "RV32I",
            "isa_profile": "RV32I",
            "isa_track": "RV32I",
            "standard_isa_class": "RV32I",
            "bus_protocol": "",
            "has_cache": False,
            "cache_label": "无 Cache",
            "cache": {"has_cache": False, "icache_kb": 0.0, "dcache_kb": 0.0, "policy": "none", "label": "无 Cache"},
            "isa_probe": probe_meta,
            "provenance_attestation": prov_meta,
            "backend": "-",
            "log_file": "",
            "cycles_source": "-",
            "instret_source": "-",
            "upstream": "",
            "license": "",
        }
    raw_text = yaml_path.read_text(encoding="utf-8")
    doc = (yaml.safe_load(raw_text) if yaml is not None else _parse_simple_core_yaml(raw_text)) or {}
    micro = doc.get("microarch") or {}
    isa = doc.get("isa") or {}
    sim = doc.get("sim") or {}
    metrics = doc.get("metrics_support") or {}
    source = doc.get("source") or {}
    xlen = int(isa.get("xlen") or 32)
    exts = sorted(isa.get("extensions") or [])
    priv_modes = list(isa.get("priv_modes") or [])
    isa_base = derive_isa_base(xlen, exts)
    isa_profile = derive_isa_profile(xlen, exts, priv_modes)
    isa_track = isa.get("track") or isa_profile
    standard_isa_class = derive_standard_isa_class(xlen, exts)
    cache_raw = micro.get("cache") if isinstance(micro, dict) else None
    params_map = micro.get("params") or {}
    if isinstance(cache_raw, dict):
        ic_kb = float(cache_raw.get("icache_kb") or 0)
        dc_kb = float(cache_raw.get("dcache_kb") or 0)
        has_cache = bool(cache_raw.get("has_cache")) if "has_cache" in cache_raw else (ic_kb > 0 or dc_kb > 0)
        cache_policy = str(cache_raw.get("policy") or ("none" if not has_cache else "other"))
        cache_label = str(cache_raw.get("label") or ("无 Cache" if not has_cache else "含 Cache"))
    elif (params_map.get("iCacheSize") or 0) > 0 or (params_map.get("dCacheSize") or 0) > 0:
        ic_kb = float(params_map.get("iCacheSize") or 0) / 1024.0
        dc_kb = float(params_map.get("dCacheSize") or 0) / 1024.0
        has_cache = True
        cache_policy = "other"
        parts = ([f"{ic_kb:g}KB I$"] if ic_kb > 0 else []) + ([f"{dc_kb:g}KB D$"] if dc_kb > 0 else [])
        cache_label = " + ".join(parts)
    else:
        ic_kb, dc_kb, has_cache, cache_policy, cache_label = 0.0, 0.0, False, "none", "无 Cache"
    cache_obj = {
        "has_cache": has_cache,
        "icache_kb": ic_kb,
        "dcache_kb": dc_kb,
        "policy": cache_policy,
        "label": cache_label,
    }
    return {
        "name": doc.get("name", core_name),
        "display_name": doc.get("display_name", core_name),
        "role": doc.get("role", "standard"),
        "description": doc.get("description", ""),
        "architecture": micro.get("architecture", "-"),
        "language": micro.get("language", "-"),
        "bus_protocol": str(micro.get("bus_protocol", "")),
        "params": params_map,
        "has_cache": has_cache,
        "cache_label": cache_label,
        "cache": cache_obj,
        "xlen": xlen,
        "extensions": exts,
        "priv_modes": priv_modes,
        "default_march": isa.get("default_march", ""),
        "isa_base": isa_base,
        "isa_profile": isa_profile,
        "isa_track": isa_track,
        "standard_isa_class": standard_isa_class,
        "isa_probe": probe_meta,
        "provenance_attestation": prov_meta,
        "backend": sim.get("backend", "-"),
        "log_file": sim.get("log_file", ""),
        "cycles_source": metrics.get("cycles_source", "-"),
        "instret_source": metrics.get("instret_source", "-"),
        "upstream": source.get("upstream", ""),
        "license": source.get("license", ""),
    }


def read_log_excerpt(
    core_name: str, test_name: str, log_file: str, max_lines: int = 28
) -> dict[str, str] | None:
    """尝试读取非 PASS 用例对应的仿真日志末尾片段，用于失败诊断展示。"""
    candidates: list[Path] = []
    if log_file:
        candidates.append(REPO_ROOT / "build" / core_name / test_name / "run" / log_file)
        candidates.append(REPO_ROOT / "build" / test_name / "run" / log_file)
    for fallback_name in ("picorv32_sim.log", "ibex_simple_system.log", "neorv32_sim.log", "vexriscv_sim.log", "sim.log"):
        candidates.append(REPO_ROOT / "build" / core_name / test_name / "run" / fallback_name)
    build_root_res = (REPO_ROOT / "build").resolve()
    for p in candidates:
        if not p.is_symlink() and p.exists() and p.is_file():
            try:
                if not p.resolve().is_relative_to(build_root_res):
                    continue
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                tail = lines[-max_lines:]
                return {
                    "path": safe_rel(p),
                    "content": "\n".join(tail),
                }
            except OSError:
                return None
    return None


def compute_geomean(values: list[float]) -> float | None:
    pos = [v for v in values if v is not None and v > 0]
    if not pos:
        return None
    return round(math.exp(sum(math.log(v) for v in pos) / len(pos)), 3)


def discover_default_input() -> tuple[str, Path]:
    """按最新修改时间自动发现最新的对比或单核结果 JSON。"""
    build_dir = REPO_ROOT / "build"
    compares = sorted(
        build_dir.glob("compare_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if compares:
        return "compare", compares[0]
    singles = [
        p
        for p in [*build_dir.glob("*/results.json"), build_dir / "results.json"]
        if p.exists() and p.is_file()
    ]
    singles.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if singles:
        return "single", singles[0]
    raise FileNotFoundError(
        "未在 build/ 找到 compare_*.json 或 results.json，请先运行 platform/runner.py 或手动传入路径。"
    )


def load_coverage_payload(cov_path: Path | None) -> dict[str, Any] | None:
    if cov_path is None or not cov_path.exists():
        return None
    raw = json.loads(cov_path.read_text(encoding="utf-8"))
    isa_groups: list[dict[str, Any]] = []
    for gname, insts in RV32I_GROUPS.items():
        isa_groups.append({"group": gname, "isa": "RV32I", "instructions": insts})
    isa_groups.append({"group": "乘除扩展 (RV32M)", "isa": "RV32M", "instructions": RV32M_ALL})
    isa_groups.append({"group": "CSR 扩展 (Zicsr)", "isa": "Zicsr", "instructions": ZICSR_ALL})

    program_meta: dict[str, dict[str, Any]] = {}
    for p in raw.get("programs", []):
        program_meta[p["name"]] = {
            "layer": p.get("layer", ""),
            "requires": p.get("requires", []),
            "dimensions": p.get("dimensions", []),
            "total_insts": p.get("total_insts", 0),
            "rvc_insts": p.get("rvc_insts", 0),
            "rv32i_hit": p.get("rv32i_hit", 0),
            "rv32m_hit": p.get("rv32m_hit", 0),
            "zicsr_hit": p.get("zicsr_hit", 0),
        }

    return {
        "source_path": safe_rel(cov_path),
        "program_count": raw.get("program_count", 0),
        "layers": raw.get("layers", {}),
        "total": raw.get("total", {}),
        "dimensions": raw.get("dimensions", {}),
        "dim_labels": DIM_LABELS,
        "layer_meta": [
            {"key": k, "label": lbl, "expected": cnt} for k, lbl, cnt in LAYER_META
        ],
        "isa_groups": isa_groups,
        "program_meta": program_meta,
    }


def load_test_yaml_fallback_meta() -> dict[str, dict[str, Any]]:
    """当未提供 coverage_matrix.json 时，直接从 bench/**/test.yaml 读取 requires/dimensions。"""
    meta: dict[str, dict[str, Any]] = {}
    bench_root = REPO_ROOT / "bench"
    if not bench_root.exists() or yaml is None:
        return meta
    for yp in sorted(bench_root.rglob("test.yaml")):
        try:
            doc = yaml.safe_load(yp.read_text(encoding="utf-8")) or {}
            name = doc.get("name")
            if name:
                meta[name] = {
                    "requires": (doc.get("isa") or {}).get("requires", []),
                    "dimensions": (doc.get("coverage") or {}).get("dimensions", []),
                }
        except Exception:
            continue
    return meta


DEFAULT_HISTORY_PATH = REPO_ROOT / "history" / "leaderboard_history.jsonl"
DEFAULT_DYNAMIC_PROFILE_PATH = REPO_ROOT / "build" / "dynamic_profile.json"
DYNPROF_CATEGORIES: tuple[str, ...] = ("ALU", "LSU", "Branch", "MulDiv", "System", "Other")
VALID_AUDIENCES: tuple[str, ...] = ("contestant", "maintainer")


def _resolve_dynamic_profile_path(
    explicit_path: Path | None,
    source_dir: Path | None,
    enable_dynamic_profile: bool = True,
) -> Path | None:
    if not enable_dynamic_profile:
        return None
    if explicit_path is not None:
        return explicit_path if explicit_path.is_file() else None
    if source_dir is not None:
        cand = source_dir / "dynamic_profile.json"
        if cand.is_file():
            return cand
    if DEFAULT_DYNAMIC_PROFILE_PATH.is_file():
        return DEFAULT_DYNAMIC_PROFILE_PATH
    return None


def load_dynamic_profile_payload(dyn_path: Path | None) -> dict[str, Any] | None:
    """加载 动态指令执行画像 JSON（强制执行 防泄密兜底：剥离任何隐藏单题明细）。"""
    if dyn_path is None or not dyn_path.is_file():
        return None
    try:
        raw = json.loads(dyn_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    raw_tracks = raw.get("tracks") or []
    raw_progs = raw.get("programs") or []
    if not raw_tracks and not raw_progs:
        return None

    def _norm_cats(obj: Any) -> dict[str, dict[str, Any]]:
        src = obj if isinstance(obj, dict) else {}
        out: dict[str, dict[str, Any]] = {}
        for cat in DYNPROF_CATEGORIES:
            entry = src.get(cat) or {}
            out[cat] = {
                "count": int(entry.get("count") or 0),
                "pct": round(float(entry.get("pct") or 0.0), 2),
            }
        return out

    tracks_clean: list[dict[str, Any]] = []
    for tr in raw_tracks:
        if not isinstance(tr, dict):
            continue
        sc_raw = tr.get("static_categories")
        mp_raw = tr.get("macro_avg_pct")
        tracks_clean.append(
            {
                "track": str(tr.get("track") or ""),
                "label": str(tr.get("label") or tr.get("track") or ""),
                "program_count": int(tr.get("program_count") or 0),
                "total_retired": int(tr.get("total_retired") or tr.get("matched_retired") or 0),
                "matched_retired": int(tr.get("matched_retired") or 0),
                "unmatched_retired": int(tr.get("unmatched_retired") or 0),
                "rvc_count": int(tr.get("rvc_count") or 0),
                "rvc_pct": round(float(tr.get("rvc_pct") or 0.0), 2),
                "macro_rvc_pct": round(float(tr.get("macro_rvc_pct") or 0.0), 2) if mp_raw else None,
                "categories": _norm_cats(tr.get("categories")),
                "macro_avg_pct": (
                    {cat: round(float(mp_raw.get(cat) or 0.0), 2) for cat in DYNPROF_CATEGORIES}
                    if isinstance(mp_raw, dict)
                    else None
                ),
                "static_categories": _norm_cats(sc_raw) if isinstance(sc_raw, dict) else None,
            }
        )

    # 纵深防泄密：HTML 报告绝不允许嵌入任何 visibility == "hidden" 的单题明细或热点
    progs_clean: list[dict[str, Any]] = []
    for p in raw_progs:
        if not isinstance(p, dict):
            continue
        if str(p.get("visibility") or "public").lower() == "hidden":
            continue
        sc_raw = p.get("static_categories")
        top_raw = p.get("top_mnemonics") or []
        top_clean = [
            {
                "mnemonic": str(t.get("mnemonic") or ""),
                "category": str(t.get("category") or ""),
                "count": int(t.get("count") or 0),
                "pct": round(float(t.get("pct") or 0.0), 2),
            }
            for t in top_raw[:5]
            if isinstance(t, dict)
        ]
        progs_clean.append(
            {
                "name": str(p.get("name") or ""),
                "suite": str(p.get("suite") or ""),
                "source": str(p.get("source") or raw.get("source_mode") or "pc_hist"),
                "matched_retired": int(p.get("matched_retired") or 0),
                "unmatched_retired": int(p.get("unmatched_retired") or 0),
                "static_total": int(p["static_total"]) if p.get("static_total") is not None else None,
                "rvc_pct": round(float(p.get("rvc_pct") or 0.0), 2),
                "static_rvc_pct": (
                    round(float(p["static_rvc_pct"]), 2) if p.get("static_rvc_pct") is not None else None
                ),
                "categories": _norm_cats(p.get("categories")),
                "static_categories": _norm_cats(sc_raw) if isinstance(sc_raw, dict) else None,
                "top_mnemonics": top_clean,
            }
        )

    return {
        "source_path": safe_rel(dyn_path),
        "generated_at": str(raw.get("generated_at") or ""),
        "core": str(raw.get("core") or "unknown"),
        "source_mode": str(raw.get("source_mode") or "pc_hist"),
        "benchmark_tiers_seen": [str(t) for t in (raw.get("benchmark_tiers_seen") or [])],
        "total_programs": int(raw.get("total_programs") or len(progs_clean)),
        "public_count": int(raw.get("public_count") or len(progs_clean)),
        "hidden_count": int(raw.get("hidden_count") or 0),
        "skipped_count": int(raw.get("skipped_count") or 0),
        "failed_count": int(raw.get("failed_count") or 0),
        "unmatched_total": int(raw.get("unmatched_total") or 0),
        "hidden_names_redacted": True,
        "categories_order": list(DYNPROF_CATEGORIES),
        "tracks": tracks_clean,
        "programs": progs_clean,
    }


def load_history_payload(
    history_path: Path | None,
    *,
    max_snapshots: int = 120,
) -> dict[str, Any] | None:
    """加载 history/leaderboard_history.jsonl 并构造前端「历史演进」页签紧凑负载（文件不存在时静默返回 None）。"""
    eff_path = history_path if history_path is not None else DEFAULT_HISTORY_PATH
    if not eff_path.is_file():
        return None
    try:
        from history import build_history_report_payload  # noqa: PLC0415

        return build_history_report_payload(
            history_path=eff_path,
            max_snapshots=max_snapshots,
            include_tests=True,
        )
    except Exception:
        return None


def synthesize_report_input_from_history(
    history_path: Path,
    *,
    snapshot_selector: str = "latest",
    prefer_compare: bool = False,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """直接从不可变历史账本还原单核或对比报告输入 JSON（供 GitHub Pages 零 build/ 产物静态发布使用）。"""
    from history import load_history, resolve_snapshot  # noqa: PLC0415

    records = load_history(history_path)
    if not records:
        raise FileNotFoundError(f"历史账本为空，无法生成静态榜单: {history_path}")

    if snapshot_selector.strip().lower() == "latest" and prefer_compare:
        cmp_recs = [r for r in records if r.get("mode") == "compare"]
        rec = cmp_recs[-1] if cmp_recs else records[-1]
    else:
        rec = resolve_snapshot(records, snapshot_selector)

    mode = rec["mode"]
    cores_list = rec.get("cores") or []
    tests_map = rec.get("tests") or {}
    fairness = rec.get("fairness") or {}
    suite_obj = rec.get("suite") or {}

    if mode == "single":
        c0 = cores_list[0]
        cn = c0["core"]
        tmap = tests_map.get(cn) or {}
        results = []
        for tname in sorted(tmap.keys()):
            tm = tmap[tname]
            is_hid = tm.get("visibility") == "hidden"
            st = tm.get("status", "PASS")
            results.append(
                {
                    "name": tname,
                    "suite": tm.get("suite", "custom"),
                    "visibility": "hidden" if is_hid else "public",
                    "rel_dir": f"<hidden>/{tname}" if is_hid else "",
                    "status": st,
                    "reason": (
                        "hidden test failed (details redacted)"
                        if (is_hid and st not in ("PASS", "SKIP_INCOMPATIBLE", "SKIP_FUNC_GATE"))
                        else ""
                    ),
                    "cycles": tm.get("cycles"),
                    "instret": tm.get("instret"),
                    "cpi": tm.get("cpi"),
                    "time_100mhz_us": round(tm["cycles"] / 100.0, 2) if tm.get("cycles") is not None else None,
                    "text_bytes": tm.get("text_bytes"),
                    "score": str(tm["score"]) if tm.get("score") is not None else None,
                    "bus_wait_cycles": tm.get("bus_wait_cycles"),
                }
            )
        cnts = c0.get("counts") or {}
        vis = c0.get("visibility") or {}
        single_data = {
            "generated_at": rec.get("source_generated_at") or rec.get("recorded_at"),
            "core": cn,
            "display_name": c0.get("display_name") or cn,
            "architecture": c0.get("architecture") or "",
            "isa_base": c0.get("isa_base") or "",
            "isa_profile": c0.get("isa_profile") or "",
            "isa_track": c0.get("isa_track") or "",
            "isa_probe": {"status": c0["isa_probe_status"]} if c0.get("isa_probe_status") else None,
            "suite_profile": suite_obj if suite_obj.get("name") else None,
            "certification": {
                "status": c0.get("certification", "UNVERIFIED"),
                "eligible_for_rank": bool(c0.get("eligible_for_rank", True)),
                "gate_blocked": bool(c0.get("gate_blocked", False)),
                "func_compat_rate_pct": c0.get("compliance_score"),
            },
            "visibility_summary": {
                "has_hidden": bool(vis.get("has_hidden", False)),
                "public": {
                    "total": vis.get("public_total_count", 0),
                    "pass": vis.get("public_pass_count", 0),
                    "fail": max(0, int(vis.get("public_total_count", 0)) - int(vis.get("public_pass_count", 0))),
                    "compat_pass_rate_pct": vis.get("public_compliance_score"),
                },
                "hidden": {
                    "total": vis.get("hidden_total_count", 0),
                    "pass": vis.get("hidden_pass_count", 0),
                    "fail": max(0, int(vis.get("hidden_total_count", 0)) - int(vis.get("hidden_pass_count", 0))),
                    "compat_pass_rate_pct": vis.get("hidden_compliance_score"),
                },
            },
            "counts": {
                "PASS": cnts.get("pass", 0),
                "FAIL_WRONG_RESULT": cnts.get("fail", 0),
                "SKIP_INCOMPATIBLE": cnts.get("skip", 0),
                "SKIP_FUNC_GATE": cnts.get("gated", 0),
            },
            "results": results,
        }
        return "single", single_data, rec

    # compare mode synthesis
    core_names = [c["core"] for c in cores_list]
    baseline = rec.get("baseline") or core_names[0]
    if baseline in core_names and core_names[0] != baseline:
        core_names.remove(baseline)
        core_names.insert(0, baseline)

    all_test_names = sorted({tn for cn in core_names for tn in (tests_map.get(cn) or {}).keys()})
    rows: list[dict[str, Any]] = []
    for tname in all_test_names:
        first_m = next((tests_map[cn][tname] for cn in core_names if tname in (tests_map.get(cn) or {})), {})
        t_vis = first_m.get("visibility", "public")
        row_obj: dict[str, Any] = {
            "name": tname,
            "suite": first_m.get("suite", "custom"),
            "visibility": t_vis,
        }
        base_m = (tests_map.get(baseline) or {}).get(tname) or {}
        base_cyc = base_m.get("cycles") if base_m.get("status") == "PASS" else None
        ratios: dict[str, float | None] = {}
        for cn in core_names:
            tm = (tests_map.get(cn) or {}).get(tname)
            if not tm:
                row_obj[cn] = {"name": tname, "suite": row_obj["suite"], "visibility": t_vis, "status": "SKIP_INCOMPATIBLE", "reason": ""}
                ratios[cn] = None
                continue
            is_hid = tm.get("visibility") == "hidden" or t_vis == "hidden"
            st = tm.get("status", "PASS")
            row_obj[cn] = {
                "name": tname,
                "suite": tm.get("suite", row_obj["suite"]),
                "visibility": "hidden" if is_hid else "public",
                "rel_dir": f"<hidden>/{tname}" if is_hid else "",
                "status": st,
                "reason": (
                    "hidden test failed (details redacted)"
                    if (is_hid and st not in ("PASS", "SKIP_INCOMPATIBLE", "SKIP_FUNC_GATE"))
                    else ""
                ),
                "cycles": tm.get("cycles"),
                "instret": tm.get("instret"),
                "cpi": tm.get("cpi"),
                "time_100mhz_us": round(tm["cycles"] / 100.0, 2) if tm.get("cycles") is not None else None,
                "text_bytes": tm.get("text_bytes"),
                "score": str(tm["score"]) if tm.get("score") is not None else None,
                "bus_wait_cycles": tm.get("bus_wait_cycles"),
            }
            if cn == baseline:
                ratios[cn] = 1.0 if (st == "PASS" and tm.get("cycles")) else None
            elif st == "PASS" and tm.get("cycles") and base_cyc:
                ratios[cn] = round(tm["cycles"] / base_cyc, 3)
            else:
                ratios[cn] = None
        row_obj["cycle_ratios"] = ratios
        rows.append(row_obj)

    lb_entries = []
    counts_map: dict[str, dict[str, int]] = {}
    avg_cpi_map: dict[str, float | None] = {}
    gm_map: dict[str, float | None] = {}
    cert_map: dict[str, dict[str, Any]] = {}
    vis_map: dict[str, dict[str, Any]] = {}
    core_profiles: dict[str, dict[str, Any]] = {}
    prov_atts: dict[str, dict[str, Any]] = {}

    for c in cores_list:
        cn = c["core"]
        cnts = c.get("counts") or {}
        vis = c.get("visibility") or {}
        prov = c.get("provenance") or {}
        counts_map[cn] = {
            "PASS": cnts.get("pass", 0),
            "FAIL_WRONG_RESULT": cnts.get("fail", 0),
            "SKIP_INCOMPATIBLE": cnts.get("skip", 0),
            "SKIP_FUNC_GATE": cnts.get("gated", 0),
        }
        avg_cpi_map[cn] = c.get("avg_cpi")
        gm_map[cn] = c.get("cycle_ratio")
        cert_map[cn] = {
            "status": c.get("certification", "UNVERIFIED"),
            "eligible_for_rank": bool(c.get("eligible_for_rank", True)),
            "gate_blocked": bool(c.get("gate_blocked", False)),
            "failed_func_tests": [],
            "failed_perf_tests": [],
        }
        vis_map[cn] = {
            "has_hidden": bool(vis.get("has_hidden", False)),
            "public": {
                "total": vis.get("public_total_count", 0),
                "pass": vis.get("public_pass_count", 0),
                "fail": max(0, int(vis.get("public_total_count", 0)) - int(vis.get("public_pass_count", 0))),
            },
            "hidden": {
                "total": vis.get("hidden_total_count", 0),
                "pass": vis.get("hidden_pass_count", 0),
                "fail": max(0, int(vis.get("hidden_total_count", 0)) - int(vis.get("hidden_pass_count", 0))),
            },
        }
        if prov.get("rtl_tree_sha256") or prov.get("upstream_commit"):
            prov_atts[cn] = {
                "pinned_commit": prov.get("upstream_commit") or "",
                "rtl_tree_sha256": prov.get("rtl_tree_sha256") or "",
                "attestation_status": prov.get("attestation_status") or "reproducible_local",
                "digest_ok": True,
                "provenance_digest_sha256": prov.get("provenance_digest_sha256") or "",
            }
        core_profiles[cn] = {
            "isa_base": c.get("isa_base") or "",
            "isa_profile": c.get("isa_profile") or "",
            "isa_track": c.get("isa_track") or "",
            "standard_isa_class": c.get("standard_isa_class"),
            "bus_protocol": c.get("bus_protocol"),
            "isa_probe": {"status": c["isa_probe_status"]} if c.get("isa_probe_status") else None,
            "provenance_attestation": prov_atts.get(cn),
        }
        lb_entries.append(
            {
                "rank": c.get("rank"),
                "core": cn,
                "display_name": c.get("display_name") or cn,
                "role": c.get("role") or "standard",
                "architecture": c.get("architecture") or "",
                "isa_base": c.get("isa_base") or "",
                "isa_profile": c.get("isa_profile") or "",
                "isa_track": c.get("isa_track") or "",
                "standard_isa_class": c.get("standard_isa_class"),
                "bus_protocol": c.get("bus_protocol"),
                "has_cache": bool(c.get("has_cache", False)),
                "cache_label": c.get("cache_label") or "无 Cache",
                "isa_probe": {"status": c["isa_probe_status"]} if c.get("isa_probe_status") else None,
                "certification": c.get("certification", "UNVERIFIED"),
                "eligible_for_rank": bool(c.get("eligible_for_rank", True)),
                "gate_blocked": bool(c.get("gate_blocked", False)),
                "failed_func_tests": [],
                "failed_perf_tests": [],
                "composite_score": c.get("composite_score") or 0.0,
                "perf_score": c.get("perf_score") or 0.0,
                "embench_perf_score": c.get("embench_perf_score"),
                "compliance_score": c.get("compliance_score") or 0.0,
                "code_density_score": c.get("code_density_score") or 0.0,
                "cycle_ratio_all_common": c.get("cycle_ratio"),
                "avg_cpi": c.get("avg_cpi"),
                "coremark_o2": c.get("coremark_o2"),
                "coremark_o3": c.get("coremark_o3"),
                "pass_count": cnts.get("pass", 0),
                "skip_count": cnts.get("skip", 0),
                "gated_count": cnts.get("gated", 0),
                "fail_count": cnts.get("fail", 0),
                "total_count": cnts.get("total", 0),
                "compat_pass_rate_pct": c.get("compat_pass_rate_pct") or 0.0,
                "full_pass_rate_pct": c.get("full_pass_rate_pct") or 0.0,
                "has_hidden": bool(vis.get("has_hidden", False)),
                "public_score": vis.get("public_score"),
                "public_perf_score": vis.get("public_perf_score"),
                "public_compliance_score": vis.get("public_compliance_score"),
                "public_pass_count": vis.get("public_pass_count", 0),
                "public_total_count": vis.get("public_total_count", 0),
                "hidden_score": vis.get("hidden_score"),
                "hidden_perf_score": vis.get("hidden_perf_score"),
                "hidden_compliance_score": vis.get("hidden_compliance_score"),
                "hidden_pass_count": vis.get("hidden_pass_count", 0),
                "hidden_total_count": vis.get("hidden_total_count", 0),
            }
        )

    raw_subs = rec.get("sub_boards") or {}
    lb_by_core = {e["core"]: e for e in lb_entries}
    sub_boards_full: dict[str, Any] = {}
    for cls, fcnt in (("RV32I", 18), ("RV32IM", 27), ("RV32IMC", 28)):
        sb = raw_subs.get(cls) or {}
        sb_cores = list(sb.get("cores") or [e["core"] for e in lb_entries if e.get("standard_isa_class") == cls])
        sub_boards_full[cls] = {
            "isa_class": cls,
            "func_count": fcnt,
            "baseline": sb.get("baseline") or (sb_cores[0] if sb_cores else None),
            "cores": sb_cores,
            "common_pass_count": fairness.get("common_pass_count", 0),
            "perf_common_count": fairness.get("perf_common_pass_count"),
            "perf_total_count": fairness.get("perf_total_count"),
            "leaderboard": [lb_by_core[cn] for cn in sb_cores if cn in lb_by_core],
        }

    std_lb = [e for e in lb_entries if e["role"] == "standard"] or lb_entries
    cmp_data = {
        "generated_at": rec.get("source_generated_at") or rec.get("recorded_at"),
        "baseline": baseline,
        "perf_baseline": rec.get("perf_baseline") or baseline,
        "cores": core_names,
        "suite_profile": suite_obj if suite_obj.get("name") else None,
        "common_pass_count": fairness.get("common_pass_count", 0),
        "perf_common_pass_count": fairness.get("perf_common_pass_count"),
        "perf_total_count": fairness.get("perf_total_count"),
        "perf_basis": fairness.get("perf_basis"),
        "certifications": cert_map,
        "has_hidden": bool(fairness.get("has_hidden", False)),
        "visibility_summary": vis_map,
        "geomean_cycle_ratio_over_baseline": gm_map,
        "geomean_cycle_ratio_all_common": gm_map,
        "avg_cpi": avg_cpi_map,
        "counts": counts_map,
        "core_profiles": core_profiles,
        "fairness_contract": {
            "freq_mhz": fairness.get("freq_mhz", 100),
            "timing_source": fairness.get("timing_source", "mmio_timer"),
            "compiler_policy": fairness.get("compiler_policy", "uniform_O2"),
            "memory_map_consistent": fairness.get("memory_map_consistent"),
            "benchmark_tier": fairness.get("benchmark_tier") or "shortened_sim",
            "total_programs": fairness.get("total_programs", len(rows)),
            "all_common_pass": fairness.get("common_pass_count", 0),
            "perf_programs": fairness.get("perf_total_count") or 0,
            "toolchain": fairness.get("toolchain") or {},
            "provenance_attestations": prov_atts,
        },
        "boards": {
            "standard": {
                "baseline": baseline,
                "cores": [e["core"] for e in std_lb],
                "common_pass_count": fairness.get("common_pass_count", 0),
                "perf_common_pass_count": fairness.get("perf_common_pass_count"),
                "perf_total_count": fairness.get("perf_total_count"),
                "leaderboard": std_lb,
                "sub_boards": sub_boards_full,
            },
            "open": {
                "baseline": baseline,
                "cores": core_names,
                "common_pass_count": fairness.get("common_pass_count", 0),
                "leaderboard": lb_entries,
            },
        },
        "leaderboard": lb_entries,
        "rows": rows,
    }
    return "compare", cmp_data, rec


def _derive_tier_summary_from_rows(rows: list[dict[str, Any]], explicit_ts: dict[str, Any] | None = None, fc_tier: str | None = None) -> dict[str, Any]:
    """统一构造报告层 benchmark_tier 双轨摘要（兼容旧 results.json 与 history 快照）。"""
    if isinstance(explicit_ts, dict) and explicit_ts.get("effective_tier") in ("shortened_sim", "formal_hardware", "mixed"):
        return dict(explicit_ts)
    n_short = 0
    n_formal = 0
    p_short = 0
    p_formal = 0
    for r in rows:
        t = str(r.get("benchmark_tier") or "shortened_sim")
        is_perf = r.get("suite") == "bench"
        if t == "formal_hardware":
            n_formal += 1
            if is_perf:
                p_formal += 1
        else:
            n_short += 1
            if is_perf:
                p_short += 1
    if fc_tier in ("shortened_sim", "formal_hardware", "mixed") and not (n_formal > 0 and n_short > 0):
        eff = fc_tier
    else:
        b_short, b_formal = (p_short, p_formal) if (p_short + p_formal) > 0 else (n_short, n_formal)
        if b_short > 0 and b_formal > 0:
            eff = "mixed"
        elif b_formal > 0:
            eff = "formal_hardware"
        else:
            eff = "shortened_sim"
    labels = {
        "shortened_sim": "⏱ 缩短仿真估算 (shortened_sim)",
        "formal_hardware": "🏁 正式硬件全量 (formal_hardware)",
        "mixed": "⚠️ 混合档位 (mixed · 禁止直接混比)",
    }
    return {
        "effective_tier": eff,
        "label_zh": labels[eff],
        "is_mixed": eff == "mixed",
        "has_shortened": n_short > 0,
        "has_formal": n_formal > 0,
        "shortened_sim_count": n_short,
        "formal_hardware_count": n_formal,
        "perf_shortened_count": p_short,
        "perf_formal_count": p_formal,
    }


def build_report_payload(
    mode: str,
    data: dict[str, Any],
    source_path: Path,
    cov_path: Path | None,
    title: str | None = None,
    history_path: Path | None = None,
    enable_history: bool = True,
    dynamic_profile_path: Path | None = None,
    enable_dynamic_profile: bool = True,
    audience: str = "contestant",
) -> dict[str, Any]:
    if audience not in VALID_AUDIENCES:
        raise ValueError(f"不支持的报告视角 audience={audience!r}，可选值：{', '.join(VALID_AUDIENCES)}")
    is_maintainer = audience == "maintainer"
    # 构建期隔离：contestant（参赛者极简视角）不打包静态覆盖热力图与动态指令画像数据，仅 maintainer 视角嵌入
    coverage = load_coverage_payload(cov_path) if is_maintainer else None
    history_payload = load_history_payload(history_path) if enable_history else None
    eff_dyn_path = (
        _resolve_dynamic_profile_path(
            dynamic_profile_path,
            source_path.parent if source_path is not None else None,
            enable_dynamic_profile=enable_dynamic_profile,
        )
        if is_maintainer
        else None
    )
    dynamic_profile = load_dynamic_profile_payload(eff_dyn_path) if is_maintainer else None
    prog_meta_map = coverage["program_meta"] if coverage else load_test_yaml_fallback_meta()

    if mode == "compare":
        cores: list[str] = list(data["cores"])
        baseline = data.get("baseline", cores[0])
        if baseline in cores and cores[0] != baseline:
            cores.remove(baseline)
            cores.insert(0, baseline)
        other_cores = cores[1:]
        core_meta = {cn: load_core_meta(cn) for cn in cores}
        rows = data.get("rows", [])

        # 计算各核各层几何平均周期比与诊断明细（兼容旧 2 核 JSON 与新 N 核 JSON）
        layer_ratios_by_core: dict[str, dict[str, list[float]]] = {
            cn: {"isa": [], "custom": [], "bench": []} for cn in other_cores
        }
        diagnostics: list[dict[str, Any]] = []
        enriched_rows: list[dict[str, Any]] = []

        # 严格盲测脱敏：防御性将任意 visibility=hidden 真实题名映射为确定性匿名代号 hidden_perf_XX / hidden_func_XX
        _hid_alias_re = re.compile(r"^hidden_(?:perf|func)_\d{2,}$")
        _hid_perf_real: set[str] = set()
        _hid_func_real: set[str] = set()
        _hid_alias_map: dict[str, str] = {}
        _used_p: set[str] = set()
        _used_f: set[str] = set()
        for r in rows:
            rn = str(r.get("name") or "")
            rs = str(r.get("suite") or "custom")
            r_is_h = str(r.get("visibility") or "public") == "hidden" or any(
                (r.get(cn) or {}).get("visibility") == "hidden"
                or str((r.get(cn) or {}).get("rel_dir", "")).startswith("<hidden>")
                for cn in cores
            )
            if not r_is_h:
                continue
            if _hid_alias_re.match(rn):
                _hid_alias_map[rn] = rn
                (_used_p if rn.startswith("hidden_perf_") else _used_f).add(rn)
            elif rs == "bench":
                _hid_perf_real.add(rn)
            else:
                _hid_func_real.add(rn)
        _ip = 1
        for rn in sorted(_hid_perf_real):
            while f"hidden_perf_{_ip:02d}" in _used_p:
                _ip += 1
            _hid_alias_map[rn] = f"hidden_perf_{_ip:02d}"
            _used_p.add(_hid_alias_map[rn])
            _ip += 1
        _if = 1
        for rn in sorted(_hid_func_real):
            while f"hidden_func_{_if:02d}" in _used_f:
                _if += 1
            _hid_alias_map[rn] = f"hidden_func_{_if:02d}"
            _used_f.add(_hid_alias_map[rn])
            _if += 1

        for r in rows:
            raw_name = r["name"]
            suite = r["suite"]
            r_base = r.get(baseline) or {}

            # 标准化每行 cycle_ratios 字典
            raw_ratios = dict(r.get("cycle_ratios") or {})
            if not raw_ratios and len(cores) == 2 and "cycle_ratio_b_over_a" in r:
                raw_ratios[baseline] = 1.0 if r_base.get("status") == "PASS" else None
                raw_ratios[cores[1]] = r.get("cycle_ratio_b_over_a")

            for cn in other_cores:
                rt = raw_ratios.get(cn)
                if rt is None:
                    rc = r.get(cn) or {}
                    if (
                        r_base.get("status") == "PASS"
                        and rc.get("status") == "PASS"
                        and r_base.get("cycles")
                        and rc.get("cycles")
                    ):
                        rt = round(rc["cycles"] / r_base["cycles"], 3)
                        raw_ratios[cn] = rt
                if rt is not None and suite in layer_ratios_by_core[cn]:
                    layer_ratios_by_core[cn][suite].append(float(rt))

            row_vis = str(r.get("visibility") or "public")
            row_is_hidden = row_vis == "hidden" or any(
                (r.get(cn) or {}).get("visibility") == "hidden"
                or str((r.get(cn) or {}).get("rel_dir", "")).startswith("<hidden>")
                for cn in cores
            )
            row_vis = "hidden" if row_is_hidden else "public"
            name = _hid_alias_map.get(raw_name, raw_name) if row_is_hidden else raw_name
            pmeta = {} if row_is_hidden else prog_meta_map.get(name, {})
            row_copy = dict(r)
            row_copy["name"] = name
            row_copy["cycle_ratios"] = raw_ratios
            if len(cores) == 2 and "cycle_ratio_b_over_a" not in row_copy:
                row_copy["cycle_ratio_b_over_a"] = raw_ratios.get(cores[1])
            row_copy["requires"] = pmeta.get("requires", [])
            row_copy["dimensions"] = pmeta.get("dimensions", [])
            row_copy["layer"] = pmeta.get("layer", suite)
            row_copy["visibility"] = row_vis
            if row_is_hidden:
                for cn in cores:
                    if isinstance(row_copy.get(cn), dict):
                        rc_clean = dict(row_copy[cn])
                        rc_clean["name"] = name
                        rc_clean["visibility"] = "hidden"
                        rc_clean["rel_dir"] = f"<hidden>/{name}"
                        rc_clean["score"] = None
                        cst = rc_clean.get("status", "")
                        if cst and cst not in ("PASS", "SKIP_INCOMPATIBLE", "SKIP_FUNC_GATE"):
                            rc_clean["reason"] = "hidden test failed (details redacted)"
                        row_copy[cn] = rc_clean
            enriched_rows.append(row_copy)

            for cn in cores:
                cmeta = core_meta[cn]
                ritem = row_copy.get(cn) or {}
                st = ritem.get("status", "")
                if st and st != "PASS":
                    is_hidden = row_is_hidden
                    log_info = None
                    if not is_hidden and st not in ("SKIP_INCOMPATIBLE", "SKIP_FUNC_GATE"):
                        log_info = read_log_excerpt(cn, name, cmeta.get("log_file", ""))
                    diag_reason = ritem.get("reason", "")
                    if is_hidden and st not in ("SKIP_INCOMPATIBLE", "SKIP_FUNC_GATE"):
                        diag_reason = "hidden test failed (details redacted)"
                    diagnostics.append(
                        {
                            "core": cn,
                            "core_display": cmeta["display_name"],
                            "name": name,
                            "suite": suite,
                            "visibility": "hidden" if is_hidden else "public",
                            "rel_dir": f"<hidden>/{name}" if is_hidden else ritem.get("rel_dir", ""),
                            "status": st,
                            "reason": diag_reason,
                            "cycles": ritem.get("cycles"),
                            "instret": ritem.get("instret"),
                            "cpi": ritem.get("cpi"),
                            "log": log_info,
                        }
                    )

        layer_summary_by_core: dict[str, dict[str, dict[str, Any]]] = {}
        for cn in other_cores:
            layer_summary_by_core[cn] = {}
            for sk in ("isa", "custom", "bench"):
                vals = layer_ratios_by_core[cn][sk]
                layer_summary_by_core[cn][sk] = {
                    "count": len(vals),
                    "geomean": compute_geomean(vals),
                    "min": round(min(vals), 3) if vals else None,
                    "max": round(max(vals), 3) if vals else None,
                }

        gm_over_base = dict(data.get("geomean_cycle_ratio_over_baseline") or {})
        if not gm_over_base:
            gm_over_base[baseline] = 1.0
            if len(cores) == 2:
                gm_over_base[cores[1]] = data.get("geomean_cycle_ratio_b_over_a")
            else:
                for cn in other_cores:
                    all_v = [v for sk in ("isa", "custom", "bench") for v in layer_ratios_by_core[cn][sk]]
                    gm_over_base[cn] = compute_geomean(all_v)

        gm_all_common = dict(data.get("geomean_cycle_ratio_all_common") or gm_over_base)

        coremark_scores = []
        for r in enriched_rows:
            if r.get("visibility") == "hidden":
                continue
            entry: dict[str, Any] = {"name": r["name"]}
            any_score = False
            for cn in cores:
                sc = (r.get(cn) or {}).get("score")
                parsed_sc: float | None = None
                if sc is not None:
                    try:
                        fv = float(sc)
                        if math.isfinite(fv) and 0.0 <= fv <= 1_000_000.0:
                            parsed_sc = fv
                    except (TypeError, ValueError):
                        parsed_sc = None
                entry[cn] = parsed_sc
                if parsed_sc is not None:
                    any_score = True
            if any_score:
                if len(cores) == 2 and entry[cores[0]] and entry[cores[1]] and entry[cores[1]] > 0:
                    entry["ratio_a_over_b"] = round(entry[cores[0]] / entry[cores[1]], 2)
                coremark_scores.append(entry)

        std_cnt = sum(1 for cn in cores if core_meta[cn].get("role", "standard") == "standard")
        ab_cnt = sum(1 for cn in cores if core_meta[cn].get("role", "standard") == "ablation")
        if ab_cnt == 0:
            mode_label = "双核" if len(cores) == 2 else f"{len(cores)} 核打榜"
        elif std_cnt >= 2:
            mode_label = f"{std_cnt} 核 + {ab_cnt} 消融配置（{len(cores)} 组 DUT）"
        else:
            mode_label = f"{baseline} {len(cores)} 档扩展消融"
        default_title = f"RISC-V {mode_label}可视化报告：" + " vs ".join(
            core_meta[cn]["display_name"] for cn in cores
        )
        return {
            "mode": "compare",
            "audience": audience,
            "title": title or default_title,
            "generated_at": data.get("generated_at", datetime.now().isoformat(timespec="seconds")),
            "report_built_at": datetime.now().isoformat(timespec="seconds"),
            "source_json": safe_rel(source_path),
            "baseline": baseline,
            "cores": cores,
            "core_meta": core_meta,
            "counts": data.get("counts", {}),
            "avg_cpi": data.get("avg_cpi", {}),
            "common_pass_count": data.get("common_pass_count", 0),
            "perf_common_pass_count": data.get("perf_common_pass_count"),
            "perf_total_count": data.get("perf_total_count"),
            "perf_basis": data.get("perf_basis"),
            "suite_profile": data.get("suite_profile"),
            "certifications": data.get("certifications"),
            "has_hidden": bool(data.get("has_hidden", False)) or any(r.get("visibility") == "hidden" for r in enriched_rows),
            "visibility_summary": data.get("visibility_summary"),
            "tier_summary": _derive_tier_summary_from_rows(
                enriched_rows,
                explicit_ts=data.get("tier_summary"),
                fc_tier=(data.get("fairness_contract") or {}).get("benchmark_tier") if isinstance(data.get("fairness_contract"), dict) else None,
            ),
            "func_gates": data.get("func_gates"),
            "pairwise_common_pass": data.get("pairwise_common_pass") or {},
            "total_programs": len(enriched_rows),
            "geomean_cycle_ratio_b_over_a": gm_over_base.get(cores[1]) if len(cores) >= 2 else None,
            "geomean_cycle_ratio_over_baseline": gm_over_base,
            "geomean_cycle_ratio_all_common": gm_all_common,
            "layer_summary": layer_summary_by_core.get(cores[1], {}) if len(cores) >= 2 else {},
            "layer_summary_by_core": layer_summary_by_core,
            "coremark_scores": coremark_scores,
            "core_profiles": data.get("core_profiles"),
            "isa_tracks": data.get("isa_tracks"),
            "fairness_contract": data.get("fairness_contract"),
            "boards": data.get("boards"),
            "leaderboard": data.get("leaderboard"),
            "track_leaderboards": data.get("track_leaderboards"),
            "rows": enriched_rows,
            "diagnostics": diagnostics,
            "coverage": coverage,
            "dynamic_profile": dynamic_profile,
            "history": history_payload,
            "status_order": STATUS_ORDER,
        }

    # single mode
    core_name = data.get("core", "unknown")
    meta = load_core_meta(core_name)
    if data.get("core_isa"):
        meta["effective_isa"] = sorted(data["core_isa"])
        meta["isa_base"] = data.get("isa_base") or derive_isa_base(meta.get("xlen", 32), meta["effective_isa"])
        meta["isa_profile"] = data.get("isa_profile") or derive_isa_profile(
            meta.get("xlen", 32), meta["effective_isa"], data.get("priv_modes", meta.get("priv_modes", []))
        )
        meta["isa_track"] = data.get("isa_track") or meta["isa_profile"]
    if data.get("isa_probe"):
        meta["isa_probe"] = data["isa_probe"]
    local_prov = load_provenance_meta(core_name, source_dir=source_path.parent)
    if local_prov is not None:
        meta["provenance_attestation"] = local_prov
    results = data.get("results", [])
    pass_cpis = [r["cpi"] for r in results if r.get("status") == "PASS" and r.get("cpi") is not None]
    avg_cpi = round(sum(pass_cpis) / len(pass_cpis), 3) if pass_cpis else None

    diagnostics = []
    enriched_rows = []
    coremark_scores = []

    _s_alias_re = re.compile(r"^hidden_(?:perf|func)_\d{2,}$")
    _s_perf_real: set[str] = set()
    _s_func_real: set[str] = set()
    _s_alias_map: dict[str, str] = {}
    _s_used_p: set[str] = set()
    _s_used_f: set[str] = set()
    for r in results:
        rn = str(r.get("name") or "")
        rs = str(r.get("suite") or "custom")
        r_is_h = r.get("visibility") == "hidden" or str(r.get("rel_dir", "")).startswith("<hidden>")
        if not r_is_h:
            continue
        if _s_alias_re.match(rn):
            _s_alias_map[rn] = rn
            (_s_used_p if rn.startswith("hidden_perf_") else _s_used_f).add(rn)
        elif rs == "bench":
            _s_perf_real.add(rn)
        else:
            _s_func_real.add(rn)
    _sip = 1
    for rn in sorted(_s_perf_real):
        while f"hidden_perf_{_sip:02d}" in _s_used_p:
            _sip += 1
        _s_alias_map[rn] = f"hidden_perf_{_sip:02d}"
        _s_used_p.add(_s_alias_map[rn])
        _sip += 1
    _sif = 1
    for rn in sorted(_s_func_real):
        while f"hidden_func_{_sif:02d}" in _s_used_f:
            _sif += 1
        _s_alias_map[rn] = f"hidden_func_{_sif:02d}"
        _s_used_f.add(_s_alias_map[rn])
        _sif += 1

    for r in results:
        raw_name = r["name"]
        item = dict(r)
        is_hidden = (
            item.get("visibility") == "hidden"
            or str(item.get("rel_dir", "")).startswith("<hidden>")
        )
        name = _s_alias_map.get(raw_name, raw_name) if is_hidden else raw_name
        pmeta = {} if is_hidden else prog_meta_map.get(name, {})
        item["name"] = name
        item["visibility"] = "hidden" if is_hidden else "public"
        if is_hidden:
            item["rel_dir"] = f"<hidden>/{name}"
            item["score"] = None
            if item.get("status") not in ("PASS", "SKIP_INCOMPATIBLE", "SKIP_FUNC_GATE", ""):
                item["reason"] = "hidden test failed (details redacted)"
        item["requires"] = pmeta.get("requires", [])
        item["dimensions"] = pmeta.get("dimensions", [])
        item["layer"] = pmeta.get("layer", r.get("suite", ""))
        enriched_rows.append(item)

        if not is_hidden and r.get("score") is not None:
            try:
                fv = float(r["score"])
                if math.isfinite(fv) and 0.0 <= fv <= 1_000_000.0:
                    coremark_scores.append({"name": name, core_name: fv})
            except (TypeError, ValueError):
                pass

        st = r.get("status", "")
        if st and st != "PASS":
            log_info = None
            if not is_hidden and st not in ("SKIP_INCOMPATIBLE", "SKIP_FUNC_GATE"):
                log_info = read_log_excerpt(core_name, name, meta.get("log_file", ""))
            diag_reason = r.get("reason", "")
            if is_hidden and st not in ("SKIP_INCOMPATIBLE", "SKIP_FUNC_GATE"):
                diag_reason = "hidden test failed (details redacted)"
            diagnostics.append(
                {
                    "core": core_name,
                    "core_display": meta["display_name"],
                    "name": name,
                    "suite": r.get("suite", ""),
                    "visibility": "hidden" if is_hidden else "public",
                    "rel_dir": f"<hidden>/{name}" if is_hidden else r.get("rel_dir", ""),
                    "status": st,
                    "reason": diag_reason,
                    "cycles": r.get("cycles"),
                    "instret": r.get("instret"),
                    "cpi": r.get("cpi"),
                    "log": log_info,
                }
            )

    default_title = f"RISC-V 单核评测可视化报告：{meta['display_name']}"
    return {
        "mode": "single",
        "audience": audience,
        "title": title or default_title,
        "generated_at": data.get("generated_at", datetime.now().isoformat(timespec="seconds")),
        "report_built_at": datetime.now().isoformat(timespec="seconds"),
        "source_json": safe_rel(source_path),
        "cores": [core_name],
        "core_meta": {core_name: meta},
        "counts": {core_name: data.get("counts", {})},
        "avg_cpi": {core_name: avg_cpi},
        "total_wall_s": data.get("total_wall_s"),
        "suite_profile": data.get("suite_profile"),
        "certification": data.get("certification"),
        "has_hidden": bool((data.get("visibility_summary") or {}).get("has_hidden", False)) or any(r.get("visibility") == "hidden" for r in enriched_rows),
        "visibility_summary": data.get("visibility_summary"),
        "tier_summary": _derive_tier_summary_from_rows(enriched_rows, explicit_ts=data.get("tier_summary")),
        "func_gate": data.get("func_gate"),
        "rerun_summary": data.get("rerun_summary"),
        "total_programs": len(enriched_rows),
        "coremark_scores": coremark_scores,
        "rows": enriched_rows,
        "diagnostics": diagnostics,
        "coverage": coverage,
        "dynamic_profile": dynamic_profile,
        "history": history_payload,
        "status_order": STATUS_ORDER,
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__PAGE_TITLE__</title>
<style>
:root {
  --bg: #f5f7fb;
  --surface: #ffffff;
  --surface-alt: #f8fafc;
  --border: #e2e8f0;
  --border-strong: #cbd5e1;
  --text: #0f172a;
  --text-muted: #475569;
  --text-soft: #64748b;
  --accent: #2563eb;
  --accent-soft: #eff6ff;
  --core-a: #2563eb;
  --core-b: #f59e0b;
  --isa-color: #2563eb;
  --custom-color: #7c3aed;
  --bench-color: #0d9488;
  --pass: #16a34a;
  --pass-bg: #dcfce7;
  --fail: #dc2626;
  --fail-bg: #fee2e2;
  --skip: #64748b;
  --skip-bg: #f1f5f9;
  --warn: #d97706;
  --warn-bg: #fef3c7;
  --shadow: 0 1px 3px rgba(15, 23, 42, 0.06), 0 1px 2px rgba(15, 23, 42, 0.04);
  --radius: 12px;
  --mono: "JetBrains Mono", "Cascadia Code", "Fira Code", Consolas, monospace;
  --sans: "Inter", "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
}
[data-theme="dark"] {
  --bg: #0b1120;
  --surface: #111827;
  --surface-alt: #1e293b;
  --border: #243045;
  --border-strong: #334155;
  --text: #f1f5f9;
  --text-muted: #cbd5e1;
  --text-soft: #94a3b8;
  --accent: #60a5fa;
  --accent-soft: rgba(59, 130, 246, 0.16);
  --core-a: #60a5fa;
  --core-b: #fbbf24;
  --isa-color: #60a5fa;
  --custom-color: #a78bfa;
  --bench-color: #2dd4bf;
  --pass: #4ade80;
  --pass-bg: rgba(22, 163, 74, 0.2);
  --fail: #f87171;
  --fail-bg: rgba(220, 38, 38, 0.2);
  --skip: #94a3b8;
  --skip-bg: rgba(100, 116, 139, 0.22);
  --warn: #fbbf24;
  --warn-bg: rgba(217, 119, 6, 0.2);
  --shadow: 0 2px 8px rgba(0, 0, 0, 0.35);
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  font-family: var(--sans);
  background: var(--bg);
  color: var(--text);
  line-height: 1.55;
  font-size: 14px;
}
.topbar {
  position: sticky;
  top: 0;
  z-index: 40;
  background: color-mix(in srgb, var(--surface) 90%, transparent);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border);
}
.topbar-inner {
  max-width: 1420px;
  margin: 0 auto;
  padding: 12px 24px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 10px;
}
.brand-badge {
  background: linear-gradient(135deg, var(--core-a), var(--custom-color));
  color: #fff;
  font-weight: 700;
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 999px;
  letter-spacing: 0.4px;
}
.brand h1 {
  margin: 0;
  font-size: 17px;
  font-weight: 700;
}
.nav-links {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.nav-links a, .btn {
  text-decoration: none;
  color: var(--text-muted);
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 6px 11px;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.15s ease;
  font-family: var(--sans);
}
.nav-links a:hover, .btn:hover {
  border-color: var(--accent);
  color: var(--accent);
}
.btn-primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #fff;
}
.btn-primary:hover {
  opacity: 0.9;
  color: #fff;
}
.container {
  max-width: 1420px;
  margin: 0 auto;
  padding: 20px 24px 64px;
}
.meta-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  font-size: 12.5px;
  color: var(--text-soft);
  margin-bottom: 18px;
}
.meta-strip code {
  font-family: var(--mono);
  background: var(--surface);
  border: 1px solid var(--border);
  padding: 1px 6px;
  border-radius: 5px;
  color: var(--text-muted);
}
.section {
  margin-top: 26px;
  scroll-margin-top: 72px;
}
.section-header {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}
.section-header h2 {
  margin: 0;
  font-size: 18px;
  font-weight: 700;
  display: flex;
  align-items: center;
  gap: 8px;
}
.section-sub {
  color: var(--text-soft);
  font-size: 12.5px;
}
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
  gap: 12px;
}
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 15px 16px;
  box-shadow: var(--shadow);
}
.kpi-card {
  position: relative;
  overflow: hidden;
}
.kpi-label {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-soft);
  text-transform: uppercase;
  letter-spacing: 0.3px;
}
.kpi-val {
  font-size: clamp(16px, 1.35vw, 21px);
  font-weight: 800;
  margin: 6px 0 4px;
  font-family: var(--mono);
  letter-spacing: -0.5px;
  white-space: nowrap;
}
.kpi-sub {
  font-size: 12px;
  color: var(--text-muted);
}
.core-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(305px, 1fr));
  gap: 14px;
  margin-top: 14px;
}
.core-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
}
.core-dot {
  display: inline-block;
  width: 11px;
  height: 11px;
  border-radius: 50%;
  margin-right: 6px;
}
.core-title {
  font-size: 16px;
  font-weight: 700;
}
.core-desc {
  font-size: 12.5px;
  color: var(--text-muted);
  margin: 0 0 12px;
}
.spec-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}
.spec-table td {
  padding: 5px 0;
  border-bottom: 1px dashed var(--border);
  vertical-align: top;
}
.spec-table tr:last-child td { border-bottom: none; }
.spec-table td:first-child {
  width: 105px;
  color: var(--text-soft);
  font-weight: 600;
}
.status-bar {
  display: flex;
  height: 10px;
  border-radius: 999px;
  overflow: hidden;
  background: var(--surface-alt);
  margin: 12px 0 8px;
}
.status-bar-seg { height: 100%; transition: width 0.3s ease; }
.status-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  font-family: var(--mono);
  white-space: nowrap;
}
.st-PASS { background: var(--pass-bg); color: var(--pass); }
.st-FAIL_WRONG_RESULT, .st-FAIL_COMPILE, .st-FAIL_SIM_ERROR { background: var(--fail-bg); color: var(--fail); }
.st-TIMEOUT { background: var(--warn-bg); color: var(--warn); }
.st-SKIP_INCOMPATIBLE { background: var(--skip-bg); color: var(--skip); }
.st-SKIP_FUNC_GATE { background: color-mix(in srgb, var(--warn) 14%, var(--skip-bg)); color: var(--warn); }
.lb-row-disqualified { background: color-mix(in srgb, var(--fail-bg) 38%, transparent); }
.lb-row-disqualified td:first-child { border-left: 3px solid var(--fail); }
.lb-ref-tag { display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 700; background: var(--warn-bg); color: var(--warn); border: 1px solid color-mix(in srgb, var(--warn) 35%, transparent); }
.suite-isa { background: color-mix(in srgb, var(--isa-color) 14%, transparent); color: var(--isa-color); }
.suite-custom { background: color-mix(in srgb, var(--custom-color) 14%, transparent); color: var(--custom-color); }
.suite-bench { background: color-mix(in srgb, var(--bench-color) 14%, transparent); color: var(--bench-color); }

.controls-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}
.pill-group {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.pill {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  color: var(--text-muted);
  border-radius: 999px;
  padding: 5px 12px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s;
}
.pill:hover { border-color: var(--accent); color: var(--accent); }
.pill.active {
  background: var(--accent);
  border-color: var(--accent);
  color: #fff;
}
.chart-grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(460px, 1fr));
  gap: 16px;
}
.chart-box {
  width: 100%;
  overflow-x: auto;
}
.chart-box svg {
  display: block;
  width: 100%;
  height: auto;
}
.legend-row {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  font-size: 12px;
  color: var(--text-muted);
  margin-bottom: 8px;
  align-items: center;
}
.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.legend-swatch {
  width: 12px;
  height: 12px;
  border-radius: 3px;
  display: inline-block;
}

/* Diagnostics */
.diag-list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(380px, 1fr));
  gap: 14px;
}
.diag-card {
  border-left: 4px solid var(--fail);
}
.diag-card.is-skip {
  border-left-color: var(--skip);
}
.diag-card.is-timeout {
  border-left-color: var(--warn);
}
.diag-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.diag-meta {
  font-size: 12px;
  color: var(--text-soft);
  margin-bottom: 8px;
}
.log-box {
  background: #0f172a;
  color: #e2e8f0;
  font-family: var(--mono);
  font-size: 12px;
  padding: 10px 12px;
  border-radius: 8px;
  overflow-x: auto;
  white-space: pre;
  margin-top: 8px;
  border: 1px solid #1e293b;
}
.all-pass-banner {
  background: var(--pass-bg);
  color: var(--pass);
  border: 1px solid color-mix(in srgb, var(--pass) 35%, transparent);
  padding: 14px 18px;
  border-radius: var(--radius);
  font-weight: 600;
}

/* Coverage Heatmap */
.cov-layer-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.prog-bar-wrap {
  margin-top: 6px;
}
.prog-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11.5px;
  margin-top: 4px;
}
.prog-row span:first-child { width: 46px; color: var(--text-soft); font-family: var(--mono); }
.prog-track {
  flex: 1;
  height: 7px;
  background: var(--surface-alt);
  border-radius: 999px;
  overflow: hidden;
  border: 1px solid var(--border);
}
.prog-fill { height: 100%; border-radius: 999px; }
.prog-pct { width: 44px; text-align: right; font-family: var(--mono); font-weight: 600; }

.heatmap-wrap {
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: 10px;
}
.heatmap-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.heatmap-table th, .heatmap-table td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--border);
  border-right: 1px solid var(--border);
  text-align: center;
}
.heatmap-table th {
  background: var(--surface-alt);
  font-weight: 700;
  position: sticky;
  top: 0;
  z-index: 2;
}
.heatmap-table td.inst-col {
  text-align: left;
  font-family: var(--mono);
  font-weight: 700;
  padding-left: 12px;
  white-space: nowrap;
}
.heatmap-table td.group-col {
  text-align: left;
  color: var(--text-soft);
  white-space: nowrap;
  font-size: 11.5px;
}
.hm-cell {
  font-family: var(--mono);
  font-weight: 600;
  cursor: default;
  transition: transform 0.1s;
}
.hm-0 {
  background: repeating-linear-gradient(
    -45deg,
    var(--surface-alt),
    var(--surface-alt) 4px,
    var(--border) 4px,
    var(--border) 5px
  );
  color: var(--text-soft);
  font-weight: 400;
}
.hm-1 { background: #dbeafe; color: #1e3a8a; }
.hm-2 { background: #93c5fd; color: #1e3a8a; }
.hm-3 { background: #3b82f6; color: #ffffff; }
.hm-4 { background: #1d4ed8; color: #ffffff; }
[data-theme="dark"] .hm-1 { background: rgba(59, 130, 246, 0.25); color: #bfdbfe; }
[data-theme="dark"] .hm-2 { background: rgba(59, 130, 246, 0.48); color: #eff6ff; }
[data-theme="dark"] .hm-3 { background: rgba(37, 99, 235, 0.78); color: #ffffff; }
[data-theme="dark"] .hm-4 { background: #2563eb; color: #ffffff; }

.dim-bars {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 10px;
}
.dim-item {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 10px 12px;
  cursor: pointer;
  transition: all 0.15s;
}
.dim-item:hover, .dim-item.active {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.dim-item-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12.5px;
  font-weight: 600;
  margin-bottom: 6px;
}
.dim-item-top code { font-family: var(--mono); font-size: 11.5px; color: var(--text-soft); }

/* Data Table */
.table-controls {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  margin-bottom: 12px;
}
.search-input {
  background: var(--surface);
  border: 1px solid var(--border-strong);
  color: var(--text);
  border-radius: 8px;
  padding: 7px 12px;
  font-size: 13px;
  min-width: 240px;
  font-family: var(--sans);
}
.search-input:focus {
  outline: none;
  border-color: var(--accent);
}
.table-wrap {
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--surface);
}
.data-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.data-table th {
  background: var(--surface-alt);
  color: var(--text-muted);
  font-weight: 700;
  text-align: right;
  padding: 8px 6px;
  border-bottom: 1px solid var(--border-strong);
  white-space: nowrap;
  cursor: pointer;
  user-select: none;
}
.data-table th.left, .data-table td.left { text-align: left; }
.data-table th.center, .data-table td.center { text-align: center; }
.data-table th:hover { color: var(--accent); }
.data-table td {
  padding: 7px 6px;
  border-bottom: 1px solid var(--border);
  text-align: right;
  font-family: var(--mono);
  vertical-align: middle;
  white-space: nowrap;
}
.data-table .badge {
  font-size: 10.5px;
  padding: 2px 6px;
}
.data-table td.left { font-family: var(--sans); }
.data-table tr.main-row { cursor: pointer; }
.data-table tr.main-row:hover { background: var(--surface-alt); }
.data-table tr.detail-row td {
  background: var(--surface-alt);
  text-align: left;
  font-family: var(--sans);
  padding: 12px 16px;
  white-space: normal;
}
.prog-name {
  font-family: var(--mono);
  font-weight: 700;
  color: var(--text);
}
.ratio-cell {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  justify-content: flex-end;
}
.ratio-bar {
  width: 32px;
  height: 6px;
  background: var(--surface-alt);
  border-radius: 999px;
  overflow: hidden;
  border: 1px solid var(--border);
}
.ratio-bar-fill {
  height: 100%;
  background: linear-gradient(90deg, var(--core-a), var(--bench-color));
}
.tag {
  display: inline-block;
  font-size: 11px;
  font-family: var(--mono);
  background: var(--surface);
  border: 1px solid var(--border);
  color: var(--text-muted);
  padding: 1px 6px;
  border-radius: 5px;
  margin: 2px 4px 2px 0;
}

/* Leaderboard & Fairness Contract */
.lb-track-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
  margin-bottom: 12px;
  background: color-mix(in srgb, var(--accent) 6%, var(--surface-alt));
  border: 1px solid color-mix(in srgb, var(--accent) 22%, var(--border));
  border-radius: 10px;
}
.lb-track-label {
  font-size: 12.5px;
  font-weight: 800;
  color: var(--text);
  margin-right: 4px;
  white-space: nowrap;
}
.isa-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 9px;
  border-radius: 999px;
  font-family: var(--mono);
  font-size: 11.5px;
  font-weight: 800;
  letter-spacing: 0.02em;
  border: 1px solid transparent;
  white-space: nowrap;
}
.isa-badge-imcm {
  background: color-mix(in srgb, #2563eb 15%, transparent);
  color: #1d4ed8;
  border-color: color-mix(in srgb, #2563eb 38%, transparent);
}
.isa-badge-imc {
  background: color-mix(in srgb, #0d9488 15%, transparent);
  color: #0f766e;
  border-color: color-mix(in srgb, #0d9488 38%, transparent);
}
.isa-badge-im {
  background: color-mix(in srgb, #7c3aed 15%, transparent);
  color: #6d28d9;
  border-color: color-mix(in srgb, #7c3aed 38%, transparent);
}
.isa-badge-i {
  background: color-mix(in srgb, #d97706 16%, transparent);
  color: #b45309;
  border-color: color-mix(in srgb, #d97706 40%, transparent);
}
[data-theme="dark"] .isa-badge-imcm { color: #93c5fd; }
[data-theme="dark"] .isa-badge-imc  { color: #5eead4; }
[data-theme="dark"] .isa-badge-im   { color: #c4b5fd; }
[data-theme="dark"] .isa-badge-i    { color: #fcd34d; }
.probe-chip {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 1px 6px;
  border-radius: 6px;
  font-family: var(--mono);
  font-size: 10.5px;
  font-weight: 700;
  margin-left: 5px;
}
.probe-ok   { background: color-mix(in srgb, var(--pass) 15%, transparent); color: var(--pass); }
.probe-warn { background: color-mix(in srgb, var(--warn) 16%, transparent); color: var(--warn); }
.probe-fail { background: color-mix(in srgb, var(--fail) 16%, transparent); color: var(--fail); }

.lb-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.slider-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 14px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 9px 14px;
  margin-bottom: 12px;
  font-size: 12px;
}
.slider-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.slider-item input[type="range"] {
  width: 84px;
  accent-color: var(--accent);
  cursor: pointer;
}
.slider-pct {
  font-family: var(--mono);
  font-weight: 700;
  color: var(--accent);
  min-width: 34px;
}
.rank-medal {
  font-size: 15px;
  font-weight: 800;
  font-family: var(--mono);
}
.score-pill {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.score-track {
  width: 42px;
  height: 7px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 999px;
  overflow: hidden;
}
.score-fill {
  height: 100%;
  border-radius: 999px;
}
.contract-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(235px, 1fr));
  gap: 12px;
  margin-top: 12px;
}
.contract-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-top: 3px solid var(--pass);
  border-radius: var(--radius);
  padding: 13px 15px;
  box-shadow: var(--shadow);
}
.contract-card.warn { border-top-color: var(--warn); }
.contract-title {
  font-size: 13px;
  font-weight: 700;
  margin-bottom: 6px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.contract-body {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.55;
}
.contract-body code {
  font-family: var(--mono);
  font-size: 11px;
  background: var(--surface-alt);
  padding: 1px 5px;
  border-radius: 4px;
}
.ppa-hint {
  margin-top: 10px;
  font-size: 12px;
  color: var(--text-soft);
  background: var(--surface-alt);
  border: 1px dashed var(--border-strong);
  border-radius: 8px;
  padding: 8px 12px;
}
.cache-chip {
  display: inline-block;
  font-family: var(--mono);
  font-size: 11px;
  font-weight: 600;
  padding: 2px 7px;
  border-radius: 999px;
  white-space: nowrap;
}
.cache-yes {
  background: rgba(59, 130, 246, 0.14);
  color: #2563eb;
  border: 1px solid rgba(59, 130, 246, 0.35);
}
[data-theme="dark"] .cache-yes {
  background: rgba(96, 165, 250, 0.18);
  color: #93c5fd;
  border-color: rgba(96, 165, 250, 0.4);
}
.cache-no {
  background: var(--surface-alt);
  color: var(--text-soft);
  border: 1px solid var(--border);
}

/* History Evolution & Two-Version Regression Diff */
.hist-summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 12px;
  margin-bottom: 14px;
}
.hist-select {
  background: var(--surface);
  border: 1px solid var(--border-strong);
  color: var(--text);
  border-radius: 8px;
  padding: 6px 10px;
  font-size: 12.5px;
  font-family: var(--sans);
  max-width: 340px;
}
.hist-select:focus {
  outline: none;
  border-color: var(--accent);
}
.hist-control-lbl {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-muted);
}
.hist-delta-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}
.hist-delta-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 8px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  font-size: 12px;
  font-family: var(--mono);
}
.hist-diff-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 11px 14px;
  border-radius: 10px;
  margin-bottom: 12px;
  border: 1px solid var(--border);
  background: var(--surface-alt);
  font-size: 12.5px;
}
.hist-diff-banner.verdict-REGRESSION {
  border-color: color-mix(in srgb, var(--fail) 45%, transparent);
  background: color-mix(in srgb, var(--fail) 9%, var(--surface));
}
.hist-diff-banner.verdict-IMPROVED {
  border-color: color-mix(in srgb, var(--pass) 45%, transparent);
  background: color-mix(in srgb, var(--pass) 9%, var(--surface));
}
.hist-diff-banner.verdict-MIXED {
  border-color: color-mix(in srgb, var(--warn) 45%, transparent);
  background: color-mix(in srgb, var(--warn) 9%, var(--surface));
}
.hist-diff-stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}
.hist-stat-box {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 9px 12px;
}
.hist-stat-box .lbl {
  font-size: 11.5px;
  color: var(--text-soft);
}
.hist-stat-box .val {
  font-size: 19px;
  font-weight: 800;
  font-family: var(--mono);
  margin-top: 2px;
}
.hist-pos { color: var(--pass); font-weight: 700; }
.hist-neg { color: var(--fail); font-weight: 700; }
.hist-warn-box {
  background: color-mix(in srgb, var(--warn) 12%, var(--surface));
  border: 1px solid color-mix(in srgb, var(--warn) 40%, transparent);
  color: var(--text);
  border-radius: 8px;
  padding: 8px 12px;
  font-size: 12px;
  margin-bottom: 12px;
}
.hist-mini-btn {
  background: var(--surface-alt);
  border: 1px solid var(--border-strong);
  color: var(--text);
  border-radius: 6px;
  padding: 2px 7px;
  font-size: 11px;
  font-family: var(--mono);
  cursor: pointer;
}
.hist-mini-btn:hover {
  border-color: var(--accent);
  color: var(--accent);
}
.hist-sub-section {
  margin-top: 14px;
}
.hist-sub-section h4 {
  font-size: 13px;
  font-weight: 700;
  margin-bottom: 8px;
  color: var(--text);
}

/* Dynamic Instruction Profile */
.dynprof-kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.dynprof-seg {
  cursor: pointer;
  transition: opacity 0.14s ease;
}
.dynprof-seg:hover {
  opacity: 0.84;
}
.dynprof-note {
  font-size: 12px;
  color: var(--text-soft);
  margin-top: 8px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.dynprof-delta-pos { color: var(--pass); font-weight: 700; font-family: var(--mono); }
.dynprof-delta-neg { color: var(--warn); font-weight: 700; font-family: var(--mono); }
.dynprof-details summary {
  cursor: pointer;
  font-weight: 700;
  font-size: 13.5px;
  color: var(--text);
  padding: 4px 0;
  user-select: none;
}
.dynprof-details summary:hover {
  color: var(--accent);
}

/* Floating SVG Tooltip */
#tooltip {
  position: fixed;
  pointer-events: none;
  z-index: 100;
  background: rgba(15, 23, 42, 0.94);
  color: #f8fafc;
  padding: 8px 11px;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.45;
  box-shadow: 0 8px 24px rgba(0,0,0,0.25);
  max-width: 320px;
  display: none;
}
#tooltip .tt-title { font-weight: 700; font-family: var(--mono); margin-bottom: 3px; color: #93c5fd; }

.footer {
  margin-top: 40px;
  padding-top: 16px;
  border-top: 1px solid var(--border);
  font-size: 12px;
  color: var(--text-soft);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
}

@media print {
  .topbar, .controls-bar, .table-controls, #tooltip { display: none !important; }
  body { background: #fff; color: #000; }
  .card { box-shadow: none; break-inside: avoid; }
}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <span class="brand-badge" id="mode-badge">RISC-V EVAL</span>
      <h1 id="page-heading">__PAGE_TITLE__</h1>
    </div>
    <nav class="nav-links">
      <a href="#sec-leaderboard" id="nav-lb" style="display:none;">🏆 排行榜</a>
      <a href="#sec-overview">总览</a>
      <a href="#sec-perf">性能图表</a>
      <a href="#sec-diag">异常诊断</a>
      <a href="#sec-coverage" id="nav-cov" style="display:none;">指令覆盖热力图</a>
      <a href="#sec-dynprof" id="nav-dynprof" style="display:none;">🔥 动态指令画像</a>
      <a href="#sec-history" id="nav-history" style="display:none;">📈 历史演进</a>
      <a href="#sec-table">全量明细</a>
      <button class="btn" id="btn-theme" title="切换浅色/深色主题">🌗 主题</button>
      <button class="btn" id="btn-export-csv" title="导出当前表格为 CSV">⬇ CSV</button>
      <button class="btn btn-primary" onclick="window.print()" title="打印或导出 PDF">🖨 打印/PDF</button>
    </nav>
  </div>
</header>

<main class="container">
  <div class="meta-strip" id="meta-strip"></div>

  <section class="section" id="sec-leaderboard" style="display:none;margin-top:8px;">
    <div class="section-header">
      <h2>🏆 同一环境 · 同一测试集 综合排行榜（Leaderboard）</h2>
      <span class="section-sub" id="lb-formula-hint">基于全体参评核共同 PASS 交集几何平均归一化（基线不变性保证）</span>
    </div>
    <div class="card">
      <div class="lb-track-bar" id="lb-board-bar">
        <span class="lb-track-label">🏟️ 榜单模式：</span>
        <div class="pill-group" id="lb-board-pills">
          <button class="pill active" data-board="standard">🏛️ 标准榜（统一 -O2 · RV32I / IM / IMC 分榜）</button>
          <button class="pill" data-board="open">🚀 性能极限榜（可多编译方式 · 跨 ISA / 含消融）</button>
        </div>
        <span class="section-sub" id="lb-board-desc" style="margin-left:auto;"></span>
      </div>
      <div class="lb-track-bar" id="lb-track-bar" style="display:none;background:var(--surface-alt);border-color:var(--border);">
        <span class="lb-track-label">🏷️ ISA 赛道过滤：</span>
        <div class="pill-group" id="lb-track-pills"></div>
        <span class="section-sub" id="lb-track-note" style="margin-left:auto;"></span>
      </div>
      <div class="lb-track-bar" id="lb-cache-bar" style="display:none;background:var(--surface-alt);border-color:var(--border);">
        <span class="lb-track-label">💾 Cache 分组过滤：</span>
        <div class="pill-group" id="lb-cache-pills"></div>
        <span class="section-sub" id="lb-cache-note" style="margin-left:auto;"></span>
      </div>
      <div class="lb-controls">
        <div class="pill-group" id="lb-preset-pills">
          <button class="pill active" data-preset="balanced">⚖️ 均衡综合榜 (65/25/10)</button>
          <button class="pill" data-preset="speed">⚡ 纯速度榜 (90/10/0)</button>
          <button class="pill" data-preset="coremark">🏁 CoreMark 仿真榜</button>
          <button class="pill" data-preset="compliance">🛡️ 合规严谨榜 (40/60/0)</button>
        </div>
        <span class="section-sub" id="lb-active-note">拖动滑块可实时自定义评分权重并重排榜单</span>
      </div>
      <div class="slider-row" id="lb-sliders">
        <span style="font-weight:700;color:var(--text);">自定义权重：</span>
        <label class="slider-item">同频速度 <input type="range" id="w-perf" min="0" max="100" value="65"><span class="slider-pct" id="w-perf-lbl">65%</span></label>
        <label class="slider-item">功能合规 <input type="range" id="w-comp" min="0" max="100" value="25"><span class="slider-pct" id="w-comp-lbl">25%</span></label>
        <label class="slider-item">代码密度 <input type="range" id="w-code" min="0" max="100" value="10"><span class="slider-pct" id="w-code-lbl">10%</span></label>
        <span style="margin-left:auto;color:var(--text-soft);font-family:var(--mono);font-size:11.5px;">自动归一化至 100%</span>
      </div>
      <div class="table-wrap">
        <table class="data-table" id="lb-table">
          <thead id="lb-head"></thead>
          <tbody id="lb-body"></tbody>
        </table>
      </div>
      <div class="ppa-hint" id="lb-ppa-hint"></div>
    </div>

    <div class="section-header" style="margin-top:18px;">
      <h2 style="font-size:16px;">🔒 同环境 · 同测试集公平性契约（自动交叉核验）</h2>
      <span class="section-sub">以下控制变量由 runner.py 在评测时自动采集校验，确保跨核横向对比严格公平</span>
    </div>
    <div class="contract-grid" id="contract-grid"></div>
  </section>

  <section class="section" id="sec-overview">
    <div class="section-header">
      <h2>📊 评测总览与被测核规格</h2>
      <span class="section-sub">统一固定频率折算口径：100 MHz（1 µs = 100 cycles）· 统一 SRAM/MMIO Verilator 仿真底座</span>
    </div>
    <div class="kpi-grid" id="kpi-grid"></div>
    <div class="core-grid" id="core-grid"></div>
  </section>

  <section class="section" id="sec-perf">
    <div class="section-header">
      <h2 id="perf-title">⚡ 性能与能效可视化对比</h2>
      <span class="section-sub" id="perf-sub">悬停数据柱可查看精确周期、指令数、CPI 与 100 MHz 折算耗时</span>
    </div>

    <div class="card" style="margin-bottom: 16px;">
      <div class="controls-bar">
        <div class="pill-group" id="ratio-core-pills" style="display:none;"></div>
        <div class="pill-group" id="ratio-suite-pills">
          <button class="pill active" data-suite="all">全部层</button>
          <button class="pill" data-suite="isa">isa 合规层</button>
          <button class="pill" data-suite="custom">custom 专项层</button>
          <button class="pill" data-suite="bench">bench 综合层</button>
        </div>
        <div class="pill-group" id="ratio-sort-pills">
          <button class="pill active" data-sort="ratio-desc">按倍率降序</button>
          <button class="pill" data-sort="suite">按层级分组</button>
          <button class="pill" data-sort="name">按程序名</button>
        </div>
      </div>
      <div class="legend-row" id="chart-main-legend"></div>
      <div class="chart-box" id="chart-main"></div>
    </div>

    <div class="chart-grid-2">
      <div class="card">
        <div class="controls-bar" style="margin-bottom: 8px;">
          <strong style="font-size: 14px;" id="cpi-chart-title">逐程序 CPI 对比</strong>
          <div class="pill-group" id="cpi-suite-pills">
            <button class="pill active" data-suite="bench">bench</button>
            <button class="pill" data-suite="custom">custom</button>
            <button class="pill" data-suite="isa">isa</button>
            <button class="pill" data-suite="all">全部</button>
          </div>
        </div>
        <div class="legend-row" id="chart-cpi-legend"></div>
        <div class="chart-box" id="chart-cpi"></div>
      </div>

      <div class="card">
        <div class="controls-bar" style="margin-bottom: 8px;">
          <strong style="font-size: 14px;" id="aux-chart-title">CoreMark/MHz（仿真估算·非官方）与分层倍率</strong>
          <div class="pill-group" id="aux-mode-pills">
            <button class="pill active" data-mode="score">CoreMark & 分层汇总</button>
            <button class="pill" data-mode="size">.text 代码体积 (B)</button>
          </div>
        </div>
        <div class="legend-row" id="chart-aux-legend"></div>
        <div class="chart-box" id="chart-aux"></div>
      </div>
    </div>
  </section>

  <section class="section" id="sec-diag">
    <div class="section-header">
      <h2>🔍 异常、失败与 ISA 兼容跳过诊断</h2>
      <span class="section-sub">自动关联非 PASS 项与 Verilator 仿真日志末尾证据，便于定位 RTL 缺陷或 ISA 扩展差异</span>
    </div>
    <div id="diag-container"></div>
  </section>

  <section class="section" id="sec-coverage" style="display:none;">
    <div class="section-header">
      <h2>🧬 静态指令覆盖热力图（54 指令 × 4 层）与 10 维微架构压力</h2>
      <span class="section-sub" id="cov-sub">基于 objdump -d -M no-aliases 反汇编统计（含 RVC 压缩指令去别名还原）</span>
    </div>
    <div class="cov-layer-grid" id="cov-layer-grid"></div>

    <div class="card" style="margin-bottom: 16px;">
      <div class="controls-bar">
        <div class="pill-group" id="hm-filter-pills">
          <button class="pill active" data-filter="all">全部 54 条</button>
          <button class="pill" data-filter="RV32I">RV32I (40)</button>
          <button class="pill" data-filter="RV32M">RV32M (8)</button>
          <button class="pill" data-filter="Zicsr">Zicsr (6)</button>
          <button class="pill" data-filter="partial">单层存在盲区</button>
        </div>
        <div class="legend-row" style="margin:0;">
          <span class="legend-item"><span class="legend-swatch hm-0" style="border:1px solid var(--border-strong);"></span>0 (盲区)</span>
          <span class="legend-item"><span class="legend-swatch hm-1"></span>1–10</span>
          <span class="legend-item"><span class="legend-swatch hm-2"></span>11–100</span>
          <span class="legend-item"><span class="legend-swatch hm-3"></span>101–1000</span>
          <span class="legend-item"><span class="legend-swatch hm-4"></span>1000+</span>
        </div>
      </div>
      <div class="heatmap-wrap" id="heatmap-wrap"></div>
    </div>

    <div class="card">
      <div class="controls-bar" style="margin-bottom: 10px;">
        <strong style="font-size: 14px;">10 维微架构压力覆盖分布（点击维度可联动筛选下方全量明细表）</strong>
        <button class="btn" id="btn-clear-dim" style="display:none;">清除维度筛选</button>
      </div>
      <div class="dim-bars" id="dim-bars"></div>
    </div>
  </section>

  <section class="section" id="sec-dynprof" style="display:none;">
    <div class="section-header">
      <h2>🔥 运行时动态指令执行画像（Dynamic Instruction Mix）</h2>
      <span class="section-sub" id="dynprof-sub">基于退休 PC 频次直方图 × 反汇编精确关联（零外部 CDN SVG · 严守 隐藏赛道聚合脱敏）</span>
    </div>
    <div class="dynprof-kpi-grid" id="dynprof-kpi-grid"></div>
    <div class="card" style="margin-bottom: 16px;">
      <div class="controls-bar">
        <div class="pill-group" id="dynprof-mode-pills">
          <button class="pill active" data-dmode="weighted">📊 赛道指令加权</button>
          <button class="pill" data-dmode="macro" id="dynprof-pill-macro">⚖️ 赛道宏平均</button>
          <button class="pill" data-dmode="static" id="dynprof-pill-static">🔬 静态代码对照</button>
          <button class="pill" data-dmode="programs" id="dynprof-pill-progs">📋 公开单题明细</button>
        </div>
        <div class="legend-row" id="dynprof-legend" style="margin:0;"></div>
      </div>
      <div class="chart-box" id="dynprof-svg-box"></div>
      <div class="dynprof-note" id="dynprof-note"></div>
    </div>
    <div class="card">
      <div class="controls-bar" style="margin-bottom: 8px;">
        <strong style="font-size: 14px;">分赛道动态占比与静态→动态热点漂移汇总表</strong>
        <span class="section-sub" id="dynprof-table-hint"></span>
      </div>
      <div class="table-wrap">
        <table class="data-table" id="dynprof-track-table">
          <thead id="dynprof-track-head"></thead>
          <tbody id="dynprof-track-body"></tbody>
        </table>
      </div>
      <details class="dynprof-details" id="dynprof-prog-details" style="margin-top:14px;display:none;">
        <summary id="dynprof-prog-summary">展开公开程序逐项动态指令明细</summary>
        <div class="table-wrap" style="margin-top:10px;">
          <table class="data-table" id="dynprof-prog-table">
            <thead id="dynprof-prog-head"></thead>
            <tbody id="dynprof-prog-body"></tbody>
          </table>
        </div>
      </details>
    </div>
  </section>

  <section class="section" id="sec-history" style="display:none;">
    <div class="section-header">
      <h2>📈 历史演进趋势与跨版本回归 Diff</h2>
      <span class="section-sub" id="hist-sub">基于不可变追加哈希链账本 history/leaderboard_history.jsonl（零 CDN 离线渲染 · 严守 脱敏边界）</span>
    </div>
    <div class="hist-summary-grid" id="hist-summary-grid"></div>
    <div class="controls-bar" style="margin-bottom:12px;">
      <div class="pill-group" id="hist-view-pills">
        <button class="pill active" data-hview="all">📊 全部视图</button>
        <button class="pill" data-hview="trend">📈 趋势折线图</button>
        <button class="pill" data-hview="diff">🔁 双版本回归 Diff</button>
        <button class="pill" data-hview="ledger">🧾 不可变快照台账</button>
      </div>
      <span class="section-sub" id="hist-chain-note" style="margin-left:auto;"></span>
    </div>

    <div class="card" id="hist-card-trend" style="margin-bottom:16px;">
      <div class="controls-bar">
        <label class="hist-control-lbl">指标
          <select id="hist-metric-select" class="hist-select"></select>
        </label>
        <label class="hist-control-lbl">榜单
          <select id="hist-board-select" class="hist-select"></select>
        </label>
        <label class="hist-control-lbl">测试集
          <select id="hist-suite-select" class="hist-select"></select>
        </label>
        <div class="pill-group" id="hist-core-pills"></div>
      </div>
      <div class="legend-row" id="hist-trend-legend"></div>
      <div class="chart-box" id="hist-trend-chart"></div>
      <div class="hist-delta-chips" id="hist-delta-chips"></div>
    </div>

    <div class="card" id="hist-card-diff" style="margin-bottom:16px;">
      <div class="controls-bar">
        <label class="hist-control-lbl">基线 (Base)
          <select id="hist-diff-base" class="hist-select"></select>
        </label>
        <label class="hist-control-lbl">目标 (Target)
          <select id="hist-diff-target" class="hist-select"></select>
        </label>
        <button class="btn" id="btn-hist-swap" title="交换 Base 与 Target">⇄ 交换</button>
        <button class="btn" id="btn-hist-latest" title="对比最新两版">最新两版</button>
        <label class="hist-control-lbl">核筛选
          <select id="hist-diff-core" class="hist-select"></select>
        </label>
        <label class="hist-control-lbl">周期阈值
          <select id="hist-diff-thresh" class="hist-select">
            <option value="0.5">±0.5%</option>
            <option value="1">±1.0%</option>
            <option value="2" selected>±2.0% (默认)</option>
            <option value="5">±5.0%</option>
            <option value="10">±10.0%</option>
          </select>
        </label>
      </div>
      <div id="hist-diff-body"></div>
    </div>

    <div class="card" id="hist-card-ledger">
      <div class="controls-bar" style="margin-bottom:8px;">
        <strong style="font-size:14px;">🧾 不可变历史快照台账（按入账时间倒序 · 点击可设为 Diff 基线或目标）</strong>
        <span class="section-sub" id="hist-ledger-hint"></span>
      </div>
      <div class="table-wrap">
        <table class="data-table" id="hist-ledger-table">
          <thead>
            <tr>
              <th class="center">#</th>
              <th class="left">Snapshot ID</th>
              <th class="left">UTC 时间</th>
              <th class="center">模式 / 榜单</th>
              <th class="center">Suite</th>
              <th class="center">Commit</th>
              <th class="left">标签</th>
              <th class="left">核心概要</th>
              <th class="center">快速对比</th>
            </tr>
          </thead>
          <tbody id="hist-ledger-body"></tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="section" id="sec-table">
    <div class="section-header">
      <h2>📋 全量逐程序评测明细（点击行可展开属性与日志）</h2>
      <span class="section-sub" id="table-count-hint"></span>
    </div>
    <div class="card">
      <div class="table-controls">
        <input type="search" id="search-box" class="search-input" placeholder="搜索程序名、路径或维度...">
        <div class="pill-group" id="tbl-suite-pills">
          <button class="pill active" data-suite="all">全部层</button>
          <button class="pill" data-suite="isa">isa</button>
          <button class="pill" data-suite="custom">custom</button>
          <button class="pill" data-suite="bench">bench</button>
        </div>
        <div class="pill-group" id="tbl-status-pills">
          <button class="pill active" data-status="all">全部状态</button>
          <button class="pill" data-status="pass">全 PASS</button>
          <button class="pill" data-status="nonpass">含非 PASS</button>
          <button class="pill" data-status="fail">含 FAIL</button>
          <button class="pill" data-status="skip">含 SKIP</button>
        </div>
        <div class="pill-group" id="tbl-vis-pills" style="display:none;">
          <button class="pill active" data-vis="all">全部可见性</button>
          <button class="pill" data-vis="public">公开集</button>
          <button class="pill" data-vis="hidden">🔒 隐藏集</button>
        </div>
        <span id="active-dim-chip"></span>
      </div>
      <div class="table-wrap">
        <table class="data-table" id="main-table">
          <thead id="table-head"></thead>
          <tbody id="table-body"></tbody>
        </table>
      </div>
    </div>
  </section>

  <footer class="footer" id="footer"></footer>
</main>

<div id="tooltip"></div>

<script id="report-data" type="application/json">__REPORT_JSON__</script>
<script>
(function () {
  "use strict";

  const DATA = JSON.parse(document.getElementById("report-data").textContent);
  const IS_COMPARE = DATA.mode === "compare";
  const CORES = DATA.cores || [];
  const BASE_CORE = DATA.baseline || CORES[0];
  const OTHER_CORES = CORES.filter(c => c !== BASE_CORE);
  const CORE_A = CORES[0];
  const CORE_B = CORES.length > 1 ? CORES[1] : null;
  const META_A = DATA.core_meta[CORE_A];

  // N 核配色表（蓝 / 青绿 / 琥珀 / 紫 / 粉 / 靛蓝）
  const CORE_PALETTE = ["#2563eb", "#0d9488", "#f59e0b", "#7c3aed", "#db2777", "#0891b2"];
  const CORE_COLOR = {};
  CORES.forEach((cn, i) => {
    CORE_COLOR[cn] = i === 0 ? "var(--core-a)" : (CORES.length === 2 ? "var(--core-b)" : CORE_PALETTE[i % CORE_PALETTE.length]);
  });

  function rowRatio(r, cn) {
    if (r.cycle_ratios && r.cycle_ratios[cn] !== undefined && r.cycle_ratios[cn] !== null) {
      return Number(r.cycle_ratios[cn]);
    }
    if (cn === CORE_B && r.cycle_ratio_b_over_a !== undefined && r.cycle_ratio_b_over_a !== null) {
      return Number(r.cycle_ratio_b_over_a);
    }
    return null;
  }

  function coreGeomean(cn) {
    const gmAll = DATA.geomean_cycle_ratio_over_baseline || {};
    if (gmAll[cn] !== undefined && gmAll[cn] !== null) return Number(gmAll[cn]);
    if (cn === CORE_B && DATA.geomean_cycle_ratio_b_over_a) return Number(DATA.geomean_cycle_ratio_b_over_a);
    return null;
  }

  const STATUS_COLORS = {
    PASS: "#16a34a",
    FAIL_WRONG_RESULT: "#dc2626",
    FAIL_COMPILE: "#b91c1c",
    FAIL_SIM_ERROR: "#ef4444",
    TIMEOUT: "#d97706",
    SKIP_INCOMPATIBLE: "#94a3b8",
    SKIP_FUNC_GATE: "#f59e0b",
  };
  const SUITE_COLORS = {
    isa: "var(--isa-color)",
    custom: "var(--custom-color)",
    bench: "var(--bench-color)",
  };

  function esc(v) {
    if (v === null || v === undefined) return "";
    return String(v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtInt(n) {
    if (n === null || n === undefined) return "-";
    return Number(n).toLocaleString("en-US");
  }

  function fmtNum(n, digits = 2) {
    if (n === null || n === undefined) return "-";
    return Number(n).toFixed(digits);
  }

  // Tooltip controller
  const tooltip = document.getElementById("tooltip");
  function showTip(evt, htmlContent) {
    tooltip.innerHTML = htmlContent;
    tooltip.style.display = "block";
    moveTip(evt);
  }
  function moveTip(evt) {
    const pad = 14;
    const rect = tooltip.getBoundingClientRect();
    let x = evt.clientX + pad;
    let y = evt.clientY + pad;
    if (x + rect.width > window.innerWidth - 10) x = evt.clientX - rect.width - pad;
    if (y + rect.height > window.innerHeight - 10) y = evt.clientY - rect.height - pad;
    tooltip.style.left = Math.max(8, x) + "px";
    tooltip.style.top = Math.max(8, y) + "px";
  }
  function hideTip() {
    tooltip.style.display = "none";
  }

  // Theme toggle
  const savedTheme = localStorage.getItem("riscv-eval-theme");
  if (savedTheme === "dark") document.documentElement.setAttribute("data-theme", "dark");
  document.getElementById("btn-theme").addEventListener("click", () => {
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    document.documentElement.setAttribute("data-theme", isDark ? "light" : "dark");
    localStorage.setItem("riscv-eval-theme", isDark ? "light" : "dark");
  });

  // Header & Meta Strip
  document.getElementById("mode-badge").textContent = IS_COMPARE
    ? (CORES.length > 2 ? `${CORES.length}-CORE LEADERBOARD` : "DUAL-CORE COMPARE")
    : "SINGLE-CORE EVAL";
  document.getElementById("meta-strip").innerHTML = [
    `<span>评测数据时间：<code>${esc(DATA.generated_at)}</code></span>`,
    `<span>报告构建时间：<code>${esc(DATA.report_built_at)}</code></span>`,
    `<span>数据源：<code>${esc(DATA.source_json)}</code></span>`,
    DATA.audience === "maintainer" ? `<span>报告视角：<span class="badge st-TIMEOUT">🛠️ 维护者完整视角</span></span>` : "",
    DATA.coverage ? `<span>覆盖矩阵：<code>${esc(DATA.coverage.source_path)}</code></span>` : "",
    DATA.dynamic_profile ? `<span>动态画像：<code>${esc(DATA.dynamic_profile.source_path)}</code></span>` : "",
    DATA.history ? `<span>历史账本：<code>${esc(DATA.history.source_path)} (${DATA.history.included_records} 快照${DATA.history.chain_integrity?.valid ? " · 链完好" : " · 链异常"})</code></span>` : "",
    DATA.suite_profile ? `<span>测试组合：<code>${esc(DATA.suite_profile.name)} (${esc(DATA.suite_profile.selected_count)} 项)</code></span>` : "",
    DATA.tier_summary ? `<span>评测档位：<span class="badge ${DATA.tier_summary.effective_tier === "formal_hardware" ? "st-PASS" : (DATA.tier_summary.effective_tier === "mixed" ? "st-FAIL_WRONG_RESULT" : "st-TIMEOUT")}">${esc(DATA.tier_summary.label_zh || DATA.tier_summary.effective_tier)}</span></span>` : "",
    (!IS_COMPARE && DATA.certification) ? `<span>合规认证：<span class="badge ${DATA.certification.status === "CERTIFIED" ? "st-PASS" : (DATA.certification.status === "DISQUALIFIED" ? "st-FAIL_WRONG_RESULT" : "st-SKIP_INCOMPATIBLE")}">${esc(DATA.certification.status)}</span></span>` : "",
    (!IS_COMPARE && DATA.rerun_summary) ? `<span>重跑合并：<code>重跑 ${DATA.rerun_summary.rerun_count} / 修复 ${(DATA.rerun_summary.recovered_tests || []).length}</code></span>` : "",
    `<span>程序总数：<code>${DATA.total_programs}</code></span>`,
  ].filter(Boolean).join("");

  // Section 1: KPI Cards
  function renderKPIs() {
    const cards = [];
    if (IS_COMPARE) {
      const passSummary = CORES.map(cn => `${cn}:${(DATA.counts[cn] || {}).PASS || 0}`).join(" · ");
      cards.push({
        label: "全体共同 PASS 规模",
        val: `${DATA.common_pass_count} / ${DATA.total_programs}`,
        sub: `各核 PASS：${passSummary}`,
        color: "var(--pass)",
      });

      const gmPairs = OTHER_CORES
        .map(cn => ({ cn, gm: coreGeomean(cn) }))
        .filter(x => x.gm !== null)
        .sort((a, b) => a.gm - b.gm);
      if (CORES.length === 2 && gmPairs.length === 1) {
        cards.push({
          label: `同频周期比 (${CORE_B} / ${BASE_CORE})`,
          val: `${fmtNum(gmPairs[0].gm, 2)}×`,
          sub: `${DATA.common_pass_count} 项共同 PASS 几何平均（${BASE_CORE} 领先）`,
          color: "var(--core-a)",
        });
      } else if (gmPairs.length > 0) {
        cards.push({
          label: `同频周期比 (vs ${BASE_CORE})`,
          val: gmPairs.map(x => `${fmtNum(x.gm, 2)}×`).join(" / "),
          sub: gmPairs.map(x => `${x.cn}: ${fmtNum(x.gm, 2)}×`).join(" · "),
          color: "var(--core-a)",
        });
      }

      const cpiVals = CORES.map(cn => fmtNum(DATA.avg_cpi[cn], 2));
      cards.push({
        label: "共同 PASS 均值 CPI",
        val: cpiVals.join(" / "),
        sub: CORES.map((cn, i) => `${cn}=${cpiVals[i]}`).join(" · "),
        color: "var(--custom-color)",
      });

      if (DATA.has_hidden) {
        const pubCnt = DATA.rows.filter(r => r.visibility !== "hidden").length;
        const hidCnt = DATA.rows.filter(r => r.visibility === "hidden").length;
        const vsMap = DATA.visibility_summary || {};
        const hidSub = CORES.map(cn => {
          const hs = vsMap[cn]?.hidden;
          const hp = hs ? hs.pass : DATA.rows.filter(r => r.visibility === "hidden" && r[cn]?.status === "PASS").length;
          return `${cn}:${hp}/${hidCnt}`;
        }).join(" · ");
        cards.push({
          label: "🔒 公开 / 隐藏规模",
          val: `公 ${pubCnt} · 隐 ${hidCnt}`,
          sub: `隐藏 PASS：${hidSub}（防作弊脱敏）`,
          color: "var(--warn)",
        });
      }
      if (DATA.coremark_scores && DATA.coremark_scores.length > 0) {
        const cm3 = DATA.coremark_scores.find(x => x.name === "coremark_o3");
        const cm2 = DATA.coremark_scores.find(x => x.name === "coremark_o2") || DATA.coremark_scores[0];
        const primaryCm = cm3 || cm2;
        cards.push({
          label: cm3 ? `CoreMark/MHz 仿真估算 (${primaryCm.name})` : `CoreMark/MHz 仿真估算 (统一 -O2)`,
          val: CORES.map(cn => fmtNum(primaryCm[cn], 2)).join(" / "),
          sub: (cm3 && cm2
            ? `-O2: ${CORES.map(cn => `${cn} ${fmtNum(cm2[cn], 3)}`).join(" · ")}`
            : CORES.map(cn => `${cn}: ${fmtNum(primaryCm[cn], 3)}`).join(" · ")) + " · MMIO 计时 · 非官方",
          color: "var(--bench-color)",
        });
      }
    } else {
      const ca = DATA.counts[CORE_A] || {};
      const fails = (ca.FAIL_WRONG_RESULT || 0) + (ca.FAIL_COMPILE || 0) + (ca.FAIL_SIM_ERROR || 0) + (ca.TIMEOUT || 0);
      const gated = ca.SKIP_FUNC_GATE || 0;
      const certSt = DATA.certification?.status;
      cards.push({
        label: certSt ? `通过率 · ${certSt}` : "通过率 (PASS)",
        val: `${ca.PASS || 0} / ${DATA.total_programs}`,
        sub: `SKIP: ${ca.SKIP_INCOMPATIBLE || 0}${gated ? ` · 门禁跳过: ${gated}` : ""} · FAIL/TIMEOUT: ${fails}`,
        color: fails === 0 ? "var(--pass)" : "var(--fail)",
      });
      cards.push({
        label: "PASS 均值 CPI",
        val: DATA.avg_cpi[CORE_A] ? fmtNum(DATA.avg_cpi[CORE_A], 2) : "-",
        sub: `${META_A.architecture}`,
        color: "var(--core-a)",
      });
      if (DATA.has_hidden) {
        const vs = DATA.visibility_summary;
        const pubP = vs?.public?.pass ?? DATA.rows.filter(r => r.visibility !== "hidden" && r.status === "PASS").length;
        const pubT = vs?.public?.total ?? DATA.rows.filter(r => r.visibility !== "hidden").length;
        const hidP = vs?.hidden?.pass ?? DATA.rows.filter(r => r.visibility === "hidden" && r.status === "PASS").length;
        const hidT = vs?.hidden?.total ?? DATA.rows.filter(r => r.visibility === "hidden").length;
        const hidRate = vs?.hidden?.compat_pass_rate_pct;
        cards.push({
          label: "🔒 公开 / 隐藏分项",
          val: `公 ${pubP}/${pubT} · 隐 ${hidP}/${hidT}`,
          sub: `隐藏通过率 ${hidRate != null ? hidRate.toFixed(1) + "%" : "-"} · 失败已脱敏隔离`,
          color: (vs?.hidden?.fail || 0) === 0 ? "var(--pass)" : "var(--warn)",
        });
      }
      if (DATA.coremark_scores && DATA.coremark_scores.length > 0) {
        const best = DATA.coremark_scores[DATA.coremark_scores.length - 1];
        cards.push({
          label: "CoreMark/MHz (仿真估算)",
          val: fmtNum(best[CORE_A], 3),
          sub: DATA.coremark_scores.map(x => `${x.name}: ${fmtNum(x[CORE_A], 3)}`).join(" · ") + " · 非官方",
          color: "var(--bench-color)",
        });
      }
    }

    if (DATA.coverage && DATA.coverage.total) {
      const t = DATA.coverage.total;
      cards.push({
        label: "静态 ISA 全景覆盖",
        val: `${t.rv32i_hit}/40 · ${t.rv32m_hit}/8 · ${t.zicsr_hit}/6`,
        sub: `RV32I ${t.rv32i_pct}% · RV32M ${t.rv32m_pct}% · Zicsr ${t.zicsr_pct}% (${fmtInt(t.total_insts)} 指令)`,
        color: "var(--isa-color)",
      });
    }

    document.getElementById("kpi-grid").innerHTML = cards.map(c => `
      <div class="card kpi-card">
        <div class="kpi-label">${esc(c.label)}</div>
        <div class="kpi-val" style="color:${c.color};">${esc(c.val)}</div>
        <div class="kpi-sub">${esc(c.sub)}</div>
      </div>
    `).join("");
  }

  // Core Spec Cards
  function renderCoreCards() {
    const htmlCards = DATA.cores.map((cname, idx) => {
      const m = DATA.core_meta[cname];
      const cnt = DATA.counts[cname] || {};
      const total = Object.values(cnt).reduce((a, b) => a + b, 0) || DATA.total_programs || 1;
      const dotColor = CORE_COLOR[cname] || "var(--accent)";
      const segs = DATA.status_order
        .filter(st => (cnt[st] || 0) > 0)
        .map(st => `<div class="status-bar-seg" style="width:${((cnt[st] / total) * 100).toFixed(2)}%;background:${STATUS_COLORS[st]};" title="${st}: ${cnt[st]}"></div>`)
        .join("");
      const pills = DATA.status_order
        .filter(st => (cnt[st] || 0) > 0)
        .map(st => `<span class="badge st-${st}">${st}: ${cnt[st]}</span>`)
        .join("");
      const exts = (m.effective_isa || m.extensions || []).join(", ") || "-";
      const priv = (m.priv_modes && m.priv_modes.length) ? m.priv_modes.join(", ") : "无 (仅用户只读计数器)";
      const prof = m.isa_profile || "RV32I";
      const probeHtml = renderProbeChip(m.isa_probe);
      const prov = m.provenance_attestation;
      const provRow = prov ? `<tr><td>场景 A 溯源</td><td>${prov.digest_ok ? "✅" : "⚠️"} <code>${esc((prov.pinned_commit || "").slice(0, 12))}</code> · RTL <code>${esc((prov.rtl_tree_sha256 || "").slice(0, 12))}</code>${prov.snapshot_archive ? ` · <span class="badge st-PASS">快照已归档</span>` : ""}</td></tr>` : "";
      return `
        <div class="card">
          <div class="core-card-head">
            <div class="core-title"><span class="core-dot" style="background:${dotColor};"></span>${esc(m.display_name)}</div>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              ${renderIsaBadge(prof)}
              <span class="tag">${esc(m.language)} · ${esc(m.backend)}</span>
            </div>
          </div>
          ${m.description ? `<p class="core-desc">${esc(m.description)}</p>` : ""}
          <table class="spec-table">
            <tr><td>ISA Profile / 赛道</td><td>${renderIsaBadge(prof)}${probeHtml}</td></tr>
            <tr><td>微架构</td><td>${esc(m.architecture)}</td></tr>
            <tr><td>ISA 扩展</td><td><code>${esc(exts)}</code></td></tr>
            <tr><td>特权模式</td><td>${esc(priv)}</td></tr>
            <tr><td>计数器来源</td><td><code>${esc(m.cycles_source)}</code> / <code>${esc(m.instret_source)}</code></td></tr>
            <tr><td>开源协议</td><td>${esc(m.license || "-")} ${m.upstream ? `· <span style="color:var(--text-soft)">${esc(m.upstream)}</span>` : ""}</td></tr>
            ${provRow}
          </table>
          <div class="status-bar">${segs}</div>
          <div class="status-pills">${pills}</div>
        </div>
      `;
    }).join("");
    document.getElementById("core-grid").innerHTML = htmlCards;
  }

  // Section 2: Main Chart (N-Core Cycle Ratio in Compare Mode; CPI Ranking in Single Mode)
  let mainSuiteFilter = "all";
  let mainSortMode = "ratio-desc";
  let mainCoreFilter = "all";

  if (IS_COMPARE && OTHER_CORES.length > 1) {
    const cp = document.getElementById("ratio-core-pills");
    cp.style.display = "flex";
    cp.innerHTML = `<button class="pill active" data-core="all">全部对比核 (vs ${esc(BASE_CORE)})</button>` +
      OTHER_CORES.map(cn => `<button class="pill" data-core="${esc(cn)}">${esc(cn)} / ${esc(BASE_CORE)}</button>`).join("");
  }

  function renderMainChart() {
    const container = document.getElementById("chart-main");
    const legend = document.getElementById("chart-main-legend");

    let items = [];
    const activeCompareCores = (IS_COMPARE && mainCoreFilter === "all") ? OTHER_CORES : (IS_COMPARE ? [mainCoreFilter] : []);
    const isMultiBar = IS_COMPARE && activeCompareCores.length > 1;

    if (IS_COMPARE) {
      items = DATA.rows
        .filter(r => mainSuiteFilter === "all" || r.suite === mainSuiteFilter)
        .map(r => {
          const vals = {};
          let maxR = null;
          activeCompareCores.forEach(cn => {
            const v = rowRatio(r, cn);
            vals[cn] = v;
            if (v !== null && (maxR === null || v > maxR)) maxR = v;
          });
          return { name: r.name, suite: r.suite, value: maxR, vals, row: r };
        })
        .filter(d => d.value !== null);

      if (isMultiBar) {
        legend.innerHTML = activeCompareCores.map(cn => {
          const gm = coreGeomean(cn);
          return `<span class="legend-item"><span class="legend-swatch" style="background:${CORE_COLOR[cn]}"></span>${esc(cn)} / ${esc(BASE_CORE)}（几何平均 <b>${gm ? fmtNum(gm, 2) + "×" : "-"}</b>）</span>`;
        }).join("") + `<span class="legend-item" style="margin-left:auto;font-family:var(--mono);">越短表示越接近基线核 ${esc(BASE_CORE)} (1.00×)</span>`;
      } else {
        const cn = activeCompareCores[0];
        const gm = coreGeomean(cn);
        legend.innerHTML = `
          <span class="legend-item"><span class="legend-swatch" style="background:var(--isa-color)"></span>isa 合规层</span>
          <span class="legend-item"><span class="legend-swatch" style="background:var(--custom-color)"></span>custom 专项层</span>
          <span class="legend-item"><span class="legend-swatch" style="background:var(--bench-color)"></span>bench 综合层</span>
          <span class="legend-item" style="margin-left:auto;font-family:var(--mono);">虚线 = ${esc(cn)}/${esc(BASE_CORE)} 几何平均 (${gm ? fmtNum(gm, 2) + "×" : "-"})</span>
        `;
      }
    } else {
      document.getElementById("perf-title").textContent = `⚡ ${META_A.display_name} 性能指标分布`;
      const sortBtn = document.querySelector('#ratio-sort-pills .pill[data-sort="ratio-desc"]');
      if (sortBtn) sortBtn.textContent = "按 CPI 降序";
      items = DATA.rows
        .filter(r => r.status === "PASS" && r.cpi !== null && r.cpi !== undefined)
        .filter(r => mainSuiteFilter === "all" || r.suite === mainSuiteFilter)
        .map(r => ({
          name: r.name,
          suite: r.suite,
          value: Number(r.cpi),
          row: r,
        }));
      legend.innerHTML = `
        <span class="legend-item"><span class="legend-swatch" style="background:var(--isa-color)"></span>isa 合规层</span>
        <span class="legend-item"><span class="legend-swatch" style="background:var(--custom-color)"></span>custom 专项层</span>
        <span class="legend-item"><span class="legend-swatch" style="background:var(--bench-color)"></span>bench 综合层</span>
        <span class="legend-item" style="margin-left:auto;font-family:var(--mono);">虚线 = PASS 均值 CPI (${fmtNum(DATA.avg_cpi[CORE_A], 2)})</span>
      `;
    }

    if (mainSortMode === "ratio-desc") {
      items.sort((a, b) => b.value - a.value);
    } else if (mainSortMode === "name") {
      items.sort((a, b) => a.name.localeCompare(b.name));
    } else {
      const order = { bench: 0, custom: 1, isa: 2 };
      items.sort((a, b) => (order[a.suite] ?? 9) - (order[b.suite] ?? 9) || b.value - a.value);
    }

    if (items.length === 0) {
      container.innerHTML = `<div style="padding:20px;color:var(--text-soft);">当前筛选条件下无数据。</div>`;
      return;
    }

    const rowH = isMultiBar ? Math.max(26, activeCompareCores.length * 11 + 8) : 24;
    const padL = 135;
    const padR = 78;
    const padT = 26;
    const padB = 28;
    const W = 980;
    const plotW = W - padL - padR;
    const H = padT + items.length * rowH + padB;
    const refVals = IS_COMPARE
      ? activeCompareCores.map(cn => ({ cn, val: coreGeomean(cn) })).filter(x => x.val)
      : (DATA.avg_cpi[CORE_A] ? [{ cn: CORE_A, val: DATA.avg_cpi[CORE_A] }] : []);
    const maxVal = Math.max(...items.map(d => d.value), ...refVals.map(x => x.val), 1) * 1.12;
    const xScale = v => padL + (v / maxVal) * plotW;

    const ticks = [];
    const step = maxVal <= 4 ? 0.5 : (maxVal <= 8 ? 1 : 2);
    for (let t = 0; t <= maxVal + 0.001; t += step) ticks.push(Number(t.toFixed(2)));

    let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Performance Ratio Chart">`;
    ticks.forEach(t => {
      const x = xScale(t);
      svg += `<line x1="${x}" y1="${padT - 4}" x2="${x}" y2="${H - padB}" stroke="var(--border)" stroke-width="1"/>`;
      svg += `<text x="${x}" y="${H - 8}" text-anchor="middle" font-size="11" fill="var(--text-soft)" font-family="var(--mono)">${IS_COMPARE ? t + "×" : t}</text>`;
    });

    // 1.0x baseline guide in compare mode
    if (IS_COMPARE && xScale(1) < W - padR) {
      const bx1 = xScale(1);
      svg += `<line x1="${bx1}" y1="${padT - 4}" x2="${bx1}" y2="${H - padB}" stroke="var(--core-a)" stroke-width="1" stroke-dasharray="2,3" opacity="0.5"/>`;
    }

    // Geomean / Avg reference lines
    refVals.forEach((rv, rIdx) => {
      const rx = xScale(rv.val);
      const col = isMultiBar ? CORE_COLOR[rv.cn] : "var(--fail)";
      svg += `<line x1="${rx}" y1="${padT - 8}" x2="${rx}" y2="${H - padB}" stroke="${col}" stroke-width="1.5" stroke-dasharray="5,4" opacity="0.55"/>`;
      const lblY = padT - 10;
      const lbl = IS_COMPARE
        ? (isMultiBar ? `${rv.cn} ${fmtNum(rv.val, 2)}×` : `Geomean ${fmtNum(rv.val, 2)}×`)
        : `Avg ${fmtNum(rv.val, 2)}`;
      svg += `<text x="${rx}" y="${lblY}" text-anchor="middle" font-size="10.5" font-weight="700" fill="${col}" font-family="var(--mono)">${esc(lbl)}</text>`;
    });

    items.forEach((d, idx) => {
      const y = padT + idx * rowH;
      const cy = y + rowH / 2;
      svg += `<g class="bar-hit" data-idx="${idx}" style="cursor:pointer;">`;
      svg += `<rect x="0" y="${y}" width="${W}" height="${rowH}" fill="transparent"/>`;
      svg += `<text x="${padL - 10}" y="${cy + 4}" text-anchor="end" font-size="11.5" fill="var(--text)" font-family="var(--mono)">${esc(d.name)}</text>`;
      if (isMultiBar) {
        const subH = Math.max(7, Math.floor((rowH - 8) / activeCompareCores.length) - 1);
        activeCompareCores.forEach((cn, ci) => {
          const v = d.vals[cn];
          if (v === null || v === undefined) return;
          const by = y + 4 + ci * (subH + 2);
          const bx = xScale(v);
          svg += `<rect x="${padL}" y="${by}" width="${Math.max(2, bx - padL)}" height="${subH}" rx="3" fill="${CORE_COLOR[cn]}" opacity="0.9"/>`;
          svg += `<text x="${bx + 5}" y="${by + subH - 1}" font-size="9.5" font-weight="700" fill="${CORE_COLOR[cn]}" stroke="var(--surface)" stroke-width="3" paint-order="stroke" font-family="var(--mono)">${fmtNum(v, 2)}×</text>`;
        });
      } else {
        const bx = xScale(d.value);
        const col = SUITE_COLORS[d.suite] || "var(--accent)";
        svg += `<rect x="${padL}" y="${y + 4}" width="${Math.max(2, bx - padL)}" height="${rowH - 8}" rx="4" fill="${col}" opacity="0.86"/>`;
        svg += `<text x="${bx + 6}" y="${cy + 4}" font-size="11" font-weight="700" fill="var(--text-muted)" font-family="var(--mono)">${IS_COMPARE ? fmtNum(d.value, 2) + "×" : fmtNum(d.value, 2)}</text>`;
      }
      svg += `</g>`;
    });
    svg += `</svg>`;
    container.innerHTML = svg;

    container.querySelectorAll(".bar-hit").forEach(el => {
      const d = items[Number(el.getAttribute("data-idx"))];
      el.addEventListener("mouseenter", evt => {
        if (IS_COMPARE) {
          const lines = [`<div class="tt-title">${esc(d.name)} (${esc(d.suite)})</div>`];
          CORES.forEach(cn => {
            const rc = d.row[cn] || {};
            const rt = cn === BASE_CORE ? "1.00× (基线)" : (rowRatio(d.row, cn) ? `${fmtNum(rowRatio(d.row, cn), 3)}×` : "-");
            lines.push(`<div><b>${esc(cn)}</b>: ${fmtInt(rc.cycles)} cyc · CPI ${fmtNum(rc.cpi)} · ${rt} (${esc(rc.status)})</div>`);
          });
          showTip(evt, lines.join(""));
        } else {
          showTip(evt, `
            <div class="tt-title">${esc(d.name)} (${esc(d.suite)})</div>
            <div>CPI: <b>${fmtNum(d.value, 2)}</b></div>
            <div>Cycles: ${fmtInt(d.row.cycles)} · Instret: ${fmtInt(d.row.instret)}</div>
            <div>100 MHz Time: ${fmtNum(d.row.time_100mhz_us)} µs · .text: ${fmtInt(d.row.text_bytes)} B</div>
          `);
        }
      });
      el.addEventListener("mousemove", moveTip);
      el.addEventListener("mouseleave", hideTip);
    });
  }

  // Chart 2: N-Core Grouped CPI Chart
  let cpiSuiteFilter = "bench";
  function renderCPIChart() {
    const container = document.getElementById("chart-cpi");
    const legend = document.getElementById("chart-cpi-legend");
    legend.innerHTML = CORES.map(cn =>
      `<span class="legend-item"><span class="legend-swatch" style="background:${CORE_COLOR[cn]}"></span>${esc(DATA.core_meta[cn].display_name)}</span>`
    ).join("");

    const items = DATA.rows
      .filter(r => cpiSuiteFilter === "all" || r.suite === cpiSuiteFilter)
      .map(r => {
        const cpis = {};
        const sts = {};
        if (IS_COMPARE) {
          CORES.forEach(cn => {
            cpis[cn] = r[cn]?.cpi ?? null;
            sts[cn] = r[cn]?.status ?? "";
          });
        } else {
          cpis[CORE_A] = r.cpi ?? null;
          sts[CORE_A] = r.status ?? "";
        }
        return { name: r.name, suite: r.suite, cpis, sts };
      })
      .filter(d => CORES.some(cn => d.cpis[cn] !== null && d.cpis[cn] !== undefined));

    if (!items.length) {
      container.innerHTML = `<div style="padding:20px;color:var(--text-soft);">无 CPI 数据。</div>`;
      return;
    }

    const W = 620;
    const H = 310;
    const padL = 44;
    const padR = 16;
    const padT = 18;
    const padB = 90;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const maxCPI = Math.max(...items.flatMap(d => CORES.map(cn => d.cpis[cn] || 0)), 2) * 1.12;
    const yScale = v => padT + plotH - (v / maxCPI) * plotH;
    const groupW = plotW / items.length;
    const nC = CORES.length;
    const barW = Math.max(3, Math.min(18, (groupW * 0.78) / nC));
    const totalBarsW = nC * barW + (nC - 1) * 1.5;

    let svg = `<svg viewBox="0 0 ${W} ${H}">`;
    const step = maxCPI <= 5 ? 1 : 2;
    for (let yv = 0; yv <= maxCPI + 0.01; yv += step) {
      const y = yScale(yv);
      svg += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="var(--border)" stroke-width="1"/>`;
      svg += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end" font-size="10.5" fill="var(--text-soft)" font-family="var(--mono)">${yv}</text>`;
    }

    items.forEach((d, i) => {
      const cx = padL + (i + 0.5) * groupW;
      const startX = cx - totalBarsW / 2;
      svg += `<g class="cpi-hit" data-idx="${i}" style="cursor:pointer;">`;
      svg += `<rect x="${padL + i * groupW}" y="${padT}" width="${groupW}" height="${plotH}" fill="transparent"/>`;
      CORES.forEach((cn, ci) => {
        const val = d.cpis[cn];
        if (val === null || val === undefined) return;
        const yV = yScale(val);
        const bx = startX + ci * (barW + 1.5);
        const nonPass = d.sts[cn] !== "PASS" ? 'opacity="0.45" stroke="var(--fail)" stroke-dasharray="2,2"' : "";
        svg += `<rect x="${bx}" y="${yV}" width="${barW}" height="${Math.max(1, padT + plotH - yV)}" rx="2" fill="${CORE_COLOR[cn]}" ${nonPass}/>`;
      });
      const labelFont = items.length > 24 ? 8.5 : 10;
      svg += `<text transform="translate(${cx + 3}, ${H - padB + 8}) rotate(48)" text-anchor="start" font-size="${labelFont}" fill="var(--text-muted)" font-family="var(--mono)">${esc(d.name)}</text>`;
      svg += `</g>`;
    });
    svg += `</svg>`;
    container.innerHTML = svg;

    container.querySelectorAll(".cpi-hit").forEach(el => {
      const d = items[Number(el.getAttribute("data-idx"))];
      el.addEventListener("mouseenter", evt => {
        const lines = [`<div class="tt-title">${esc(d.name)}</div>`];
        CORES.forEach(cn => {
          const val = d.cpis[cn];
          lines.push(`<div>${esc(cn)} CPI: <b>${val !== null && val !== undefined ? fmtNum(val) : "-"}</b> (${esc(d.sts[cn])})</div>`);
        });
        showTip(evt, lines.join(""));
      });
      el.addEventListener("mousemove", moveTip);
      el.addEventListener("mouseleave", hideTip);
    });
  }

  // Chart 3: Auxiliary Chart (CoreMark & Layer Geomean / Code Size)
  let auxMode = "score";
  function renderAuxChart() {
    const container = document.getElementById("chart-aux");
    const legend = document.getElementById("chart-aux-legend");
    if (auxMode === "score") {
      if (IS_COMPARE) {
        legend.innerHTML = CORES.map(cn =>
          `<span class="legend-item"><span class="legend-swatch" style="background:${CORE_COLOR[cn]}"></span>${esc(cn)}</span>`
        ).join("") + `<span class="legend-item" style="margin-left:auto;">右半：各核分层几何平均周期比 (vs ${esc(BASE_CORE)})</span>`;

        const cm = DATA.coremark_scores || [];
        const lsByCore = DATA.layer_summary_by_core || {};
        const W = 620, H = 310;
        let svg = `<svg viewBox="0 0 ${W} ${H}">`;
        // Left half: CoreMark/MHz grouped bars for all N cores
        const maxScore = Math.max(...cm.flatMap(x => CORES.map(cn => x[cn] || 0)), 1) * 1.25;
        const lPadL = 38, lW = 248, padT = 32, plotH = 215;
        const yS = v => padT + plotH - (v / maxScore) * plotH;
        svg += `<text x="${lPadL + lW / 2}" y="18" text-anchor="middle" font-size="12" font-weight="700" fill="var(--text)">CoreMark/MHz 工业得分</text>`;
        for (let t = 0; t <= maxScore; t += 0.5) {
          const y = yS(t);
          svg += `<line x1="${lPadL}" y1="${y}" x2="${lPadL + lW}" y2="${y}" stroke="var(--border)" stroke-width="1"/>`;
          svg += `<text x="${lPadL - 6}" y="${y + 4}" text-anchor="end" font-size="10" fill="var(--text-soft)" font-family="var(--mono)">${t.toFixed(1)}</text>`;
        }
        cm.forEach((item, i) => {
          const groupSlot = lW / Math.max(cm.length, 1);
          const cx = lPadL + (i + 0.5) * groupSlot;
          const bw = Math.min(30, Math.floor((groupSlot * 0.78) / CORES.length));
          const totW = CORES.length * bw + (CORES.length - 1) * 4;
          const sx = cx - totW / 2;
          CORES.forEach((cn, ci) => {
            const v = item[cn] || 0;
            const yV = yS(v);
            const bx = sx + ci * (bw + 4);
            svg += `<rect x="${bx}" y="${yV}" width="${bw}" height="${Math.max(1, padT + plotH - yV)}" rx="3.5" fill="${CORE_COLOR[cn]}"/>`;
            svg += `<text x="${bx + bw / 2}" y="${yV - 5}" text-anchor="middle" font-size="${CORES.length > 2 ? 9.5 : 10.5}" font-weight="700" fill="${CORE_COLOR[cn]}" font-family="var(--mono)">${v.toFixed(CORES.length > 2 ? 2 : 3)}</text>`;
          });
          svg += `<text x="${cx}" y="${padT + plotH + 18}" text-anchor="middle" font-size="11" font-weight="600" fill="var(--text)" font-family="var(--mono)">${esc(item.name)}</text>`;
        });

        svg += `<line x1="308" y1="16" x2="308" y2="${H - 18}" stroke="var(--border)" stroke-dasharray="4,4"/>`;

        // Right half: Layer geomean bars for all non-baseline cores
        const rX = 328, rW = 270;
        svg += `<text x="${rX + rW / 2}" y="18" text-anchor="middle" font-size="12" font-weight="700" fill="var(--text)">分层几何平均周期比 (vs ${esc(BASE_CORE)})</text>`;
        const layerKeys = ["isa", "custom", "bench", "overall"];
        const layerLabels = { isa: "isa 合规层", custom: "custom 专项层", bench: "bench 综合层", overall: "Overall 全量" };
        const allLayerVals = [];
        layerKeys.forEach(lk => {
          OTHER_CORES.forEach(cn => {
            const v = lk === "overall" ? coreGeomean(cn) : lsByCore[cn]?.[lk]?.geomean;
            if (v) allLayerVals.push(v);
          });
        });
        const maxR = Math.max(...allLayerVals, 2.8) * 1.18;
        layerKeys.forEach((lk, i) => {
          const y = 42 + i * 62;
          svg += `<text x="${rX}" y="${y}" font-size="11.5" font-weight="600" fill="var(--text)">${layerLabels[lk]}</text>`;
          const subH = OTHER_CORES.length > 1 ? Math.max(10, Math.floor(34 / OTHER_CORES.length) - 2) : 18;
          OTHER_CORES.forEach((cn, ci) => {
            const v = lk === "overall" ? coreGeomean(cn) : lsByCore[cn]?.[lk]?.geomean;
            const bw = v ? (v / maxR) * (rW - 60) : 0;
            const by = y + 7 + ci * (subH + 4);
            svg += `<rect x="${rX}" y="${by}" width="${rW - 55}" height="${subH}" rx="4" fill="var(--surface-alt)" stroke="var(--border)"/>`;
            svg += `<rect x="${rX}" y="${by}" width="${Math.max(4, bw)}" height="${subH}" rx="4" fill="${CORE_COLOR[cn]}" opacity="0.9"/>`;
            svg += `<text x="${rX + rW - 50}" y="${by + subH - 2}" font-size="10.5" font-weight="700" fill="${CORE_COLOR[cn]}" font-family="var(--mono)">${v ? v.toFixed(2) + "×" : "-"}</text>`;
          });
        });
        svg += `</svg>`;
        container.innerHTML = svg;
      } else {
        // Single mode: CoreMark scores + Suite avg CPI
        legend.innerHTML = `<span class="legend-item"><span class="legend-swatch" style="background:var(--bench-color)"></span>CoreMark/MHz 与分层均值 CPI</span>`;
        const cm = DATA.coremark_scores || [];
        const suites = ["isa", "custom", "bench"].map(s => {
          const cpis = DATA.rows.filter(r => r.suite === s && r.status === "PASS" && r.cpi).map(r => r.cpi);
          return { s, avg: cpis.length ? cpis.reduce((a, b) => a + b, 0) / cpis.length : 0, n: cpis.length };
        });
        const W = 620, H = 260;
        let svg = `<svg viewBox="0 0 ${W} ${H}">`;
        svg += `<text x="150" y="20" text-anchor="middle" font-size="12" font-weight="700" fill="var(--text)">CoreMark/MHz</text>`;
        const maxS = Math.max(...cm.map(x => x[CORE_A] || 0), 3);
        if (cm.length === 0) {
          svg += `<text x="150" y="130" text-anchor="middle" font-size="12" fill="var(--text-soft)">本次运行未包含 CoreMark</text>`;
        } else {
          cm.forEach((c, i) => {
            const x = 55 + i * 115, h = ((c[CORE_A] || 0) / maxS) * 160;
            svg += `<rect x="${x}" y="${205 - h}" width="64" height="${h}" rx="5" fill="var(--bench-color)"/>`;
            svg += `<text x="${x + 32}" y="${198 - h}" text-anchor="middle" font-size="12" font-weight="700" fill="var(--text)" font-family="var(--mono)">${fmtNum(c[CORE_A], 3)}</text>`;
            svg += `<text x="${x + 32}" y="226" text-anchor="middle" font-size="11" fill="var(--text-muted)" font-family="var(--mono)">${esc(c.name)}</text>`;
          });
        }
        svg += `<line x1="310" y1="18" x2="310" y2="235" stroke="var(--border)" stroke-dasharray="4,4"/>`;
        svg += `<text x="465" y="20" text-anchor="middle" font-size="12" font-weight="700" fill="var(--text)">各层级均值 CPI</text>`;
        const maxC = Math.max(...suites.map(x => x.avg), 2.5);
        suites.forEach((it, i) => {
          const y = 52 + i * 60, bw = (it.avg / maxC) * 210;
          svg += `<text x="335" y="${y}" font-size="12" font-weight="600" fill="var(--text)">${it.s} (${it.n})</text>`;
          svg += `<rect x="335" y="${y + 8}" width="${Math.max(4, bw)}" height="18" rx="4" fill="${SUITE_COLORS[it.s]}"/>`;
          svg += `<text x="${343 + bw}" y="${y + 21}" font-size="11.5" font-weight="700" fill="var(--text)" font-family="var(--mono)">${it.avg.toFixed(2)}</text>`;
        });
        svg += `</svg>`;
        container.innerHTML = svg;
      }
      return;
    }

    // Code Size (.text) for bench workloads (N-Core)
    const benchItems = DATA.rows.filter(r => r.suite === "bench").map(r => {
      const sz = {};
      if (IS_COMPARE) {
        CORES.forEach(cn => { sz[cn] = r[cn]?.text_bytes || 0; });
      } else {
        sz[CORE_A] = r.text_bytes || 0;
      }
      return { name: r.name, sz, maxSz: Math.max(...Object.values(sz)) };
    }).sort((x, y) => y.maxSz - x.maxSz);

    legend.innerHTML = CORES.map(cn =>
      `<span class="legend-item"><span class="legend-swatch" style="background:${CORE_COLOR[cn]}"></span>${esc(cn)} .text (B)</span>`
    ).join("");

    const W = 620, rowH = Math.max(22, CORES.length * 6 + 6), padL = 112, padR = 72, padT = 10, padB = 18;
    const H = padT + benchItems.length * rowH + padB;
    const maxB = Math.max(...benchItems.map(d => d.maxSz), 1000) * 1.1;
    const plotW = W - padL - padR;
    let svg = `<svg viewBox="0 0 ${W} ${H}">`;
    benchItems.forEach((d, i) => {
      const y = padT + i * rowH;
      const barH = Math.max(4, Math.floor((rowH - 6) / CORES.length) - 1);
      svg += `<g class="sz-hit" data-idx="${i}" style="cursor:pointer;">`;
      svg += `<rect x="0" y="${y}" width="${W}" height="${rowH}" fill="transparent"/>`;
      svg += `<text x="${padL - 8}" y="${y + rowH / 2 + 4}" text-anchor="end" font-size="10.5" fill="var(--text)" font-family="var(--mono)">${esc(d.name)}</text>`;
      let maxW = 0;
      CORES.forEach((cn, ci) => {
        const w = ((d.sz[cn] || 0) / maxB) * plotW;
        if (w > maxW) maxW = w;
        svg += `<rect x="${padL}" y="${y + 3 + ci * (barH + 1)}" width="${Math.max(2, w)}" height="${barH}" rx="2" fill="${CORE_COLOR[cn]}"/>`;
      });
      svg += `<text x="${padL + maxW + 6}" y="${y + rowH / 2 + 4}" font-size="10" fill="var(--text-muted)" font-family="var(--mono)">${(d.maxSz / 1024).toFixed(1)} KB</text>`;
      svg += `</g>`;
    });
    svg += `</svg>`;
    container.innerHTML = svg;

    container.querySelectorAll(".sz-hit").forEach(el => {
      const d = benchItems[Number(el.getAttribute("data-idx"))];
      el.addEventListener("mouseenter", evt => {
        const lines = [`<div class="tt-title">${esc(d.name)} 代码体积 (.text)</div>`];
        CORES.forEach(cn => {
          const v = d.sz[cn] || 0;
          lines.push(`<div>${esc(cn)}: <b>${fmtInt(v)} B</b> (${(v / 1024).toFixed(2)} KB)</div>`);
        });
        showTip(evt, lines.join(""));
      });
      el.addEventListener("mousemove", moveTip);
      el.addEventListener("mouseleave", hideTip);
    });
  }

  // Section 3: Diagnostics
  function renderDiagnostics() {
    const container = document.getElementById("diag-container");
    const diags = DATA.diagnostics || [];
    if (!diags.length) {
      container.innerHTML = `<div class="all-pass-banner">✅ 全部被测核在全部 ${DATA.total_programs} 项测试程序上均 100% PASS，无失败或跳过项。</div>`;
      return;
    }
    // Sort: FAIL/TIMEOUT first, SKIP/GATED second
    const sorted = [...diags].sort((a, b) => {
      const pa = (a.status === "SKIP_INCOMPATIBLE" || a.status === "SKIP_FUNC_GATE") ? 1 : 0;
      const pb = (b.status === "SKIP_INCOMPATIBLE" || b.status === "SKIP_FUNC_GATE") ? 1 : 0;
      return pa - pb || a.name.localeCompare(b.name);
    });
    container.innerHTML = `<div class="diag-list">${sorted.map(d => {
      const cls = d.status === "SKIP_INCOMPATIBLE" ? "is-skip" : ((d.status === "TIMEOUT" || d.status === "SKIP_FUNC_GATE") ? "is-timeout" : "");
      return `
        <div class="card diag-card ${cls}">
          <div class="diag-head">
            <div>
              <span class="prog-name">${esc(d.name)}</span>
              ${d.visibility === "hidden" ? `<span class="tag" style="margin-left:6px;background:rgba(245,158,11,.16);color:#b45309;">🔒 隐藏</span>` : ""}
              <span class="badge suite-${esc(d.suite)}" style="margin-left:6px;">${esc(d.suite)}</span>
              <span class="tag" style="margin-left:6px;">${esc(d.core)}</span>
            </div>
            <span class="badge st-${esc(d.status)}">${esc(d.status)}</span>
          </div>
          <div class="diag-meta">
            原因：<b>${esc(d.reason || "-")}</b>
            ${d.cycles !== null && d.cycles !== undefined ? ` · Cycles: <code>${fmtInt(d.cycles)}</code> · Instret: <code>${fmtInt(d.instret)}</code> · CPI: <code>${fmtNum(d.cpi)}</code>` : ""}
            <br>路径：<code>${esc(d.rel_dir)}</code>
          </div>
          ${d.visibility === "hidden" ? `
            <div style="margin-top:6px;font-size:12px;color:var(--text-soft);">🔒 隐藏评测防作弊脱敏：不展示仿真日志片段、输入向量与黄金期望值。</div>
          ` : (d.log ? `
            <details open>
              <summary style="cursor:pointer;font-size:12px;color:var(--accent);font-weight:600;">仿真日志证据（${esc(d.log.path)}）</summary>
              <div class="log-box">${esc(d.log.content)}</div>
            </details>
          ` : "")}
        </div>
      `;
    }).join("")}</div>`;
  }

  // Section 4: Coverage Heatmap & Microarch Dimensions
  let hmFilter = "all";
  let activeDimFilter = "";

  function hmClass(cnt) {
    if (!cnt || cnt <= 0) return "hm-0";
    if (cnt <= 10) return "hm-1";
    if (cnt <= 100) return "hm-2";
    if (cnt <= 1000) return "hm-3";
    return "hm-4";
  }

  function renderCoverageSection() {
    const cov = DATA.coverage;
    if (!cov) {
      document.getElementById("nav-cov").style.display = "none";
      return;
    }
    document.getElementById("nav-cov").style.display = "inline-block";
    document.getElementById("sec-coverage").style.display = "block";

    // Layer summary cards
    const cardsData = [
      ...cov.layer_meta.map(lm => ({ key: lm.key, title: lm.label, data: cov.layers[lm.key] })),
      { key: "total", title: `四层合集 (${cov.program_count} 程序)`, data: cov.total },
    ];
    document.getElementById("cov-layer-grid").innerHTML = cardsData.map(c => {
      const d = c.data || {};
      return `
        <div class="card" style="padding:14px 16px;">
          <div style="font-weight:700;font-size:13.5px;margin-bottom:4px;">${esc(c.title)}</div>
          <div style="font-size:11.5px;color:var(--text-soft);font-family:var(--mono);">
            总指令 ${fmtInt(d.total_insts)} · RVC ${fmtInt(d.rvc_insts)}
          </div>
          <div class="prog-bar-wrap">
            <div class="prog-row">
              <span>RV32I</span>
              <div class="prog-track"><div class="prog-fill" style="width:${d.rv32i_pct || 0}%;background:var(--isa-color);"></div></div>
              <span class="prog-pct">${d.rv32i_hit || 0}/40</span>
            </div>
            <div class="prog-row">
              <span>RV32M</span>
              <div class="prog-track"><div class="prog-fill" style="width:${d.rv32m_pct || 0}%;background:var(--bench-color);"></div></div>
              <span class="prog-pct">${d.rv32m_hit || 0}/8</span>
            </div>
            <div class="prog-row">
              <span>Zicsr</span>
              <div class="prog-track"><div class="prog-fill" style="width:${d.zicsr_pct || 0}%;background:var(--custom-color);"></div></div>
              <span class="prog-pct">${d.zicsr_hit || 0}/6</span>
            </div>
          </div>
        </div>
      `;
    }).join("");

    renderHeatmapTable();
    renderDimensions();
  }

  function renderHeatmapTable() {
    const cov = DATA.coverage;
    if (!cov) return;
    const layerKeys = cov.layer_meta.map(x => x.key);
    let rowsHtml = "";
    cov.isa_groups.forEach(grp => {
      if (hmFilter !== "all" && hmFilter !== "partial" && grp.isa !== hmFilter) return;
      grp.instructions.forEach(inst => {
        const vals = layerKeys.map(lk => (cov.layers[lk]?.counts?.[inst]) || 0);
        const tot = (cov.total?.counts?.[inst]) || 0;
        const hasBlindSpot = vals.some(v => v === 0);
        if (hmFilter === "partial" && !hasBlindSpot) return;
        rowsHtml += `<tr>
          <td class="group-col">${esc(grp.group)}</td>
          <td class="inst-col">${esc(inst)}</td>
          ${vals.map((v, idx) => `<td class="hm-cell ${hmClass(v)}" data-inst="${esc(inst)}" data-grp="${esc(grp.group)}" data-layer="${esc(cov.layer_meta[idx].label)}" data-cnt="${v}" data-tot="${tot}">${v === 0 ? "·" : fmtInt(v)}</td>`).join("")}
          <td class="hm-cell ${hmClass(tot)}" style="border-left:2px solid var(--border-strong);" data-inst="${esc(inst)}" data-grp="${esc(grp.group)}" data-layer="四层合集" data-cnt="${tot}" data-tot="${tot}">${fmtInt(tot)}</td>
        </tr>`;
      });
    });

    document.getElementById("heatmap-wrap").innerHTML = `
      <table class="heatmap-table">
        <thead>
          <tr>
            <th style="text-align:left;">指令类别</th>
            <th style="text-align:left;">指令</th>
            ${cov.layer_meta.map(lm => `<th>${esc(lm.key)}<br><span style="font-weight:400;font-size:11px;color:var(--text-soft);">(${lm.expected})</span></th>`).join("")}
            <th style="border-left:2px solid var(--border-strong);">合集<br><span style="font-weight:400;font-size:11px;color:var(--text-soft);">(${cov.program_count})</span></th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    `;

    document.querySelectorAll("#heatmap-wrap .hm-cell").forEach(td => {
      td.addEventListener("mouseenter", evt => {
        const cnt = Number(td.getAttribute("data-cnt"));
        const tot = Number(td.getAttribute("data-tot"));
        const share = tot > 0 ? ((cnt / tot) * 100).toFixed(1) + "%" : "0%";
        showTip(evt, `
          <div class="tt-title">${esc(td.getAttribute("data-inst"))} · ${esc(td.getAttribute("data-grp"))}</div>
          <div>层级：${esc(td.getAttribute("data-layer"))}</div>
          <div>静态命中次数：<b>${cnt === 0 ? "0 (该层盲区)" : fmtInt(cnt)}</b>（占合集 ${share}）</div>
        `);
      });
      td.addEventListener("mousemove", moveTip);
      td.addEventListener("mouseleave", hideTip);
    });
  }

  function renderDimensions() {
    const cov = DATA.coverage;
    if (!cov) return;
    const dims = cov.dimensions || {};
    const maxCnt = Math.max(...Object.values(dims).map(arr => arr.length), 1);
    document.getElementById("dim-bars").innerHTML = Object.entries(dims).map(([k, arr]) => {
      const pct = ((arr.length / maxCnt) * 100).toFixed(1);
      const active = activeDimFilter === k ? "active" : "";
      return `
        <div class="dim-item ${active}" data-dim="${esc(k)}">
          <div class="dim-item-top">
            <span>${esc(cov.dim_labels[k] || k)} <code>${esc(k)}</code></span>
            <span style="font-family:var(--mono);color:var(--accent);">${arr.length} 程序</span>
          </div>
          <div class="prog-track"><div class="prog-fill" style="width:${pct}%;background:var(--accent);"></div></div>
        </div>
      `;
    }).join("");

    document.querySelectorAll("#dim-bars .dim-item").forEach(el => {
      el.addEventListener("click", () => {
        const d = el.getAttribute("data-dim");
        activeDimFilter = (activeDimFilter === d) ? "" : d;
        document.getElementById("btn-clear-dim").style.display = activeDimFilter ? "inline-block" : "none";
        renderDimensions();
        renderTable();
        if (activeDimFilter) document.getElementById("sec-table").scrollIntoView({ behavior: "smooth" });
      });
    });
  }

  document.getElementById("btn-clear-dim").addEventListener("click", () => {
    activeDimFilter = "";
    document.getElementById("btn-clear-dim").style.display = "none";
    renderDimensions();
    renderTable();
  });

  // Section 4b: Runtime Dynamic Instruction Profile (Zero-CDN SVG)
  const DYNPROF_COLORS = {
    ALU: "#2563eb",
    LSU: "#0d9488",
    Branch: "#f59e0b",
    MulDiv: "#dc2626",
    System: "#7c3aed",
    Other: "#64748b",
  };
  const DYNPROF_LABELS = {
    ALU: "ALU 算术/逻辑",
    LSU: "LSU 访存/原子",
    Branch: "Branch 分支/跳转",
    MulDiv: "MulDiv 乘除",
    System: "System 系统/CSR",
    Other: "Other 其他",
  };
  let dynprofMode = "weighted";

  function fmtCompactCount(n) {
    if (n === null || n === undefined) return "-";
    const v = Number(n);
    if (v >= 1e6) return (v / 1e6).toFixed(2) + "M";
    if (v >= 1e3) return (v / 1e3).toFixed(1) + "K";
    return fmtInt(v);
  }

  function renderDynamicProfileSection() {
    const dp = DATA.dynamic_profile;
    const navEl = document.getElementById("nav-dynprof");
    const secEl = document.getElementById("sec-dynprof");
    if (!dp || ((!dp.tracks || !dp.tracks.length) && (!dp.programs || !dp.programs.length))) {
      if (navEl) navEl.style.display = "none";
      if (secEl) secEl.style.display = "none";
      return;
    }
    if (navEl) navEl.style.display = "inline-block";
    if (secEl) secEl.style.display = "block";

    const tracks = dp.tracks || [];
    const progs = dp.programs || [];
    const hasMacro = tracks.some(t => t.macro_avg_pct);
    const hasStatic = tracks.some(t => t.static_categories);
    const hasProgs = progs.length > 0;
    const hasOther = tracks.some(t => ((t.categories || {}).Other || {}).count > 0)
      || progs.some(p => ((p.categories || {}).Other || {}).count > 0);
    const activeCats = hasOther ? ["ALU", "LSU", "Branch", "MulDiv", "System", "Other"] : ["ALU", "LSU", "Branch", "MulDiv", "System"];

    document.getElementById("dynprof-pill-macro").style.display = hasMacro ? "" : "none";
    document.getElementById("dynprof-pill-static").style.display = hasStatic ? "" : "none";
    document.getElementById("dynprof-pill-progs").style.display = hasProgs ? "" : "none";
    if (dynprofMode === "macro" && !hasMacro) dynprofMode = "weighted";
    if (dynprofMode === "static" && !hasStatic) dynprofMode = "weighted";
    if (dynprofMode === "programs" && !hasProgs) dynprofMode = "weighted";

    const srcDesc = dp.source_mode === "ibex_trace"
      ? "Ibex trace_core_*.log 逐指令退休轨迹"
      : (dp.source_mode === "mixed" ? "混合采样源 (pc_hist + ibex_trace)" : "pc_hist × objdump -d -M no-aliases 精确关联");
    const tierTxt = (dp.benchmark_tiers_seen && dp.benchmark_tiers_seen.length)
      ? ` · 档位: ${dp.benchmark_tiers_seen.join(", ")}`
      : "";
    document.getElementById("dynprof-sub").textContent =
      `采集核: ${dp.core} · 采样源: ${srcDesc}${tierTxt} · 公开 ${dp.public_count} + 隐藏性能 ${dp.hidden_count}（隐藏仅赛道级聚合，零单题泄漏）`;

    // KPI cards
    const perfAllTr = tracks.find(t => t.track === "perf_all");
    const pubTr = tracks.find(t => t.track === "public_l1");
    const grandInsts = (perfAllTr ? Number(perfAllTr.matched_retired || 0) : 0) + (pubTr ? Number(pubTr.matched_retired || 0) : 0)
      || tracks.reduce((s, t) => s + Number(t.matched_retired || 0), 0);

    const perfTracks = tracks.filter(t => ["perf_compute", "perf_control", "perf_memory", "perf_composite"].includes(t.track));
    const pickTop = (list, cat) => {
      let best = null;
      list.forEach(t => {
        const pct = Number(((t.categories || {})[cat] || {}).pct || 0);
        if (!best || pct > best.pct) best = { track: t.track, pct };
      });
      return best;
    };
    const topAlu = pickTop(perfTracks.length ? perfTracks : tracks, "ALU");
    const topBr = pickTop(perfTracks.length ? perfTracks : tracks, "Branch");
    const topLsu = pickTop(perfTracks.length ? perfTracks : tracks, "LSU");
    const rvcVals = tracks.map(t => Number(t.rvc_pct || 0));
    const rvcMin = rvcVals.length ? Math.min(...rvcVals) : 0;
    const rvcMax = rvcVals.length ? Math.max(...rvcVals) : 0;
    const unmatched = Number(dp.unmatched_total || 0);

    document.getElementById("dynprof-kpi-grid").innerHTML = `
      <div class="card kpi-card">
        <div class="kpi-label">动态画像覆盖规模</div>
        <div class="kpi-val">${fmtInt(dp.total_programs)} 项程序</div>
        <div class="kpi-sub">公开 ${fmtInt(dp.public_count)} · 隐藏聚合 ${fmtInt(dp.hidden_count)} · 赛道 ${tracks.length} 组</div>
      </div>
      <div class="card kpi-card">
        <div class="kpi-label">实测动态退休指令总量</div>
        <div class="kpi-val">${fmtCompactCount(grandInsts)}</div>
        <div class="kpi-sub">${unmatched === 0 ? "✅ 未匹配指令 0（100% 精确还原）" : `⚠️ 未匹配 ${fmtInt(unmatched)} 条`}</div>
      </div>
      <div class="card kpi-card">
        <div class="kpi-label">微架构赛道压力峰值</div>
        <div class="kpi-val" style="font-size:15px;">ALU ${topAlu ? fmtNum(topAlu.pct, 1) + "%" : "-"} · BR ${topBr ? fmtNum(topBr.pct, 1) + "%" : "-"}</div>
        <div class="kpi-sub">${topAlu ? esc(topAlu.track) : "-"} / ${topBr ? esc(topBr.track) : "-"} / LSU ${topLsu ? fmtNum(topLsu.pct, 1) + "%" : "-"}</div>
      </div>
      <div class="card kpi-card">
        <div class="kpi-label">动态 RVC 16-bit 压缩率</div>
        <div class="kpi-val">${fmtNum(rvcMin, 1)}% – ${fmtNum(rvcMax, 1)}%</div>
        <div class="kpi-sub">独立于 6 类指令占比的正交代码密度指标</div>
      </div>
    `;

    // Legend
    document.getElementById("dynprof-legend").innerHTML = activeCats.map(cat =>
      `<span class="legend-item"><span class="legend-swatch" style="background:${DYNPROF_COLORS[cat]};"></span>${esc(cat)}</span>`
    ).join("") + `<span class="legend-item" style="margin-left:6px;"><span class="legend-swatch" style="background:#06b6d4;"></span>RVC 16-bit</span>`;

    // Mode switch handlers (idempotent bind via dataset flag)
    const pillsEl = document.getElementById("dynprof-mode-pills");
    if (pillsEl && !pillsEl.dataset.bound) {
      pillsEl.dataset.bound = "1";
      pillsEl.querySelectorAll(".pill").forEach(btn => {
        btn.addEventListener("click", () => {
          dynprofMode = btn.getAttribute("data-dmode") || "weighted";
          pillsEl.querySelectorAll(".pill").forEach(b => b.classList.toggle("active", b === btn));
          renderDynamicProfileChart(dp, activeCats);
        });
      });
    }
    if (pillsEl) {
      pillsEl.querySelectorAll(".pill").forEach(b => b.classList.toggle("active", b.getAttribute("data-dmode") === dynprofMode));
    }

    renderDynamicProfileChart(dp, activeCats);
    renderDynamicProfileTables(dp, activeCats);
  }

  function renderDynamicProfileChart(dp, activeCats) {
    const box = document.getElementById("dynprof-svg-box");
    const noteEl = document.getElementById("dynprof-note");
    const tracks = dp.tracks || [];
    const progs = dp.programs || [];

    let items = [];
    if (dynprofMode === "programs") {
      items = [...progs]
        .sort((a, b) => Number(b.matched_retired || 0) - Number(a.matched_retired || 0))
        .map(p => ({
          key: p.name,
          title: p.name,
          sub: `${p.suite} · ${fmtCompactCount(p.matched_retired)} insts`,
          rvc: Number(p.rvc_pct || 0),
          staticRvc: p.static_rvc_pct,
          cats: p.categories || {},
          staticCats: p.static_categories || null,
          macroCats: null,
          topMnems: p.top_mnemonics || [],
          isProgram: true,
        }));
    } else {
      items = tracks.map(t => {
        let pctMap = {};
        if (dynprofMode === "macro" && t.macro_avg_pct) {
          activeCats.forEach(c => { pctMap[c] = { pct: Number(t.macro_avg_pct[c] || 0), count: null }; });
        } else if (dynprofMode === "static" && t.static_categories) {
          activeCats.forEach(c => { pctMap[c] = t.static_categories[c] || { pct: 0, count: 0 }; });
        } else {
          activeCats.forEach(c => { pctMap[c] = (t.categories || {})[c] || { pct: 0, count: 0 }; });
        }
        return {
          key: t.track,
          title: t.label || t.track,
          sub: `${t.track} · n=${t.program_count} · ${fmtCompactCount(t.matched_retired)} insts`,
          rvc: dynprofMode === "macro" && t.macro_rvc_pct !== null && t.macro_rvc_pct !== undefined
            ? Number(t.macro_rvc_pct)
            : Number(t.rvc_pct || 0),
          cats: pctMap,
          dynCats: t.categories || {},
          staticCats: t.static_categories || null,
          macroCats: t.macro_avg_pct || null,
          isProgram: false,
        };
      });
    }

    if (!items.length) {
      box.innerHTML = `<div style="padding:16px;color:var(--text-soft);">当前视图无可用数据</div>`;
      return;
    }

    const W = 1120;
    const leftW = 268;
    const barW = 640;
    const rvcX = leftW + barW + 30;
    const rvcW = 116;
    const topH = 34;
    const rowH = dynprofMode === "programs" ? 36 : 48;
    const barH = dynprofMode === "programs" ? 20 : 26;
    const H = topH + items.length * rowH + 16;

    const gridTicks = [0, 25, 50, 75, 100];
    let svg = `<svg viewBox="0 0 ${W} ${H}" width="100%" style="max-width:100%;height:auto;display:block;" role="img" aria-label="Dynamic instruction mix stacked bar chart">`;
    // Header & vertical grid
    svg += `<text x="${leftW - 18}" y="19" text-anchor="end" font-size="11.5" font-weight="700" fill="var(--text-soft)">${dynprofMode === "programs" ? "公开程序（按动态指令降序）" : "赛道 / 测试分组"}</text>`;
    gridTicks.forEach(tk => {
      const gx = leftW + (barW * tk) / 100;
      svg += `<line x1="${gx.toFixed(1)}" y1="${topH - 6}" x2="${gx.toFixed(1)}" y2="${H - 8}" stroke="var(--border)" stroke-dasharray="${tk === 0 || tk === 100 ? "" : "3,3"}" stroke-width="1"/>`;
      svg += `<text x="${gx.toFixed(1)}" y="19" text-anchor="middle" font-size="11" font-family="var(--mono)" fill="var(--text-soft)">${tk}%</text>`;
    });
    svg += `<text x="${rvcX}" y="19" text-anchor="start" font-size="11.5" font-weight="700" fill="var(--text-soft)">RVC 16-bit</text>`;

    items.forEach((it, idx) => {
      const cy = topH + idx * rowH;
      const by = cy + (rowH - barH) / 2;
      const shortTitle = it.title.length > 26 ? it.title.slice(0, 25) + "…" : it.title;
      svg += `<text x="${leftW - 10}" y="${(by + (dynprofMode === "programs" ? 13 : 11)).toFixed(1)}" text-anchor="end" font-size="${dynprofMode === "programs" ? "11.5" : "12.5"}" font-weight="700" fill="var(--text)">${esc(shortTitle)}</text>`;
      if (dynprofMode !== "programs") {
        svg += `<text x="${leftW - 10}" y="${(by + 25).toFixed(1)}" text-anchor="end" font-size="10.5" font-family="var(--mono)" fill="var(--text-soft)">${esc(it.sub)}</text>`;
      }

      // Background track
      svg += `<rect x="${leftW}" y="${by.toFixed(1)}" width="${barW}" height="${barH}" rx="4" fill="var(--surface-alt)"/>`;

      let curX = leftW;
      const pctSum = activeCats.reduce((s, c) => s + Number(((it.cats[c] || {}).pct) || 0), 0) || 100;
      activeCats.forEach(cat => {
        const entry = it.cats[cat] || { pct: 0, count: 0 };
        const pct = Number(entry.pct || 0);
        if (pct <= 0) return;
        const segW = Math.max(0.8, (barW * pct) / Math.max(100, pctSum));
        svg += `<rect class="dynprof-seg" x="${curX.toFixed(2)}" y="${by.toFixed(1)}" width="${segW.toFixed(2)}" height="${barH}" fill="${DYNPROF_COLORS[cat]}" data-idx="${idx}" data-cat="${esc(cat)}"/>`;
        if (segW >= 42) {
          svg += `<text x="${(curX + segW / 2).toFixed(1)}" y="${(by + barH / 2 + 4).toFixed(1)}" text-anchor="middle" font-size="10.5" font-weight="700" font-family="var(--mono)" fill="#ffffff" pointer-events="none">${pct.toFixed(1)}%</text>`;
        }
        curX += segW;
      });

      // Right-side RVC bar
      const rvcClamp = Math.max(0, Math.min(100, it.rvc));
      const rvcFillW = (rvcW * rvcClamp) / 100;
      const rvcBarY = by + (barH - 12) / 2;
      svg += `<rect x="${rvcX}" y="${rvcBarY.toFixed(1)}" width="${rvcW}" height="12" rx="6" fill="var(--surface-alt)" stroke="var(--border)" stroke-width="0.8"/>`;
      if (rvcFillW > 0.5) {
        svg += `<rect class="dynprof-seg" x="${rvcX}" y="${rvcBarY.toFixed(1)}" width="${rvcFillW.toFixed(1)}" height="12" rx="6" fill="#06b6d4" data-idx="${idx}" data-cat="RVC"/>`;
      }
      svg += `<text x="${(rvcX + rvcW + 8).toFixed(1)}" y="${(rvcBarY + 10).toFixed(1)}" text-anchor="start" font-size="11" font-weight="700" font-family="var(--mono)" fill="var(--text)">${it.rvc.toFixed(1)}%</text>`;
    });

    svg += `</svg>`;
    box.innerHTML = svg;

    // Bind tooltips
    box.querySelectorAll(".dynprof-seg").forEach(el => {
      el.addEventListener("mouseenter", evt => {
        const it = items[Number(el.getAttribute("data-idx"))];
        const cat = el.getAttribute("data-cat");
        if (!it) return;
        let detail = `<div class="tt-title">${esc(it.title)}</div>`;
        detail += `<div style="color:#cbd5e1;font-size:11px;margin-bottom:5px;">${esc(it.sub)}</div>`;
        if (cat === "RVC") {
          detail += `<div><b>RVC 16-bit 压缩指令占比：${it.rvc.toFixed(2)}%</b></div>`;
          if (it.staticRvc !== null && it.staticRvc !== undefined) {
            detail += `<div style="color:#94a3b8;">静态 RVC: ${Number(it.staticRvc).toFixed(2)}%</div>`;
          }
        } else {
          const cObj = it.cats[cat] || {};
          const cntTxt = (cObj.count !== null && cObj.count !== undefined) ? ` (${fmtInt(cObj.count)} 条)` : "";
          detail += `<div style="margin-bottom:4px;"><b>${esc(DYNPROF_LABELS[cat] || cat)}：${Number(cObj.pct || 0).toFixed(2)}%</b>${cntTxt}</div>`;
          if (it.staticCats && it.dynCats) {
            const stP = Number(((it.staticCats[cat] || {}).pct) || 0);
            const dyP = Number(((it.dynCats[cat] || {}).pct) || 0);
            const delta = dyP - stP;
            const sign = delta >= 0 ? "+" : "";
            detail += `<div style="color:#cbd5e1;">静态 ${stP.toFixed(1)}% → 动态 ${dyP.toFixed(1)}% (${sign}${delta.toFixed(1)} pp)</div>`;
          }
          detail += `<div style="margin-top:5px;border-top:1px solid rgba(148,163,184,0.3);padding-top:4px;font-family:var(--mono);font-size:11px;">`;
          detail += activeCats.map(c => `${c}:${Number(((it.cats[c] || {}).pct) || 0).toFixed(1)}%`).join(" · ");
          detail += ` · RVC:${it.rvc.toFixed(1)}%</div>`;
          if (it.isProgram && it.topMnems && it.topMnems.length) {
            detail += `<div style="margin-top:4px;color:#93c5fd;font-size:11px;">Top 热点: ${it.topMnems.slice(0, 4).map(t => `${esc(t.mnemonic)}(${Number(t.pct).toFixed(1)}%)`).join(", ")}</div>`;
          }
        }
        showTip(evt, detail);
      });
      el.addEventListener("mousemove", moveTip);
      el.addEventListener("mouseleave", hideTip);
    });

    const modeHint = {
      weighted: "当前口径：指令加权动态占比（按总退休指令数加权，反映赛道整体执行重心）；悬停任意色段查看精确指令数与静态→动态漂移。",
      macro: "当前口径：程序等权宏平均占比（赛道内每程序等权平均，防止单一大循环程序遮蔽其他程序特征）。",
      static: "当前口径：静态反汇编代码占比（objdump -d -M no-aliases）；与「赛道指令加权」切换即可直观观察热循环带来的占比漂移。",
      programs: "当前口径：公开 L1 程序逐项动态占比（按动态退休指令数降序）；依据 规范，仓外隐藏性能单题永不在此展开。",
    }[dynprofMode] || "";
    noteEl.innerHTML = `<span>${esc(modeHint)}</span><span style="font-family:var(--mono);">数据源: ${esc(dp.source_path || "build/dynamic_profile.json")}</span>`;
  }

  function renderDynamicProfileTables(dp, activeCats) {
    const tracks = dp.tracks || [];
    const progs = dp.programs || [];
    const hasStatic = tracks.some(t => t.static_categories);

    document.getElementById("dynprof-table-hint").textContent = hasStatic
      ? "括号内为相对静态代码的动态漂移（pp）"
      : "所有占比以已匹配动态退休指令为分母";

    const catHeaders = activeCats.map(c => `<th>${esc(c)} (%)</th>`).join("");
    document.getElementById("dynprof-track-head").innerHTML = `<tr>
      <th class="left">赛道 / 分组</th>
      <th>程序数</th>
      <th>动态退休指令</th>
      ${catHeaders}
      <th>RVC 16-bit (%)</th>
    </tr>`;

    document.getElementById("dynprof-track-body").innerHTML = tracks.map(tr => {
      const sc = tr.static_categories;
      const cells = activeCats.map(cat => {
        const dpct = Number(((tr.categories || {})[cat] || {}).pct || 0);
        let deltaHtml = "";
        if (sc && sc[cat] && cat !== "System" && cat !== "Other") {
          const spct = Number(sc[cat].pct || 0);
          const diff = dpct - spct;
          if (Math.abs(diff) >= 1.5) {
            const cls = diff > 0 ? "dynprof-delta-pos" : "dynprof-delta-neg";
            deltaHtml = ` <span class="${cls}" style="font-size:10.5px;">(${diff > 0 ? "+" : ""}${diff.toFixed(1)})</span>`;
          }
        }
        return `<td>${dpct.toFixed(2)}%${deltaHtml}</td>`;
      }).join("");
      return `<tr>
        <td class="left"><strong>${esc(tr.label || tr.track)}</strong> <code style="font-size:11px;color:var(--text-soft);">${esc(tr.track)}</code></td>
        <td>${fmtInt(tr.program_count)}</td>
        <td>${fmtInt(tr.matched_retired)}</td>
        ${cells}
        <td><strong>${Number(tr.rvc_pct || 0).toFixed(2)}%</strong></td>
      </tr>`;
    }).join("");

    const detEl = document.getElementById("dynprof-prog-details");
    if (progs.length > 0) {
      detEl.style.display = "block";
      document.getElementById("dynprof-prog-summary").textContent =
        `展开公开程序逐项动态指令明细（共 ${progs.length} 项公开程序${dp.hidden_count > 0 ? `；${dp.hidden_count} 项隐藏性能基准已按 脱敏隐藏` : ""}）`;
      document.getElementById("dynprof-prog-head").innerHTML = `<tr>
        <th class="left">公开程序</th>
        <th class="center">层级</th>
        <th>动态指令</th>
        <th>静态指令</th>
        ${catHeaders}
        <th>RVC (%)</th>
      </tr>`;
      document.getElementById("dynprof-prog-body").innerHTML = progs.map(p => {
        const pCells = activeCats.map(c => `<td>${Number(((p.categories || {})[c] || {}).pct || 0).toFixed(1)}%</td>`).join("");
        return `<tr>
          <td class="left"><code>${esc(p.name)}</code></td>
          <td class="center"><span class="badge badge-${esc(p.suite)}">${esc(p.suite)}</span></td>
          <td>${fmtInt(p.matched_retired)}</td>
          <td>${p.static_total !== null && p.static_total !== undefined ? fmtInt(p.static_total) : "-"}</td>
          ${pCells}
          <td>${Number(p.rvc_pct || 0).toFixed(1)}%</td>
        </tr>`;
      }).join("");
    } else {
      detEl.style.display = "none";
    }
  }

  // Section 5: Interactive Full Table
  let tblSuite = "all";
  let tblStatus = "all";
  let tblVis = "all";
  let tblSearch = "";
  if (DATA.has_hidden) {
    const visPillsEl = document.getElementById("tbl-vis-pills");
    if (visPillsEl) visPillsEl.style.display = "flex";
  }
  let sortCol = "default";
  let sortAsc = true;
  const expandedRows = new Set();

  function getSortVal(r, col) {
    if (col === "name") return r.name;
    if (col === "suite") return r.suite;
    if (IS_COMPARE) {
      if (col.startsWith("st:")) return r[col.slice(3)]?.status || "";
      if (col.startsWith("cyc:")) return r[col.slice(4)]?.cycles ?? -1;
      if (col.startsWith("cpi:")) return r[col.slice(4)]?.cpi ?? -1;
      if (col.startsWith("rat:")) return rowRatio(r, col.slice(4)) ?? -1;
      if (col === "score") return parseFloat(r[BASE_CORE]?.score ?? -1);
    } else {
      if (col === "stA") return r.status || "";
      if (col === "cycA") return r.cycles ?? -1;
      if (col === "instA") return r.instret ?? -1;
      if (col === "cpiA") return r.cpi ?? -1;
      if (col === "timeA") return r.time_100mhz_us ?? -1;
      if (col === "textA") return r.text_bytes ?? -1;
      if (col === "score") return parseFloat(r.score ?? -1);
    }
    return r.name;
  }

  function getFilteredRows() {
    const q = tblSearch.trim().toLowerCase();
    let list = DATA.rows.filter(r => {
      if (tblSuite !== "all" && r.suite !== tblSuite) return false;
      if (tblVis !== "all" && (r.visibility || "public") !== tblVis) return false;
      if (activeDimFilter && !(r.dimensions || []).includes(activeDimFilter)) return false;
      if (tblStatus !== "all") {
        const statuses = IS_COMPARE ? CORES.map(cn => r[cn]?.status) : [r.status];
        if (tblStatus === "pass" && !statuses.every(s => s === "PASS")) return false;
        if (tblStatus === "nonpass" && statuses.every(s => s === "PASS")) return false;
        if (tblStatus === "fail" && !statuses.some(s => s && (s.startsWith("FAIL") || s === "TIMEOUT"))) return false;
        if (tblStatus === "skip" && !statuses.some(s => s === "SKIP_INCOMPATIBLE" || s === "SKIP_FUNC_GATE")) return false;
      }
      if (q) {
        const hay = [
          r.name,
          r.suite,
          IS_COMPARE ? r[BASE_CORE]?.rel_dir : r.rel_dir,
          ...(r.dimensions || []),
          ...(r.requires || []),
        ].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (sortCol !== "default") {
      list = [...list].sort((a, b) => {
        const va = getSortVal(a, sortCol);
        const vb = getSortVal(b, sortCol);
        if (typeof va === "string" && typeof vb === "string") {
          return sortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
        }
        return sortAsc ? (va - vb) : (vb - va);
      });
    }
    return list;
  }

  function buildCompareColumns() {
    const cols = [
      { key: "name", label: "程序名", cls: "left" },
      { key: "suite", label: "层级", cls: "center" },
    ];
    CORES.forEach(cn => {
      cols.push({ key: `st:${cn}`, label: `${cn} 状态`, cls: "center" });
      cols.push({ key: `cyc:${cn}`, label: `${cn} 周期` });
      cols.push({ key: `cpi:${cn}`, label: `${cn} CPI` });
      if (cn !== BASE_CORE) {
        cols.push({ key: `rat:${cn}`, label: `${cn}/${BASE_CORE}` });
      }
    });
    cols.push({ key: "score", label: "工业得分" });
    return cols;
  }

  function renderTableHeader() {
    const cols = IS_COMPARE
      ? buildCompareColumns()
      : [
          { key: "name", label: "程序名", cls: "left" },
          { key: "suite", label: "层级", cls: "center" },
          { key: "stA", label: "状态", cls: "center" },
          { key: "cycA", label: "周期 (cycles)" },
          { key: "instA", label: "指令数 (instret)" },
          { key: "cpiA", label: "CPI" },
          { key: "timeA", label: "100 MHz (µs)" },
          { key: "textA", label: ".text (B)" },
          { key: "score", label: "工业得分" },
        ];
    document.getElementById("table-head").innerHTML = `<tr>${cols.map(c => {
      const arrow = sortCol === c.key ? (sortAsc ? " ▲" : " ▼") : "";
      return `<th class="${c.cls || ""}" data-col="${esc(c.key)}">${esc(c.label)}${arrow}</th>`;
    }).join("")}</tr>`;

    document.querySelectorAll("#table-head th").forEach(th => {
      th.addEventListener("click", () => {
        const col = th.getAttribute("data-col");
        if (sortCol === col) sortAsc = !sortAsc;
        else {
          sortCol = col;
          sortAsc = (col === "name" || col === "suite");
        }
        renderTableHeader();
        renderTable();
      });
    });
  }

  function renderTable() {
    const rows = getFilteredRows();
    document.getElementById("table-count-hint").textContent = `显示 ${rows.length} / ${DATA.total_programs} 项`;
    document.getElementById("active-dim-chip").innerHTML = activeDimFilter
      ? `<span class="badge suite-custom">维度筛选: ${esc(activeDimFilter)}</span>`
      : "";

    const diagMap = new Map();
    (DATA.diagnostics || []).forEach(d => {
      const k = `${d.core}::${d.name}`;
      diagMap.set(k, d);
    });

    const maxRatio = IS_COMPARE
      ? Math.max(...DATA.rows.flatMap(r => OTHER_CORES.map(cn => rowRatio(r, cn) || 0)), 3.2)
      : 1;
    const colSpan = IS_COMPARE ? buildCompareColumns().length : 9;

    const htmlRows = rows.map(r => {
      const isExp = expandedRows.has(r.name);
      let mainCells = "";
      if (IS_COMPARE) {
        const coreCells = CORES.map(cn => {
          const rc = r[cn] || {};
          const stShort = rc.status === "SKIP_INCOMPATIBLE" && CORES.length > 2
            ? "SKIP"
            : (rc.status === "SKIP_FUNC_GATE" ? "GATED" : rc.status);
          let htmlC = `
            <td class="center"><span class="badge st-${esc(rc.status)}" title="${esc(rc.status)}">${esc(stShort)}</span></td>
            <td>${fmtInt(rc.cycles)}</td>
            <td>${fmtNum(rc.cpi)}</td>
          `;
          if (cn !== BASE_CORE) {
            const ratio = rowRatio(r, cn);
            const ratioHtml = ratio
              ? `<span class="ratio-cell"><span class="ratio-bar"><span class="ratio-bar-fill" style="width:${Math.min(100, (ratio / maxRatio) * 100).toFixed(1)}%;background:${CORE_COLOR[cn]};"></span></span><b>${ratio.toFixed(2)}×</b></span>`
              : "-";
            htmlC += `<td>${ratioHtml}</td>`;
          }
          return htmlC;
        }).join("");
        const scores = CORES.map(cn => r[cn]?.score || "-");
        const scoreStr = scores.some(s => s !== "-") ? scores.join(" / ") : "-";
        const hidBadge = r.visibility === "hidden" ? ` <span class="tag" style="font-size:10px;background:rgba(245,158,11,.16);color:#b45309;">🔒 隐藏</span>` : "";
        mainCells = `
          <td class="left"><span style="color:var(--text-soft);margin-right:5px;">${isExp ? "▾" : "▸"}</span><span class="prog-name">${esc(r.name)}</span>${hidBadge}</td>
          <td class="center"><span class="badge suite-${esc(r.suite)}">${esc(r.suite)}</span></td>
          ${coreCells}
          <td>${esc(scoreStr)}</td>
        `;
      } else {
        const hidBadge = r.visibility === "hidden" ? ` <span class="tag" style="font-size:10px;background:rgba(245,158,11,.16);color:#b45309;">🔒 隐藏</span>` : "";
        mainCells = `
          <td class="left"><span style="color:var(--text-soft);margin-right:5px;">${isExp ? "▾" : "▸"}</span><span class="prog-name">${esc(r.name)}</span>${hidBadge}</td>
          <td class="center"><span class="badge suite-${esc(r.suite)}">${esc(r.suite)}</span></td>
          <td class="center"><span class="badge st-${esc(r.status)}">${esc(r.status)}</span></td>
          <td>${fmtInt(r.cycles)}</td>
          <td>${fmtInt(r.instret)}</td>
          <td>${fmtNum(r.cpi)}</td>
          <td>${fmtNum(r.time_100mhz_us)}</td>
          <td>${fmtInt(r.text_bytes)}</td>
          <td>${esc(r.score || "-")}</td>
        `;
      }

      let detailHtml = "";
      if (isExp) {
        const relDir = IS_COMPARE ? (r[BASE_CORE]?.rel_dir || "") : r.rel_dir;
        const reqTags = (r.requires || []).map(x => `<span class="tag">ISA:${esc(x)}</span>`).join("") || "-";
        const dimTags = (r.dimensions || []).map(x => `<span class="tag">${esc(x)}</span>`).join("") || "-";
        const extraBlocks = [];
        if (IS_COMPARE) {
          extraBlocks.push(
            `<div><b>100 MHz 等效耗时</b>：` + CORES.map(cn => `${esc(cn)} = <code>${fmtNum(r[cn]?.time_100mhz_us)} µs</code>`).join(" · ") + `</div>`,
            `<div><b>指令数 (instret)</b>：` + CORES.map(cn => `${esc(cn)} = <code>${fmtInt(r[cn]?.instret)}</code>`).join(" · ") + `</div>`,
            `<div><b>ELF 段体积 (.text / .data / .bss)</b>：` + CORES.map(cn => `${esc(cn)} = <code>${fmtInt(r[cn]?.text_bytes)} / ${fmtInt(r[cn]?.data_bytes)} / ${fmtInt(r[cn]?.bss_bytes)} B</code>`).join(" · ") + `</div>`
          );
          CORES.forEach(cn => {
            const dg = diagMap.get(`${cn}::${r.name}`);
            if (dg) {
              extraBlocks.push(`<div style="margin-top:6px;"><b>${esc(cn)} 诊断</b>：<span class="badge st-${esc(dg.status)}">${esc(dg.status)}</span> ${esc(dg.reason)}</div>`);
              if (dg.log) extraBlocks.push(`<div class="log-box">${esc(dg.log.content)}</div>`);
            }
          });
        } else {
          extraBlocks.push(
            `<div><b>ELF 段体积 (.text / .data / .bss)</b>：<code>${fmtInt(r.text_bytes)} / ${fmtInt(r.data_bytes)} / ${fmtInt(r.bss_bytes)} B</code></div>`
          );
          const dg = diagMap.get(`${CORE_A}::${r.name}`);
          if (dg) {
            extraBlocks.push(`<div style="margin-top:6px;"><b>诊断</b>：<span class="badge st-${esc(dg.status)}">${esc(dg.status)}</span> ${esc(dg.reason)}</div>`);
            if (dg.log) extraBlocks.push(`<div class="log-box">${esc(dg.log.content)}</div>`);
          }
        }
        if (r.visibility === "hidden") {
          extraBlocks.push(
            `<div style="margin-top:4px;font-size:12px;color:var(--text-soft);">🔒 隐藏评测防作弊脱敏：不展示仿真日志片段、输入向量与黄金期望值。</div>`
          );
        }
        detailHtml = `<tr class="detail-row"><td colspan="${colSpan}">
          <div style="display:flex;flex-direction:column;gap:5px;font-size:12.5px;">
            <div><b>测试路径</b>：<code>${esc(relDir)}</code></div>
            <div><b>ISA 依赖</b>：${reqTags} &nbsp;&nbsp; <b>微架构维度</b>：${dimTags}</div>
            ${extraBlocks.join("")}
          </div>
        </td></tr>`;
      }
      return `<tr class="main-row" data-name="${esc(r.name)}">${mainCells}</tr>${detailHtml}`;
    }).join("");

    document.getElementById("table-body").innerHTML = htmlRows || `<tr><td colspan="${colSpan}" class="center" style="padding:20px;color:var(--text-soft);">无匹配记录</td></tr>`;
    document.querySelectorAll("#table-body tr.main-row").forEach(tr => {
      tr.addEventListener("click", () => {
        const name = tr.getAttribute("data-name");
        if (expandedRows.has(name)) expandedRows.delete(name);
        else expandedRows.add(name);
        renderTable();
      });
    });
  }

  // Wire up pill controls
  function bindPills(groupId, attr, cb) {
    const grp = document.getElementById(groupId);
    if (!grp) return;
    grp.querySelectorAll(".pill").forEach(btn => {
      btn.addEventListener("click", () => {
        grp.querySelectorAll(".pill").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        cb(btn.getAttribute(attr));
      });
    });
  }

  bindPills("ratio-core-pills", "data-core", v => { mainCoreFilter = v; renderMainChart(); });
  bindPills("ratio-suite-pills", "data-suite", v => { mainSuiteFilter = v; renderMainChart(); });
  bindPills("ratio-sort-pills", "data-sort", v => { mainSortMode = v; renderMainChart(); });
  bindPills("cpi-suite-pills", "data-suite", v => { cpiSuiteFilter = v; renderCPIChart(); });
  bindPills("aux-mode-pills", "data-mode", v => { auxMode = v; renderAuxChart(); });
  bindPills("hm-filter-pills", "data-filter", v => { hmFilter = v; renderHeatmapTable(); });
  bindPills("tbl-suite-pills", "data-suite", v => { tblSuite = v; renderTable(); });
  bindPills("tbl-status-pills", "data-status", v => { tblStatus = v; renderTable(); });
  bindPills("tbl-vis-pills", "data-vis", v => { tblVis = v; renderTable(); });

  document.getElementById("search-box").addEventListener("input", e => {
    tblSearch = e.target.value;
    renderTable();
  });

  // CSV Export (N-Core)
  document.getElementById("btn-export-csv").addEventListener("click", () => {
    const rows = getFilteredRows();
    const lines = [];
    if (IS_COMPARE) {
      const hdr = ["name", "suite"];
      if (DATA.has_hidden) hdr.push("visibility");
      CORES.forEach(cn => {
        hdr.push(`${cn}_status`, `${cn}_cycles`, `${cn}_cpi`, `${cn}_text_bytes`);
        if (cn !== BASE_CORE) hdr.push(`ratio_${cn}_over_${BASE_CORE}`);
      });
      lines.push(hdr.join(","));
      rows.forEach(r => {
        const vals = [r.name, r.suite];
        if (DATA.has_hidden) vals.push(r.visibility || "public");
        CORES.forEach(cn => {
          const rc = r[cn] || {};
          vals.push(rc.status ?? "", rc.cycles ?? "", rc.cpi ?? "", rc.text_bytes ?? "");
          if (cn !== BASE_CORE) vals.push(rowRatio(r, cn) ?? "");
        });
        lines.push(vals.join(","));
      });
    } else {
      const hdr = ["name", "suite"];
      if (DATA.has_hidden) hdr.push("visibility");
      hdr.push("status", "cycles", "instret", "cpi", "time_100mhz_us", "text_bytes", "score");
      lines.push(hdr.join(","));
      rows.forEach(r => {
        const vals = [r.name, r.suite];
        if (DATA.has_hidden) vals.push(r.visibility || "public");
        vals.push(r.status, r.cycles ?? "", r.instret ?? "", r.cpi ?? "", r.time_100mhz_us ?? "", r.text_bytes ?? "", r.score ?? "");
        lines.push(vals.join(","));
      });
    }
    const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = IS_COMPARE ? `compare_${CORES.join("_vs_")}.csv` : `${CORE_A}_results.csv`;
    a.click();
    URL.revokeObjectURL(url);
  });

  // Footer
  document.getElementById("footer").innerHTML = `
    <span>RISC-V 开源处理器自动化评测与打榜平台 · <code>platform/report.py</code> 自动生成（离线自包含 HTML，零外部 CDN）</span>
    <span>统一 100 MHz 等效计时口径 · 支持浅/深色切换、SVG 悬停探针、CSV 导出与 PDF 打印</span>
  `;

  function isaBadgeClass(profile) {
    const p = String(profile || "").toUpperCase();
    if (p.includes("IMC")) return "isa-badge-imcm";
    if (p.includes("IM")) return "isa-badge-im";
    return "isa-badge-i";
  }

  function renderIsaBadge(profile) {
    const p = profile || "RV32I";
    return `<span class="isa-badge ${isaBadgeClass(p)}" title="ISA Profile / 赛道">${esc(p)}</span>`;
  }

  function renderProbeChip(probe) {
    if (!probe || !probe.status) return "";
    const st = String(probe.status).toUpperCase();
    if (st === "VERIFIED") {
      return `<span class="probe-chip probe-ok" title="硬件自动探针 isa_probe 实测与 core.yaml 完全一致 (${esc(probe.probe_mode || "")})">🔬 VERIFIED</span>`;
    }
    if (st === "WARN_UNDECLARED") {
      const und = (probe.detected_but_undeclared || []).join(",");
      const pMis = (probe.priv_mismatch || []).join("; ");
      const note = [und ? `未声明扩展: ${und}` : "", pMis ? `特权差异: ${pMis}` : ""].filter(Boolean).join(" | ");
      return `<span class="probe-chip probe-warn" title="硬件实测存在未声明能力（${esc(note || "软消融编译期已禁用")}）">🔬 HW+${esc(und || "PRIV")}</span>`;
    }
    const missAll = [...(probe.declared_but_missing || []), ...(probe.priv_mismatch || [])].join("; ");
    return `<span class="probe-chip probe-fail" title="硬件实测与 core.yaml 不一致！${esc(missAll)}">⚠️ MISMATCH</span>`;
  }

  // Section 0: Interactive Leaderboard & Fairness Contract (Compare Mode)
  let lbBoard = "standard";
  let lbPreset = "balanced";
  let lbTrack = "ALL";
  let lbCache = "ALL";
  let lbWeights = { perf: 65, comp: 25, code: 10 };

  function renderCacheBadge(it) {
    const m = DATA.core_meta[it.core] || {};
    const hasC = it.has_cache !== undefined ? Boolean(it.has_cache) : Boolean(m.has_cache);
    const lbl = it.cache_label || m.cache_label || (hasC ? "含 Cache" : "无 Cache");
    return `<span class="cache-chip ${hasC ? "cache-yes" : "cache-no"}">${hasC ? "⚡ " : ""}${esc(lbl)}</span>`;
  }

  // 若当前对比包含多赛道消融核且标准榜不足 2 核（如纯 Ibex 3 档消融报告），默认直达性能极限榜展示全部赛道
  if (IS_COMPARE && DATA.boards?.standard && (DATA.boards.standard.cores || []).length < 2) {
    lbBoard = "open";
  }

  function buildFallbackLeaderboard() {
    if (!IS_COMPARE) return [];
    return CORES.map((cn, idx) => {
      const m = DATA.core_meta[cn] || {};
      const cnt = DATA.counts[cn] || {};
      const cPass = cnt.PASS || 0;
      const cSkip = cnt.SKIP_INCOMPATIBLE || 0;
      const cGated = cnt.SKIP_FUNC_GATE || 0;
      const cTot = DATA.total_programs || 1;
      const cFail = Math.max(0, cTot - cPass - cSkip - cGated);
      const compatRate = cPass / Math.max(1, cTot - cSkip - cGated);
      const fullRate = cPass / cTot;
      const gm = cn === BASE_CORE ? 1.0 : (coreGeomean(cn) || 1.0);
      const perf = Number((100.0 / gm).toFixed(1));
      const comp = Number((100.0 * compatRate).toFixed(1));
      const cm2 = (DATA.coremark_scores || []).find(x => x.name === "coremark_o2")?.[cn] ?? null;
      const cm3 = (DATA.coremark_scores || []).find(x => x.name === "coremark_o3")?.[cn] ?? null;
      return {
        rank: idx + 1,
        core: cn,
        display_name: m.display_name || cn,
        role: m.role || "standard",
        architecture: m.architecture || "-",
        language: m.language || "-",
        isa_base: m.isa_base || "RV32I",
        isa_profile: m.isa_profile || "RV32I",
        isa_track: m.isa_track || m.isa_profile || "RV32I",
        standard_isa_class: m.standard_isa_class || "RV32I",
        has_cache: Boolean(m.has_cache),
        cache_label: m.cache_label || (m.has_cache ? "含 Cache" : "无 Cache"),
        isa_probe: m.isa_probe || null,
        perf_score: perf,
        embench_perf_score: null,
        compliance_score: comp,
        code_density_score: 100.0,
        cycle_ratio_all_common: gm,
        avg_cpi: DATA.avg_cpi[cn],
        coremark_o2: cm2,
        coremark_o3: cm3,
        pass_count: cPass,
        skip_count: cSkip,
        fail_count: cFail,
        total_count: cTot,
        compat_pass_rate_pct: Number((compatRate * 100).toFixed(1)),
        full_pass_rate_pct: Number((fullRate * 100).toFixed(1)),
        ppa: null,
      };
    });
  }

  function renderBoardAndTrackControls() {
    if (!IS_COMPARE) return;
    document.querySelectorAll("#lb-board-pills .pill").forEach(btn => {
      btn.classList.toggle("active", btn.getAttribute("data-board") === lbBoard);
    });
    const boardDescEl = document.getElementById("lb-board-desc");
    const stdInfo = DATA.boards?.standard;
    const openInfo = DATA.boards?.open;
    const stdSubs = stdInfo?.sub_boards || null;
    if (boardDescEl) {
      if (lbBoard === "standard") {
        const stdCnt = stdInfo?.cores?.length ?? CORES.length;
        const stdCom = stdInfo?.common_pass_count ?? DATA.common_pass_count;
        boardDescEl.innerHTML = `按扩展分榜（<code>RV32I / RV32IM / RV32IMC</code> · 统一 <code>-O2</code> & MMIO 计时 · 正式核 <b>${stdCnt}</b> 核 · 共同交集 <b>${stdCom}/${DATA.total_programs}</b>）`;
      } else {
        const openCnt = openInfo?.cores?.length ?? CORES.length;
        const abCnt = CORES.filter(cn => (DATA.core_meta[cn]?.role || "standard") === "ablation").length;
        const stdOnlyCnt = openCnt - abCnt;
        const openUnit = abCnt > 0
          ? `共 <b>${openCnt}</b> 组配置（${stdOnlyCnt} 正式核 + ${abCnt} 消融）`
          : `共 <b>${openCnt}</b> 核`;
        boardDescEl.innerHTML = `允许不同编译方式（如 <code>-Os/-O3</code>）、跨 ISA 与消融展示性能上限（${openUnit}）`;
      }
    }

    const baseList = (lbBoard === "standard" && stdInfo?.leaderboard?.length)
      ? stdInfo.leaderboard
      : ((DATA.leaderboard && DATA.leaderboard.length) ? DATA.leaderboard : buildFallbackLeaderboard());
    const trackBarEl = document.getElementById("lb-track-bar");
    const pillsEl = document.getElementById("lb-track-pills");
    const trackMap = DATA.track_leaderboards || {};
    const hasAb = baseList.some(it => (it.role || DATA.core_meta[it.core]?.role || "standard") === "ablation");
    const unitLbl = hasAb ? "组" : "核";

    if (lbBoard === "standard" && stdSubs) {
      const stdClasses = ["RV32I", "RV32IM", "RV32IMC"];
      if (lbTrack !== "ALL" && !stdClasses.includes(lbTrack)) {
        lbTrack = "ALL";
      }
      trackBarEl.style.display = "flex";
      const pills = [
        `<button class="pill ${lbTrack === "ALL" ? "active" : ""}" data-track="ALL">🌐 全部标准核 (${baseList.length}核)</button>`,
      ];
      stdClasses.forEach(cls => {
        const sb = stdSubs[cls] || { cores: [], func_count: cls === "RV32I" ? 18 : 27 };
        const cnt = (sb.cores || []).length;
        pills.push(
          `<button class="pill ${lbTrack === cls ? "active" : ""}" data-track="${esc(cls)}">${esc(cls)} 榜 (${cnt}核 · ${sb.func_count}项功能)</button>`
        );
      });
      pillsEl.innerHTML = pills.join("");
      pillsEl.querySelectorAll(".pill").forEach(btn => {
        btn.addEventListener("click", () => {
          lbTrack = btn.getAttribute("data-track") || "ALL";
          renderBoardAndTrackControls();
          renderLeaderboard();
        });
      });
    } else {
      const availTracks = [...new Set(baseList.map(it => it.isa_track || it.isa_profile || DATA.core_meta[it.core]?.isa_track || "RV32I"))];
      if (lbTrack !== "ALL" && !availTracks.includes(lbTrack)) {
        lbTrack = "ALL";
      }
      if (availTracks.length > 1) {
        trackBarEl.style.display = "flex";
        const pills = [
          `<button class="pill ${lbTrack === "ALL" ? "active" : ""}" data-track="ALL">🌐 全部 ISA (${baseList.length}${unitLbl})</button>`,
        ];
        availTracks.forEach(k => {
          const cnt = baseList.filter(it => (it.isa_track || it.isa_profile || DATA.core_meta[it.core]?.isa_track || "RV32I") === k).length;
          const t = trackMap[k];
          const subInfo = (lbBoard === "open" && t) ? ` · ${t.common_pass_count}/${DATA.total_programs}` : "";
          pills.push(
            `<button class="pill ${lbTrack === k ? "active" : ""}" data-track="${esc(k)}">${esc(k)} (${cnt}${unitLbl}${subInfo})</button>`
          );
        });
        pillsEl.innerHTML = pills.join("");
        pillsEl.querySelectorAll(".pill").forEach(btn => {
          btn.addEventListener("click", () => {
            lbTrack = btn.getAttribute("data-track") || "ALL";
            renderBoardAndTrackControls();
            renderLeaderboard();
          });
        });
      } else {
        trackBarEl.style.display = "none";
      }
    }

    const cacheBarEl = document.getElementById("lb-cache-bar");
    const cachePillsEl = document.getElementById("lb-cache-pills");
    const withCacheCnt = baseList.filter(it => Boolean(it.has_cache ?? DATA.core_meta[it.core]?.has_cache)).length;
    const noCacheCnt = baseList.length - withCacheCnt;
    if (cacheBarEl && cachePillsEl && withCacheCnt > 0 && noCacheCnt > 0) {
      cacheBarEl.style.display = "flex";
      cachePillsEl.innerHTML = [
        `<button class="pill ${lbCache === "ALL" ? "active" : ""}" data-cache="ALL">🌐 全部 (${baseList.length}${unitLbl})</button>`,
        `<button class="pill ${lbCache === "NO_CACHE" ? "active" : ""}" data-cache="NO_CACHE">🧱 仅无 Cache (${noCacheCnt}${unitLbl})</button>`,
        `<button class="pill ${lbCache === "HAS_CACHE" ? "active" : ""}" data-cache="HAS_CACHE">⚡ 仅含 Cache (${withCacheCnt}${unitLbl})</button>`,
      ].join("");
      cachePillsEl.querySelectorAll(".pill").forEach(btn => {
        btn.addEventListener("click", () => {
          lbCache = btn.getAttribute("data-cache") || "ALL";
          renderBoardAndTrackControls();
          renderLeaderboard();
        });
      });
    } else if (cacheBarEl) {
      lbCache = "ALL";
      cacheBarEl.style.display = "none";
    }
  }

  function renderLeaderboard() {
    if (!IS_COMPARE) return;
    document.getElementById("sec-leaderboard").style.display = "block";
    document.getElementById("nav-lb").style.display = "inline-block";

    const trackMap = DATA.track_leaderboards || {};
    let rawList = (DATA.leaderboard && DATA.leaderboard.length) ? DATA.leaderboard : buildFallbackLeaderboard();
    let activeBaseline = BASE_CORE;
    let activeCommon = DATA.common_pass_count || 0;
    let activePerfCommon = DATA.perf_common_pass_count ?? null;
    let activePerfTotal = DATA.perf_total_count ?? null;

    let activeStdSub = null;
    if (lbBoard === "standard" && DATA.boards?.standard?.leaderboard?.length) {
      const stdSubs = DATA.boards.standard.sub_boards || null;
      if (lbTrack !== "ALL" && stdSubs && stdSubs[lbTrack]) {
        activeStdSub = stdSubs[lbTrack];
        rawList = activeStdSub.leaderboard || [];
        activeBaseline = activeStdSub.baseline || "-";
        activeCommon = activeStdSub.common_pass_count ?? 0;
        activePerfCommon = activeStdSub.perf_common_count ?? 0;
        activePerfTotal = activeStdSub.perf_total_count ?? activePerfTotal;
      } else {
        rawList = DATA.boards.standard.leaderboard;
        activeBaseline = DATA.boards.standard.baseline || activeBaseline;
        activeCommon = DATA.boards.standard.common_pass_count ?? activeCommon;
        activePerfCommon = DATA.boards.standard.perf_common_count ?? activePerfCommon;
        activePerfTotal = DATA.boards.standard.perf_total_count ?? activePerfTotal;
        if (lbTrack !== "ALL") {
          rawList = rawList.filter(it => (it.standard_isa_class || it.isa_track || it.isa_profile || DATA.core_meta[it.core]?.standard_isa_class || "") === lbTrack);
        }
      }
    } else if (lbBoard === "open" && lbTrack !== "ALL") {
      if (trackMap[lbTrack] && trackMap[lbTrack].leaderboard) {
        rawList = trackMap[lbTrack].leaderboard;
        activeBaseline = trackMap[lbTrack].baseline || activeBaseline;
        activeCommon = trackMap[lbTrack].common_pass_count ?? activeCommon;
        activePerfCommon = trackMap[lbTrack].perf_common_count ?? activePerfCommon;
        activePerfTotal = trackMap[lbTrack].perf_total_count ?? activePerfTotal;
      } else {
        rawList = rawList.filter(it => (it.isa_track || it.isa_profile || DATA.core_meta[it.core]?.isa_track || "") === lbTrack);
      }
    } else if (lbBoard === "open" && DATA.boards?.open) {
      activePerfCommon = DATA.boards.open.perf_common_count ?? activePerfCommon;
      activePerfTotal = DATA.boards.open.perf_total_count ?? activePerfTotal;
    }

    if (lbCache === "NO_CACHE") {
      rawList = rawList.filter(it => !Boolean(it.has_cache ?? DATA.core_meta[it.core]?.has_cache));
    } else if (lbCache === "HAS_CACHE") {
      rawList = rawList.filter(it => Boolean(it.has_cache ?? DATA.core_meta[it.core]?.has_cache));
    }

    const cacheNoteEl = document.getElementById("lb-cache-note");
    if (cacheNoteEl) {
      cacheNoteEl.innerHTML = lbCache === "ALL"
        ? `同台展示无 Cache 与含 Cache 架构（可按需切换分栏，配合 <code>--mem-latency</code> 量化 Cache 收益）`
        : (lbCache === "NO_CACHE"
            ? `已筛选 <b>仅无 Cache 核</b>（直连 SRAM 公平横评）`
            : `已筛选 <b>仅含 Cache 核</b>（片上缓存架构对比）`);
    }

    const trackNoteEl = document.getElementById("lb-track-note");
    if (trackNoteEl) {
      const perfPart = (activePerfCommon !== null && activePerfTotal)
        ? `性能组共同 PASS <b>${activePerfCommon}/${activePerfTotal}</b> · `
        : "";
      if (activeStdSub) {
        trackNoteEl.innerHTML = `${renderIsaBadge(lbTrack)} L1 功能门禁 <b>${activeStdSub.func_count} 项</b> · ${perfPart}榜内基线 <code>${esc(activeBaseline)}</code>`;
      } else {
        trackNoteEl.innerHTML = lbTrack === "ALL"
          ? `${perfPart}全集共同 PASS <b>${activeCommon}/${DATA.total_programs}</b> · 基线 <code>${esc(activeBaseline)}</code>`
          : `赛道 ${renderIsaBadge(lbTrack)} · ${perfPart}赛内全集共同 PASS <b>${activeCommon}/${DATA.total_programs}</b> · 赛内基线 <code>${esc(activeBaseline)}</code>`;
      }
    }

    const hasPPA = rawList.some(x => x.ppa && (x.ppa.area_kge || x.ppa.lut_count || x.ppa.fmax_mhz));
    const hasCm3 = rawList.some(x => x.coremark_o3 != null) || (DATA.coremark_scores || []).some(x => x.name === "coremark_o3");

    const sumW = lbWeights.perf + lbWeights.comp + lbWeights.code;
    const wp = sumW > 0 ? lbWeights.perf / sumW : 1;
    const wc = sumW > 0 ? lbWeights.comp / sumW : 0;
    const wd = sumW > 0 ? lbWeights.code / sumW : 0;

    document.getElementById("w-perf-lbl").textContent = `${Math.round(wp * 100)}%`;
    document.getElementById("w-comp-lbl").textContent = `${Math.round(wc * 100)}%`;
    document.getElementById("w-code-lbl").textContent = `${Math.round(wd * 100)}%`;

    const scored = rawList.map(item => {
      const m = DATA.core_meta[item.core] || {};
      const dynScore = Number((wp * (item.perf_score ?? 0) + wc * (item.compliance_score ?? 0) + wd * (item.code_density_score ?? 100)).toFixed(1));
      const cmRef = item.coremark_o3 ?? item.coremark_o2;
      const areaEff = (item.ppa && item.ppa.area_kge && cmRef)
        ? Number((cmRef / item.ppa.area_kge).toFixed(3))
        : null;
      const eligible = item.eligible_for_rank !== undefined
        ? Boolean(item.eligible_for_rank)
        : ((item.fail_count || 0) === 0);
      const cert = item.certification || (eligible ? "CERTIFIED" : "DISQUALIFIED");
      return {
        ...item,
        isa_profile: item.isa_profile || m.isa_profile || "RV32I",
        isa_probe: item.isa_probe || m.isa_probe || null,
        eligible_for_rank: eligible,
        certification: cert,
        dyn_score: dynScore,
        area_eff: areaEff,
      };
    });

    const certOrder = (a, b) => (a.eligible_for_rank === b.eligible_for_rank ? 0 : (a.eligible_for_rank ? -1 : 1));
    if (lbPreset === "coremark") {
      scored.sort((a, b) => certOrder(a, b) || ((b.coremark_o3 ?? b.coremark_o2 ?? -1) - (a.coremark_o3 ?? a.coremark_o2 ?? -1)));
    } else if (lbPreset === "compliance") {
      scored.sort((a, b) => certOrder(a, b) || (a.fail_count - b.fail_count) || (b.dyn_score - a.dyn_score));
    } else {
      scored.sort((a, b) => certOrder(a, b) || (b.dyn_score - a.dyn_score) || (b.perf_score - a.perf_score));
    }

    const medals = ["🥇 #1", "🥈 #2", "🥉 #3"];
    const maxScore = Math.max(...scored.map(x => x.dyn_score), 100);
    const hasHidden = Boolean(DATA.has_hidden) || scored.some(x => (x.hidden_total_count || 0) > 0);

    document.getElementById("lb-head").innerHTML = `<tr>
      <th class="center">排名</th>
      <th class="left">处理器核</th>
      <th class="center">ISA Profile</th>
      <th class="center">Cache 结构</th>
      <th>综合分</th>
      ${hasHidden ? "<th>公开分<br><span style=\"font-weight:500;font-size:10px;color:var(--text-soft);\">Public</span></th><th>🔒 隐藏分<br><span style=\"font-weight:500;font-size:10px;color:var(--text-soft);\">Hidden</span></th>" : ""}
      <th>性能分<br><span style="font-weight:500;font-size:10px;color:var(--text-soft);">仅 bench 组</span></th>
      <th>性能周期比</th>
      <th>均值CPI</th>
      <th>Embench</th>
      <th>CoreMark<br><span style="font-weight:500;font-size:10px;color:var(--text-soft);">${hasCm3 ? "-O2/-O3 仿真估算*" : "统一 -O2 仿真估算*"}</span></th>
      <th>功能合规分<br><span style="font-weight:500;font-size:10px;color:var(--text-soft);">兼容通过·全集覆盖</span></th>
      <th>代码密度</th>
      ${hasPPA ? "<th>面积/Fmax</th><th>面积效率</th>" : ""}
      <th class="center">认证与状态</th>
    </tr>`;

    let officialRank = 0;
    const totalCols = 13 + (hasHidden ? 2 : 0) + (hasPPA ? 2 : 0);
    document.getElementById("lb-body").innerHTML = scored.length ? scored.map(it => {
      let rankHtml;
      if (it.eligible_for_rank) {
        const medal = medals[officialRank] || `#${officialRank + 1}`;
        officialRank += 1;
        rankHtml = `<span class="rank-medal">${medal}</span>`;
      } else {
        rankHtml = `<span class="lb-ref-tag" title="未通过功能合规门禁，不计入正式名次，仅保留性能实测供参考">⚠️ 参考</span>`;
      }
      const col = CORE_COLOR[it.core] || "var(--accent)";
      const cmStr = hasCm3
        ? ((it.coremark_o2 || it.coremark_o3)
            ? `${it.coremark_o2 ? it.coremark_o2.toFixed(3) : "-"} / ${it.coremark_o3 ? it.coremark_o3.toFixed(3) : "-"}`
            : "-")
        : (it.coremark_o2 != null ? it.coremark_o2.toFixed(3) : "-");
      let statusBadge = `<span class="badge st-PASS">✅ 正式上榜 (100% 全通)</span>`;
      if (it.certification === "DISQUALIFIED") {
        const funcBad = it.failed_func_tests || [];
        const perfBad = it.failed_perf_tests || [];
        const badList = (funcBad.length ? funcBad : perfBad).join(", ");
        const badTip = badList ? ` (${badList})` : "";
        if (it.gate_blocked) {
          statusBadge = `<span class="badge st-FAIL_WRONG_RESULT" title="${esc(badList)}">🚫 门禁拦停·跳过性能${esc(badTip)}</span>`;
        } else if (funcBad.length) {
          statusBadge = `<span class="badge st-FAIL_WRONG_RESULT" title="${esc(badList)}">⚠️ 未过功能门禁·仅性能参考${esc(badTip)}</span>`;
        } else {
          statusBadge = `<span class="badge st-FAIL_WRONG_RESULT" title="${esc(badList)}">⚠️ 性能测试存在失败·仅参考${esc(badTip)}</span>`;
        }
      } else if (it.certification === "UNVERIFIED") {
        statusBadge = `<span class="badge st-SKIP_INCOMPATIBLE">ℹ️ 未含功能组·仅性能横评</span>`;
      } else if (it.skip_count > 0) {
        statusBadge = `<span class="badge st-PASS">✅ 正式上榜</span> <span class="badge st-SKIP_INCOMPATIBLE">跳过 ${it.skip_count} 项</span>`;
      }
      const compDetail = (it.func_total_count > 0)
        ? `功能 ${it.func_pass_count}/${it.func_total_count - it.func_skip_count} · 全集 ${(it.full_pass_rate_pct ?? 0).toFixed(0)}%`
        : `${it.pass_count}/${it.total_count - it.skip_count - (it.gated_count || 0)} · 覆盖 ${(it.full_pass_rate_pct ?? 0).toFixed(0)}%`;
      const ppaCells = hasPPA
        ? `<td>${it.ppa?.area_kge ? it.ppa.area_kge + " kGE" : (it.ppa?.lut_count ? it.ppa.lut_count + " LUT" : "-")}${it.ppa?.fmax_mhz ? " / " + it.ppa.fmax_mhz + "MHz" : ""}</td><td>${it.area_eff ? it.area_eff + " CM/MHz/kGE" : "-"}</td>`
        : "";
      const perfScoreStr = (it.cycle_ratio_all_common && it.perf_score != null) ? `<b>${Number(it.perf_score).toFixed(1)}</b>` : "-";
      const visCells = hasHidden
        ? `<td>${it.public_score != null ? `<b>${Number(it.public_score).toFixed(1)}</b>` : "-"} <span style="color:var(--text-soft);">(${it.public_pass_count ?? 0}/${it.public_total_count ?? 0})</span></td><td>${it.hidden_score != null ? `<b>${Number(it.hidden_score).toFixed(1)}</b>` : "-"} <span style="color:var(--text-soft);">(${it.hidden_pass_count ?? 0}/${it.hidden_total_count ?? 0})</span></td>`
        : "";
      return `<tr class="${it.eligible_for_rank ? "" : "lb-row-disqualified"}">
        <td class="center">${rankHtml}</td>
        <td class="left">
          <span class="core-dot" style="background:${col};"></span>
          <span class="prog-name">${esc(it.display_name)}</span>
          <span class="tag" style="margin-left:5px;">${esc(it.language)}</span>
        </td>
        <td class="center">${renderIsaBadge(it.isa_profile)}${renderProbeChip(it.isa_probe)}</td>
        <td class="center">${renderCacheBadge(it)}</td>
        <td>
          <span class="score-pill">
            <span class="score-track"><span class="score-fill" style="width:${Math.min(100, (it.dyn_score / maxScore) * 100).toFixed(1)}%;background:${col};"></span></span>
            <b style="color:${col};">${it.dyn_score.toFixed(1)}</b>
          </span>
        </td>
        ${visCells}
        <td>${perfScoreStr}</td>
        <td>${it.cycle_ratio_all_common ? it.cycle_ratio_all_common.toFixed(2) + "×" : "-"}</td>
        <td>${it.avg_cpi ? it.avg_cpi.toFixed(2) : "-"}</td>
        <td>${it.embench_perf_score ? it.embench_perf_score.toFixed(1) : "-"}</td>
        <td>${esc(cmStr)}</td>
        <td>${it.compliance_score.toFixed(1)} <span style="color:var(--text-soft);">(${compDetail})</span></td>
        <td>${it.code_density_score.toFixed(1)}</td>
        ${ppaCells}
        <td class="center">${statusBadge}</td>
      </tr>`;
    }).join("") : `<tr><td colspan="${totalCols}" class="center" style="padding:22px;color:var(--text-soft);">${activeStdSub ? `当前暂无正式提交的 <b>${esc(activeStdSub.isa_class)}</b> 处理器核（本分榜功能门禁：${esc(activeStdSub.func_desc)} · 统一 -O2 + MMIO 计时）。` : "当前 ISA + Cache 筛选组合下暂无匹配处理器核，请切换过滤条件。"}</td></tr>`;

    const ppaHintEl = document.getElementById("lb-ppa-hint");
    if (hasPPA) {
      ppaHintEl.innerHTML = `✅ 已检测到 <code>core.yaml</code> 综合 PPA 数据，已自动激活面积/主频与面积效率列。<b>打分口径分离</b>：性能分严格基于性能组（<code>bench</code>）共同 PASS 交集，L1 功能组决定正式上榜资格（未过功能门禁核标为 <code>⚠️ 参考</code>）。`;
    } else if (lbBoard === "standard") {
      ppaHintEl.innerHTML = `🏛️ <b>标准榜规则（2026-12-22 定案 · 三类 ISA 独立分榜 + 统一 -O2 + 统一 MMIO 计时）</b>：按提交核硬件扩展自动归入 <code>RV32I 榜 (18项功能)</code> / <code>RV32IM 榜 (27项功能)</code> / <code>RV32IMC 榜 (28项功能)</code> 独立排名，全部 C 性能基准严格锁定 <code>-O2</code>（消除 CoreMark 多编译档位重复计权），周期计时 100% 走外置 MMIO <code>TIMER_MTIME (0x00030000)</code>；L1 功能组零缺陷方可获正式名次。*<code>CoreMark/MHz</code> 为仿真估算，非官方认证成绩。`;
    } else {
      ppaHintEl.innerHTML = `🚀 <b>性能极限榜规则（允许不同编译方式 · 跨 ISA / 含消融）</b>：允许自由探索不同编译优化档位（如 <code>-Os</code> / <code>-O3</code> / 自定义参数）、跨 ISA 扩展、Cache 与消融变体展示性能上限（与标准榜严格隔离）。*<code>CoreMark/MHz</code> 为周期级仿真估算，非 EEMBC 官方认证成绩。`;
    }
  }

  function renderFairnessContract() {
    if (!IS_COMPARE) return;
    const fc = DATA.fairness_contract;
    const container = document.getElementById("contract-grid");
    if (!fc) {
      container.innerHTML = "";
      return;
    }
    const mm = fc.memory_map || {};
    const tc = fc.toolchain || {};
    const covT = DATA.coverage?.total;
    const instChecks = fc.instret_consistency || [];
    const sameIsaChecks = instChecks.filter(c => c.same_isa_track !== false);
    const crossIsaChecks = instChecks.filter(c => c.same_isa_track === false);
    const instParts = [];
    if (sameIsaChecks.length) {
      instParts.push(
        sameIsaChecks.map(c => {
          const ok = c.exact_match === c.compared_bench && c.compared_bench > 0;
          return `✅ [同赛道] ${esc(c.core)} vs ${esc(c.baseline)}：${ok ? "<b>" + c.exact_match + "/" + c.compared_bench + " 基准指令数零误差</b>" : c.exact_match + "/" + c.compared_bench + " 一致（最大偏差 " + c.max_rel_diff_pct + "%）"}`;
        }).join("<br>")
      );
    }
    if (crossIsaChecks.length) {
      instParts.push(
        crossIsaChecks.map(c => {
          const ok = c.exact_match === c.compared_bench && c.compared_bench > 0;
          const tail = ok
            ? `${c.exact_match}/${c.compared_bench} 一致`
            : `${c.exact_match}/${c.compared_bench} 一致（软乘除膨胀 +${c.max_rel_diff_pct}%，属跨 ISA 预期差异）`;
          return `ℹ️ [消融] ${esc(c.core)} (${esc(c.isa_profile || "")})：${tail}`;
        }).join("<br>")
      );
    }
    const instHtml = instParts.length ? instParts.join("<br>") : "已采集全量 minstret / rdinstr";

    container.innerHTML = `
      <div class="contract-card">
        <div class="contract-title"><span>📦 同一测试集（零改源码共用）</span><span class="badge st-PASS">VERIFIED</span></div>
        <div class="contract-body">
          全仓共 <b>${fc.total_programs}</b> 项程序：<code>isa ${fc.suite_counts?.isa || 0}</code> + <code>custom ${fc.suite_counts?.custom || 0}</code> + <code>bench ${fc.suite_counts?.bench || 0}</code>。<br>
          ${covT ? `静态指令覆盖：<code>RV32I ${covT.rv32i_hit}/40</code> · <code>RV32M ${covT.rv32m_hit}/8</code> · <code>Zicsr ${covT.zicsr_hit}/6</code>` : "覆盖 4 层功能与综合基准"}
        </div>
      </div>
      <div class="contract-card ${fc.memory_map_consistent ? "" : "warn"}">
        <div class="contract-title"><span>🧱 同一硬件仿真底座</span><span class="badge ${fc.memory_map_consistent ? "st-PASS" : "st-TIMEOUT"}">${fc.memory_map_consistent ? "6/6 一致" : "存在差异"}</span></div>
        <div class="contract-body">
          RAM <code>${esc(mm.ram_base || "0x00100000")}</code> (1 MB) · Entry <code>${esc(mm.entry || "0x00100080")}</code><br>
          UART <code>${esc(mm.uart_out || "0x00020000")}</code> · HALT <code>${esc(mm.halt_addr || "0x00020008")}</code> · 统一 MMIO 计时 <code>${esc(mm.timer_base || "0x00030000")}</code><br>
          统一频率折算：<code>${fc.freq_mhz || 100} MHz</code> · 目标统一总线：<code>${esc(fc.bus_protocol_target || "AXI4")}</code>
        </div>
      </div>
      <div class="contract-card">
        <div class="contract-title"><span>🔧 同一编译与仿真工具链</span><span class="badge st-PASS">LOCKED</span></div>
        <div class="contract-body">
          编译器：<code>${esc((tc.gcc || "riscv64-unknown-elf-gcc").replace(/\s*\([^)]*\)/, "").trim())}</code><br>
          仿真器：<code>${esc((tc.verilator || "Verilator").split(" rev ")[0].trim())}</code><br>
          ${tc.ghdl ? `VHDL 综合：<code>${esc(tc.ghdl.split(" [")[0].trim())}</code><br>` : ""}编译口径：<code>标准榜统一 -O2</code>（极限榜可多编译档位）
        </div>
      </div>
      <div class="contract-card">
        <div class="contract-title"><span>🎯 性能打分分离 & 指令流自证</span><span class="badge st-PASS">${DATA.perf_common_pass_count ?? fc.all_common_pass}/${fc.perf_programs ?? fc.total_programs} 性能交集</span></div>
        <div class="contract-body">
          性能分严格剥离短指令单测，仅基于性能组共同 PASS 交集（<b>${DATA.perf_common_pass_count ?? fc.all_common_pass}/${fc.perf_programs ?? fc.total_programs}</b>）取几何平均；功能组决定认证上榜资格。<br>
          ${instHtml}
        </div>
      </div>
      ${(() => {
        const probes = fc.isa_probe_checks || {};
        const probeEntries = CORES.map(cn => [cn, probes[cn] || DATA.core_meta[cn]?.isa_probe]).filter(([, p]) => !!p);
        if (!probeEntries.length) return "";
        const anyFail = probeEntries.some(([, p]) => p.status === "FAIL_MISMATCH");
        const anyWarn = probeEntries.some(([, p]) => p.status === "WARN_UNDECLARED");
        const badgeCls = anyFail ? "st-FAIL_WRONG_RESULT" : (anyWarn ? "st-TIMEOUT" : "st-PASS");
        const badgeTxt = anyFail ? "MISMATCH" : (anyWarn ? "VERIFIED+NOTE" : `${probeEntries.length}/${CORES.length} VERIFIED`);
        const linesHtml = probeEntries.map(([cn, p]) => {
          const ic = p.status === "VERIFIED" ? "✅" : (p.status === "WARN_UNDECLARED" ? "ℹ️" : "❌");
          return `${ic} <code>${esc(cn)}</code>：声明 <code>${esc(p.declared_profile || "-")}</code> · 实测 <code>${esc(p.detected_profile || "-")}</code>`;
        }).join("<br>");
        return `
      <div class="contract-card ${anyFail ? "warn" : ""}">
        <div class="contract-title"><span>🔬 硬件 ISA 自动探针核验</span><span class="badge ${badgeCls}">${badgeTxt}</span></div>
        <div class="contract-body">${linesHtml}</div>
      </div>`;
      })()}
      ${(() => {
        const ts = DATA.tier_summary;
        if (!ts) return "";
        const eff = ts.effective_tier || "shortened_sim";
        const badgeCls = eff === "formal_hardware" ? "st-PASS" : (eff === "mixed" ? "st-FAIL_WRONG_RESULT" : "st-TIMEOUT");
        const badgeTxt = eff === "formal_hardware" ? "FORMAL HARDWARE" : (eff === "mixed" ? "MIXED TIER!" : "SHORTENED SIM");
        const note = eff === "formal_hardware"
          ? "满足官方时长/迭代规范的正式硬件实测成绩，可直接用于正式横向发布。"
          : (eff === "mixed"
            ? "⚠️ 检测到 shortened_sim 与 formal_hardware 混排，严禁直接对比跨档绝对分值！"
            : "RTL 缩短仿真估算档（如 CoreMark ITERATIONS=1 / Embench GSF=1），用于同底座周期级微架构对比，非官方实机认证成绩。");
        return `
      <div class="contract-card ${eff === "mixed" ? "warn" : ""}">
        <div class="contract-title"><span>📏 评测档位双轨结构化标识</span><span class="badge ${badgeCls}">${badgeTxt}</span></div>
        <div class="contract-body">
          当前档位：<b>${esc(ts.label_zh || eff)}</b>（缩短仿真 <code>${ts.shortened_sim_count ?? 0}</code> 项 · 正式硬件 <code>${ts.formal_hardware_count ?? 0}</code> 项）<br>
          ${note}
        </div>
      </div>`;
      })()}
      ${(() => {
        if (!DATA.has_hidden) return "";
        const pubCnt = DATA.rows.filter(r => (r.visibility || "public") !== "hidden").length;
        const hidCnt = DATA.rows.filter(r => r.visibility === "hidden").length;
        const vsMap = DATA.visibility_summary || {};
        const linesHtml = CORES.map(cn => {
          const vs = vsMap[cn];
          if (!vs || !vs.hidden) return `<code>${esc(cn)}</code>：公开 ${pubCnt} 项 · 隐藏 ${hidCnt} 项`;
          const hp = vs.hidden.pass ?? 0;
          const ht = vs.hidden.total ?? hidCnt;
          const ic = (vs.hidden.fail || 0) === 0 ? "✅" : "⚠️";
          return `${ic} <code>${esc(cn)}</code>：公开 <b>${vs.public?.pass ?? 0}/${vs.public?.total ?? pubCnt}</b> · 🔒 隐藏 <b>${hp}/${ht}</b>`;
        }).join("<br>");
        return `
      <div class="contract-card">
        <div class="contract-title"><span>🛡️ 公开 / 隐藏测试分离与防作弊脱敏</span><span class="badge st-PASS">REDACTED</span></div>
        <div class="contract-body">
          公开集 <b>${pubCnt}</b> 项 + 外部私有隐藏集 <b>${hidCnt}</b> 项；隐藏用例失败仅输出脱敏状态与周期，严禁泄漏输入、日志、二进制与黄金答案。<br>
          ${linesHtml}
        </div>
      </div>`;
      })()}
      ${(() => {
        const provs = fc.provenance_attestations || {};
        const provEntries = CORES.map(cn => [cn, provs[cn] || DATA.core_meta[cn]?.provenance_attestation]).filter(([, p]) => !!p);
        if (!provEntries.length) return "";
        const anyBad = provEntries.some(([, p]) => !p.digest_ok || p.attestation_status === "unverified_dirty");
        const badgeCls = anyBad ? "st-FAIL_WRONG_RESULT" : "st-PASS";
        const badgeTxt = anyBad ? "CHECK" : `${provEntries.length}/${CORES.length} ATTESTED`;
        const linesHtml = provEntries.map(([cn, p]) => {
          const ic = p.digest_ok && p.attestation_status !== "unverified_dirty" ? "✅" : "⚠️";
          const snapTag = p.snapshot_archive ? ` · 快照 <code>${esc(String(p.snapshot_sha256 || "").slice(0, 10))}</code>` : "";
          return `${ic} <code>${esc(cn)}</code>：Commit <code>${esc(String(p.pinned_commit || "").slice(0, 12))}</code> · RTL <code>${esc(String(p.rtl_tree_sha256 || "").slice(0, 12))}</code>${snapTag}`;
        }).join("<br>");
        return `
      <div class="contract-card ${anyBad ? "warn" : ""}">
        <div class="contract-title"><span>🔐 场景 A 可信溯源 (open_upstream_pinned)</span><span class="badge ${badgeCls}">${badgeTxt}</span></div>
        <div class="contract-body">${linesHtml}</div>
      </div>`;
      })()}
    `;
  }

  // Wire leaderboard presets & sliders
  const PRESET_MAP = {
    balanced: { perf: 65, comp: 25, code: 10 },
    speed: { perf: 90, comp: 10, code: 0 },
    coremark: { perf: 80, comp: 20, code: 0 },
    compliance: { perf: 40, comp: 60, code: 0 },
  };
  bindPills("lb-preset-pills", "data-preset", p => {
    lbPreset = p;
    if (PRESET_MAP[p]) {
      lbWeights = { ...PRESET_MAP[p] };
      document.getElementById("w-perf").value = lbWeights.perf;
      document.getElementById("w-comp").value = lbWeights.comp;
      document.getElementById("w-code").value = lbWeights.code;
    }
    renderLeaderboard();
  });
  ["perf", "comp", "code"].forEach(k => {
    const el = document.getElementById("w-" + k);
    if (el) {
      el.addEventListener("input", () => {
        lbPreset = "custom";
        document.querySelectorAll("#lb-preset-pills .pill").forEach(b => b.classList.remove("active"));
        lbWeights[k] = Number(el.value);
        renderLeaderboard();
      });
    }
  });

  bindPills("lb-board-pills", "data-board", b => {
    lbBoard = b;
    lbTrack = "ALL";
    lbCache = "ALL";
    if (b === "open" && lbPreset === "balanced") {
      // 切换到性能极限榜时默认切至纯速度/极限视角，用户仍可自由切换预设或拖动滑块
      lbPreset = "speed";
      lbWeights = { ...PRESET_MAP.speed };
      document.getElementById("w-perf").value = lbWeights.perf;
      document.getElementById("w-comp").value = lbWeights.comp;
      document.getElementById("w-code").value = lbWeights.code;
      document.querySelectorAll("#lb-preset-pills .pill").forEach(el => el.classList.toggle("active", el.getAttribute("data-preset") === "speed"));
    } else if (b === "standard" && lbPreset === "speed") {
      lbPreset = "balanced";
      lbWeights = { ...PRESET_MAP.balanced };
      document.getElementById("w-perf").value = lbWeights.perf;
      document.getElementById("w-comp").value = lbWeights.comp;
      document.getElementById("w-code").value = lbWeights.code;
      document.querySelectorAll("#lb-preset-pills .pill").forEach(el => el.classList.toggle("active", el.getAttribute("data-preset") === "balanced"));
    }
    renderBoardAndTrackControls();
    renderLeaderboard();
  });

  // Section: History Evolution & Two-Version Regression Diff
  function renderHistorySection() {
    const H = DATA.history;
    const sec = document.getElementById("sec-history");
    const nav = document.getElementById("nav-history");
    if (!H || !Array.isArray(H.snapshots) || !H.snapshots.length) {
      if (sec) sec.style.display = "none";
      if (nav) nav.style.display = "none";
      return;
    }
    sec.style.display = "block";
    nav.style.display = "inline-block";

    const FAIL_SET = new Set(["FAIL_WRONG_RESULT", "FAIL_COMPILE", "FAIL_SIM_ERROR", "TIMEOUT"]);
    const HIST_PALETTE = ["#2563eb", "#0d9488", "#f59e0b", "#7c3aed", "#db2777", "#0891b2", "#ea580c", "#4f46e5"];
    const histCoreColor = {};
    (H.available_cores || []).forEach((c, idx) => {
      histCoreColor[c.core] = CORE_COLOR[c.core] || HIST_PALETTE[idx % HIST_PALETTE.length];
    });

    const snaps = H.snapshots;
    const metricsMeta = H.available_metrics || [];
    const metricMap = {};
    metricsMeta.forEach(m => { metricMap[m.key] = m; });

    function getCoreMetricVal(cObj, key) {
      if (!cObj) return null;
      if (key === "public_score" || key === "hidden_score") {
        const v = cObj.visibility ? cObj.visibility[key] : null;
        return (v === null || v === undefined) ? null : Number(v);
      }
      if (key === "pass_count") return cObj.counts ? Number(cObj.counts.pass) : null;
      if (key === "fail_count") return cObj.counts ? Number(cObj.counts.fail) : null;
      const v = cObj[key];
      return (v === null || v === undefined) ? null : Number(v);
    }

    function pickDefaultMetric() {
      const candidates = ["composite_score", "coremark_o2", "avg_cpi", "compat_pass_rate_pct", "pass_count"];
      for (const mk of candidates) {
        const hasAny = snaps.some(s => (s.cores || []).some(c => getCoreMetricVal(c, mk) !== null));
        if (hasAny) return mk;
      }
      return metricsMeta.length ? metricsMeta[0].key : "composite_score";
    }

    let histView = "all";
    let histMetric = pickDefaultMetric();
    let histBoard = "ALL";
    let histSuite = "ALL";
    const enabledCores = new Set((H.available_cores || []).map(c => c.core));
    let diffBaseIdx = Math.max(0, snaps.length - 2);
    let diffTargetIdx = snaps.length - 1;
    let diffCoreFilter = "ALL";
    let diffThreshPct = 2.0;

    // 优先选择与末尾同 mode/board/suite 的前序快照作为默认 Base
    if (snaps.length >= 2) {
      const last = snaps[snaps.length - 1];
      const sig = `${last.mode}|${last.board}|${last.suite?.name || ""}`;
      for (let i = snaps.length - 2; i >= 0; i--) {
        const cur = snaps[i];
        if (`${cur.mode}|${cur.board}|${cur.suite?.name || ""}` === sig) {
          diffBaseIdx = i;
          break;
        }
      }
    }

    // 顶部总览摘要卡片
    const chainOk = Boolean(H.chain_integrity && H.chain_integrity.valid);
    const latestVerdict = H.latest_diff ? H.latest_diff.verdict : "N/A";
    const verdictBadgeCls = latestVerdict === "REGRESSION" ? "st-FAIL_WRONG_RESULT" : (latestVerdict === "IMPROVED" ? "st-PASS" : (latestVerdict === "MIXED" ? "st-TIMEOUT" : "st-SKIP_INCOMPATIBLE"));
    document.getElementById("hist-summary-grid").innerHTML = [
      {
        label: "不可变快照总数",
        val: `${H.included_records}`,
        sub: H.truncated ? `账本共 ${H.total_records_in_file} 条（展示最近 ${H.included_records} 条）` : `账本全量加载 · ${esc(H.source_path)}`,
      },
      {
        label: "哈希链防篡改状态",
        val: chainOk ? "✅ 完好" : "⚠️ 异常",
        sub: chainOk ? `创世至末尾 ${H.chain_integrity.checked_records} 节链 SHA-256 校验通过` : `发现 ${H.chain_integrity.error_count} 项校验异常`,
      },
      {
        label: "时间跨度 (UTC)",
        val: `${esc((H.earliest_recorded_at || "").slice(0, 10))} → ${esc((H.latest_recorded_at || "").slice(0, 10))}`,
        sub: `最新快照：${esc(H.latest_snapshot_id || "-")}`,
      },
      {
        label: "最近一次版本演进判定",
        val: `<span class="badge ${verdictBadgeCls}">${esc(latestVerdict)}</span>`,
        sub: H.latest_diff
          ? `状态回归 ${H.latest_diff.totals?.status_regressions || 0} · 修复 ${H.latest_diff.totals?.status_fixes || 0} · 性能回归 ${H.latest_diff.totals?.perf_regressions || 0} · 提升 ${H.latest_diff.totals?.perf_improvements || 0}`
          : "需至少 2 条历史快照启用回归对比",
      },
    ].map(c => `
      <div class="kpi-card">
        <div class="kpi-label">${c.label}</div>
        <div class="kpi-value" style="font-size:20px;">${c.val}</div>
        <div class="kpi-sub">${c.sub}</div>
      </div>
    `).join("");

    const chainNoteEl = document.getElementById("hist-chain-note");
    if (chainNoteEl) {
      chainNoteEl.innerHTML = chainOk
        ? `🔐 <code>prev_record_sha256</code> 链式防篡改验真通过`
        : `⚠️ 历史账本链验真异常：${esc((H.chain_integrity?.errors || [])[0] || "")}`;
    }

    // 视图切换
    function applyHistView() {
      document.getElementById("hist-card-trend").style.display = (histView === "all" || histView === "trend") ? "block" : "none";
      document.getElementById("hist-card-diff").style.display = (histView === "all" || histView === "diff") ? "block" : "none";
      document.getElementById("hist-card-ledger").style.display = (histView === "all" || histView === "ledger") ? "block" : "none";
    }
    bindPills("hist-view-pills", "data-hview", v => {
      histView = v;
      applyHistView();
    });

    // 初始化下拉菜单与核筛选胶囊
    const metricSel = document.getElementById("hist-metric-select");
    metricSel.innerHTML = metricsMeta.map(m => {
      const dir = m.higher_is_better ? "↑" : "↓";
      return `<option value="${esc(m.key)}" ${m.key === histMetric ? "selected" : ""}>${esc(m.label)} (${esc(m.unit)} ${dir})</option>`;
    }).join("");
    metricSel.addEventListener("change", () => {
      histMetric = metricSel.value;
      renderHistoryTrendChart();
    });

    const boardSel = document.getElementById("hist-board-select");
    boardSel.innerHTML = `<option value="ALL">全部榜单</option>` + (H.available_boards || []).map(b => `<option value="${esc(b)}">${esc(b)}</option>`).join("");
    boardSel.addEventListener("change", () => {
      histBoard = boardSel.value;
      renderHistoryTrendChart();
    });

    const suiteSel = document.getElementById("hist-suite-select");
    suiteSel.innerHTML = `<option value="ALL">全部 Suite</option>` + (H.available_suites || []).map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join("");
    suiteSel.addEventListener("change", () => {
      histSuite = suiteSel.value;
      renderHistoryTrendChart();
    });

    function renderHistCorePills() {
      const wrap = document.getElementById("hist-core-pills");
      wrap.innerHTML = (H.available_cores || []).map(c => {
        const active = enabledCores.has(c.core);
        return `<button class="pill ${active ? "active" : ""}" data-hcore="${esc(c.core)}">${esc(c.core)}</button>`;
      }).join("");
      wrap.querySelectorAll(".pill").forEach(btn => {
        btn.addEventListener("click", () => {
          const cn = btn.getAttribute("data-hcore");
          if (enabledCores.has(cn)) {
            if (enabledCores.size > 1) enabledCores.delete(cn);
          } else {
            enabledCores.add(cn);
          }
          renderHistCorePills();
          renderHistoryTrendChart();
        });
      });
    }

    function snapOptionLabel(s, idx) {
      const ts = (s.recorded_at || "").replace("T", " ").replace("Z", "Z");
      const lbl = s.label ? ` [${s.label}]` : "";
      const cm = s.platform_commit_short ? ` · ${s.platform_commit_short}` : "";
      const su = s.suite?.name ? ` · ${s.suite.name}` : "";
      return `#${idx + 1} ${ts}${lbl}${cm} (${s.mode}/${s.board}${su})`;
    }

    const baseSel = document.getElementById("hist-diff-base");
    const targetSel = document.getElementById("hist-diff-target");
    const diffCoreSel = document.getElementById("hist-diff-core");
    const diffThreshSel = document.getElementById("hist-diff-thresh");

    function populateDiffSelectors() {
      const opts = snaps.map((s, idx) => `<option value="${idx}">${esc(snapOptionLabel(s, idx))}</option>`).join("");
      baseSel.innerHTML = opts;
      targetSel.innerHTML = opts;
      baseSel.value = String(diffBaseIdx);
      targetSel.value = String(diffTargetIdx);
      diffCoreSel.innerHTML = `<option value="ALL">全部共同核</option>` + (H.available_cores || []).map(c => `<option value="${esc(c.core)}">${esc(c.core)}</option>`).join("");
      diffCoreSel.value = diffCoreFilter;
    }

    baseSel.addEventListener("change", () => {
      diffBaseIdx = Number(baseSel.value);
      renderHistoryDiffPanel();
    });
    targetSel.addEventListener("change", () => {
      diffTargetIdx = Number(targetSel.value);
      renderHistoryDiffPanel();
    });
    diffCoreSel.addEventListener("change", () => {
      diffCoreFilter = diffCoreSel.value;
      renderHistoryDiffPanel();
    });
    diffThreshSel.addEventListener("change", () => {
      diffThreshPct = Number(diffThreshSel.value);
      renderHistoryDiffPanel();
    });
    document.getElementById("btn-hist-swap").addEventListener("click", () => {
      const tmp = diffBaseIdx;
      diffBaseIdx = diffTargetIdx;
      diffTargetIdx = tmp;
      baseSel.value = String(diffBaseIdx);
      targetSel.value = String(diffTargetIdx);
      renderHistoryDiffPanel();
    });
    document.getElementById("btn-hist-latest").addEventListener("click", () => {
      diffTargetIdx = snaps.length - 1;
      diffBaseIdx = Math.max(0, snaps.length - 2);
      baseSel.value = String(diffBaseIdx);
      targetSel.value = String(diffTargetIdx);
      renderHistoryDiffPanel();
    });

    // 1) 渲染 SVG 跨提交趋势折线图
    function renderHistoryTrendChart() {
      const chartBox = document.getElementById("hist-trend-chart");
      const legendBox = document.getElementById("hist-trend-legend");
      const deltaBox = document.getElementById("hist-delta-chips");
      const mInfo = metricMap[histMetric] || { key: histMetric, label: histMetric, unit: "", higher_is_better: true };
      const digits = ["avg_cpi", "cycle_ratio", "coremark_o2", "coremark_o3"].includes(histMetric) ? 3 : (["pass_count", "fail_count"].includes(histMetric) ? 0 : 1);

      const filtSnaps = snaps.filter(s => {
        if (histBoard !== "ALL" && s.board !== histBoard) return false;
        if (histSuite !== "ALL" && (s.suite?.name || "") !== histSuite) return false;
        return true;
      });

      const activeCores = (H.available_cores || []).map(c => c.core).filter(cn => enabledCores.has(cn));
      const allVals = [];
      const seriesList = activeCores.map(cn => {
        const pts = [];
        filtSnaps.forEach((s, xIdx) => {
          const cObj = (s.cores || []).find(c => c.core === cn);
          const val = getCoreMetricVal(cObj, histMetric);
          if (val !== null && !Number.isNaN(val)) {
            allVals.push(val);
            pts.push({ xIdx, val, snap: s, coreObj: cObj });
          }
        });
        return { core: cn, color: histCoreColor[cn] || "#2563eb", pts };
      }).filter(sr => sr.pts.length > 0);

      legendBox.innerHTML = seriesList.map(sr => `
        <span class="legend-item">
          <span class="legend-swatch" style="background:${sr.color};"></span>
          <code>${esc(sr.core)}</code> (${sr.pts.length} 点)
        </span>
      `).join("") + `<span class="legend-item" style="margin-left:auto;color:var(--text-soft);">${esc(mInfo.label)} · ${mInfo.higher_is_better ? "越高越好 ↑" : "越低越好 ↓"} · 实心=CERTIFIED / 空心=DISQUALIFIED</span>`;

      if (!filtSnaps.length || !seriesList.length || !allVals.length) {
        chartBox.innerHTML = `<div style="padding:26px;text-align:center;color:var(--text-soft);font-size:13px;">当前筛选条件下无指标 <code>${esc(histMetric)}</code> 的有效数据点（可切换指标或放宽榜单/Suite 过滤）。</div>`;
        deltaBox.innerHTML = "";
        return;
      }

      const W = 960;
      const Hpx = 300;
      const padL = 62;
      const padR = 26;
      const padT = 22;
      const padB = 56;
      const plotW = W - padL - padR;
      const plotH = Hpx - padT - padB;

      let minV = Math.min(...allVals);
      let maxV = Math.max(...allVals);
      if (minV === maxV) {
        const pad = Math.abs(minV) > 0 ? Math.abs(minV) * 0.15 : 1;
        minV = Math.max(0, minV - pad);
        maxV = maxV + pad;
      } else {
        const span = maxV - minV;
        minV = Math.max(0, minV - span * 0.12);
        maxV = maxV + span * 0.12;
      }

      const xPos = idx => (filtSnaps.length === 1 ? padL + plotW / 2 : padL + (idx / (filtSnaps.length - 1)) * plotW);
      const yPos = v => padT + plotH - ((v - minV) / (maxV - minV)) * plotH;

      let svgParts = [`<svg id="hist-trend-svg" viewBox="0 0 ${W} ${Hpx}" width="100%" style="max-height:330px;display:block;" role="img" aria-label="历史趋势折线图">`];

      // 水平网格线与 Y 轴刻度
      const yTicks = 5;
      for (let i = 0; i <= yTicks; i++) {
        const v = minV + ((maxV - minV) * i) / yTicks;
        const y = yPos(v);
        svgParts.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--border)" stroke-dasharray="${i === 0 ? "" : "3,3"}" />`);
        svgParts.push(`<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="var(--text-soft)" font-size="11" font-family="var(--mono)">${fmtNum(v, digits)}</text>`);
      }

      // X 轴刻度（智能稀疏，防止 >8 点重叠）
      const step = Math.max(1, Math.ceil(filtSnaps.length / 8));
      filtSnaps.forEach((s, i) => {
        if (i % step !== 0 && i !== filtSnaps.length - 1) return;
        const x = xPos(i);
        const topLbl = s.label || s.platform_commit_short || `#${i + 1}`;
        const botLbl = (s.recorded_at || "").slice(5, 16).replace("T", " ");
        svgParts.push(`<line x1="${x.toFixed(1)}" y1="${padT + plotH}" x2="${x.toFixed(1)}" y2="${padT + plotH + 5}" stroke="var(--border-strong)" />`);
        svgParts.push(`<text x="${x.toFixed(1)}" y="${padT + plotH + 18}" text-anchor="middle" fill="var(--text)" font-size="10.5" font-family="var(--mono)" font-weight="600">${esc(String(topLbl).slice(0, 14))}</text>`);
        svgParts.push(`<text x="${x.toFixed(1)}" y="${padT + plotH + 33}" text-anchor="middle" fill="var(--text-soft)" font-size="9.5" font-family="var(--mono)">${esc(botLbl)}</text>`);
      });

      // 绘制各核折线与交互数据点
      seriesList.forEach((sr, sIdx) => {
        if (sr.pts.length >= 2) {
          const d = sr.pts.map((p, k) => `${k === 0 ? "M" : "L"}${xPos(p.xIdx).toFixed(1)},${yPos(p.val).toFixed(1)}`).join(" ");
          svgParts.push(`<path d="${d}" fill="none" stroke="${sr.color}" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round" opacity="0.92" />`);
        }
        sr.pts.forEach((p, pIdx) => {
          const cx = xPos(p.xIdx).toFixed(1);
          const cy = yPos(p.val).toFixed(1);
          const disq = p.coreObj?.certification === "DISQUALIFIED";
          svgParts.push(
            `<circle class="hist-pt" data-sidx="${sIdx}" data-pidx="${pIdx}" cx="${cx}" cy="${cy}" r="5.2" ` +
            `fill="${disq ? "var(--surface)" : sr.color}" stroke="${sr.color}" stroke-width="2.4" style="cursor:pointer;" />`
          );
        });
      });

      svgParts.push("</svg>");
      chartBox.innerHTML = svgParts.join("");

      // 绑定 Tooltip 悬停
      chartBox.querySelectorAll(".hist-pt").forEach(el => {
        const sr = seriesList[Number(el.getAttribute("data-sidx"))];
        const pt = sr.pts[Number(el.getAttribute("data-pidx"))];
        const s = pt.snap;
        const c = pt.coreObj || {};
        const tipHtml = `
          <div class="tt-title">${esc(sr.core)} · ${esc(mInfo.label)} = ${fmtNum(pt.val, digits)} ${esc(mInfo.unit)}</div>
          <div>Snapshot: <code>${esc(s.snapshot_id)}</code></div>
          <div>UTC: <code>${esc(s.recorded_at)}</code>${s.label ? ` · 标签 <code>${esc(s.label)}</code>` : ""}</div>
          <div>Commit: <code>${esc(s.platform_commit_short || "-")}</code> · Suite: <code>${esc(s.suite?.name || "-")}</code></div>
          <div>认证: <b>${esc(c.certification || "-")}</b> · PASS ${c.counts?.pass ?? "-"}/${c.counts?.total ?? "-"} · CPI ${fmtNum(c.avg_cpi, 3)}</div>
        `;
        el.addEventListener("mouseenter", evt => showTip(evt, tipHtml));
        el.addEventListener("mousemove", moveTip);
        el.addEventListener("mouseleave", hideTip);
      });

      // 首尾变化摘要芯片
      deltaBox.innerHTML = seriesList.map(sr => {
        const first = sr.pts[0].val;
        const last = sr.pts[sr.pts.length - 1].val;
        const delta = last - first;
        const sign = delta > 0 ? "+" : "";
        const good = delta === 0 ? null : (mInfo.higher_is_better ? delta > 0 : delta < 0);
        const cls = good === null ? "" : (good ? "hist-pos" : "hist-neg");
        return `
          <span class="hist-delta-chip">
            <span class="legend-swatch" style="background:${sr.color};"></span>
            <b>${esc(sr.core)}</b>: ${fmtNum(first, digits)} → ${fmtNum(last, digits)}
            <span class="${cls}">(${sign}${fmtNum(delta, digits)})</span>
          </span>
        `;
      }).join("");
    }

    // 2) 客户端纯 JS 双版本回归 Diff 计算与渲染（与 platform/history.py diff_snapshots 口径严格一致）
    function computeClientDiff(baseSnap, targetSnap, coreFilter, threshPct) {
      const warns = [];
      if (baseSnap.mode !== targetSnap.mode) warns.push(`快照模式不同: ${baseSnap.mode} vs ${targetSnap.mode}`);
      if (baseSnap.board !== targetSnap.board) warns.push(`榜单类型不同: ${baseSnap.board} vs ${targetSnap.board}`);
      if ((baseSnap.suite?.name || "") !== (targetSnap.suite?.name || "")) {
        warns.push(`测试组合不同: ${baseSnap.suite?.name || "-"} vs ${targetSnap.suite?.name || "-"}`);
      }
      if (baseSnap.mode === "compare" && targetSnap.mode === "compare" && baseSnap.baseline !== targetSnap.baseline) {
        warns.push(`对比基线核不同: ${baseSnap.baseline} vs ${targetSnap.baseline}`);
      }

      const bMap = {};
      (baseSnap.cores || []).forEach(c => { bMap[c.core] = c; });
      const tMap = {};
      (targetSnap.cores || []).forEach(c => { tMap[c.core] = c; });

      const bNames = Object.keys(bMap).filter(cn => coreFilter === "ALL" || cn === coreFilter);
      const tNames = Object.keys(tMap).filter(cn => coreFilter === "ALL" || cn === coreFilter);
      const common = tNames.filter(cn => Boolean(bMap[cn]));
      const added = tNames.filter(cn => !bMap[cn]);
      const removed = bNames.filter(cn => !tMap[cn]);

      let certReg = 0, certRec = 0, stReg = 0, stFix = 0, stOther = 0, perfReg = 0, perfImp = 0, addT = 0, remT = 0;

      const coreDiffs = [...common, ...added, ...removed].map(cn => {
        const ca = bMap[cn] || null;
        const cb = tMap[cn] || null;
        const presence = (ca && cb) ? "common" : (cb ? "added" : "removed");
        const cReg = ca?.certification === "CERTIFIED" && cb?.certification === "DISQUALIFIED";
        const cRec = ca?.certification === "DISQUALIFIED" && cb?.certification === "CERTIFIED";
        if (cReg) certReg++;
        if (cRec) certRec++;
        const numDelta = (a, b) => (a !== null && a !== undefined && b !== null && b !== undefined) ? (Number(b) - Number(a)) : null;
        const upA = ca?.provenance?.upstream_commit || null;
        const upB = cb?.provenance?.upstream_commit || null;
        const rtlA = ca?.provenance?.rtl_tree_sha256 || null;
        const rtlB = cb?.provenance?.rtl_tree_sha256 || null;
        return {
          core: cn,
          presence,
          certA: ca?.certification || "-",
          certB: cb?.certification || "-",
          certReg: cReg,
          certRec: cRec,
          rankA: ca?.rank ?? null,
          rankB: cb?.rank ?? null,
          compDelta: numDelta(ca?.composite_score, cb?.composite_score),
          perfDelta: numDelta(ca?.perf_score, cb?.perf_score),
          cpiDelta: numDelta(ca?.avg_cpi, cb?.avg_cpi),
          cm2Delta: numDelta(ca?.coremark_o2, cb?.coremark_o2),
          passDelta: numDelta(ca?.counts?.pass, cb?.counts?.pass),
          rtlChanged: Boolean((upA && upB && upA !== upB) || (rtlA && rtlB && rtlA !== rtlB)),
        };
      });

      const testDiffs = {};
      common.forEach(cn => {
        const ta = (baseSnap.tests && baseSnap.tests[cn]) ? baseSnap.tests[cn] : {};
        const tb = (targetSnap.tests && targetSnap.tests[cn]) ? targetSnap.tests[cn] : {};
        const allNames = [...new Set([...Object.keys(ta), ...Object.keys(tb)])].sort();
        const sReg = [], sFix = [], sOther = [], pReg = [], pImp = [], aList = [], rList = [];
        const logRatios = [];

        allNames.forEach(tn => {
          const ma = ta[tn];
          const mb = tb[tn];
          if (!ma && mb) { aList.push({ test: tn, suite: mb.suite, visibility: mb.visibility || "public", status: mb.status, cycles: mb.cycles }); return; }
          if (ma && !mb) { rList.push({ test: tn, suite: ma.suite, visibility: ma.visibility || "public", status: ma.status, cycles: ma.cycles }); return; }
          const vis = (ma.visibility === "hidden" || mb.visibility === "hidden") ? "hidden" : "public";
          const sk = mb.suite || ma.suite || "custom";
          if (ma.status !== mb.status) {
            const ev = { test: tn, suite: sk, visibility: vis, stA: ma.status, stB: mb.status, cycA: ma.cycles, cycB: mb.cycles };
            if (ma.status === "PASS" && FAIL_SET.has(mb.status)) sReg.push(ev);
            else if (FAIL_SET.has(ma.status) && mb.status === "PASS") sFix.push(ev);
            else sOther.push(ev);
          }
          if (ma.status === "PASS" && mb.status === "PASS" && ma.cycles > 0 && mb.cycles > 0) {
            logRatios.push(Math.log(mb.cycles / ma.cycles));
            const delta = mb.cycles - ma.cycles;
            const pct = (100.0 * delta) / ma.cycles;
            const pev = { test: tn, suite: sk, visibility: vis, cycA: ma.cycles, cycB: mb.cycles, delta, pct };
            if (pct >= threshPct && delta > 0) pReg.push(pev);
            else if (pct <= -threshPct && delta < 0) pImp.push(pev);
          }
        });

        pReg.sort((x, y) => y.pct - x.pct);
        pImp.sort((x, y) => x.pct - y.pct);
        const gmRatio = logRatios.length ? Math.exp(logRatios.reduce((a, b) => a + b, 0) / logRatios.length) : null;
        testDiffs[cn] = { gmRatio, sReg, sFix, sOther, pReg, pImp, aList, rList };
        stReg += sReg.length; stFix += sFix.length; stOther += sOther.length;
        perfReg += pReg.length; perfImp += pImp.length;
        addT += aList.length; remT += rList.length;
      });

      const hasHardReg = stReg > 0 || certReg > 0;
      const hasImp = stFix > 0 || certRec > 0 || perfImp > 0;
      let verdict = "UNCHANGED";
      if (hasHardReg || (perfReg > 0 && !hasImp)) verdict = "REGRESSION";
      else if (perfReg > 0 && hasImp) verdict = "MIXED";
      else if (hasImp) verdict = "IMPROVED";
      else if (added.length || removed.length || addT || remT || stOther) verdict = "CHANGED";

      return {
        verdict,
        warns,
        coreDiffs,
        testDiffs,
        totals: { stReg, stFix, certReg, certRec, perfReg, perfImp, addT, remT },
      };
    }

    function fmtSigned(v, digits = 1, higherIsBetter = true) {
      if (v === null || v === undefined || Number.isNaN(v)) return "-";
      const sign = v > 0 ? "+" : "";
      const txt = digits === 0 ? `${sign}${Math.round(v)}` : `${sign}${Number(v).toFixed(digits)}`;
      if (v === 0) return txt;
      const good = higherIsBetter ? v > 0 : v < 0;
      return `<span class="${good ? "hist-pos" : "hist-neg"}">${txt}</span>`;
    }

    function renderHistoryDiffPanel() {
      const body = document.getElementById("hist-diff-body");
      if (snaps.length < 2) {
        body.innerHTML = `<div style="padding:18px;color:var(--text-soft);font-size:13px;">当前账本仅有 1 条快照，记录第 2 次提交快照后即可在此执行任意双版本回归 Diff。</div>`;
        return;
      }
      const bSnap = snaps[diffBaseIdx];
      const tSnap = snaps[diffTargetIdx];
      const d = computeClientDiff(bSnap, tSnap, diffCoreFilter, diffThreshPct);
      const vBadge = {
        REGRESSION: `<span class="badge st-FAIL_WRONG_RESULT">🔴 REGRESSION</span>`,
        IMPROVED: `<span class="badge st-PASS">🟢 IMPROVED</span>`,
        MIXED: `<span class="badge st-TIMEOUT">🟡 MIXED</span>`,
        CHANGED: `<span class="badge st-SKIP_INCOMPATIBLE">🔵 CHANGED</span>`,
        UNCHANGED: `<span class="badge st-SKIP_INCOMPATIBLE">⚪ UNCHANGED</span>`,
      }[d.verdict] || esc(d.verdict);

      let htmlParts = [];
      htmlParts.push(`
        <div class="hist-diff-banner verdict-${esc(d.verdict)}">
          <div>
            ${vBadge}
            <span style="margin-left:8px;"><b>Base:</b> <code>${esc(bSnap.snapshot_id)}</code> (${esc(bSnap.label || bSnap.platform_commit_short || "-")})</span>
            <span style="margin:0 6px;">→</span>
            <span><b>Target:</b> <code>${esc(tSnap.snapshot_id)}</code> (${esc(tSnap.label || tSnap.platform_commit_short || "-")})</span>
          </div>
          <span style="font-family:var(--mono);font-size:11.5px;color:var(--text-muted);">周期变动阈值 ±${diffThreshPct}%</span>
        </div>
      `);

      if (d.warns.length) {
        htmlParts.push(`<div class="hist-warn-box">⚠️ <b>可比性提示：</b>${d.warns.map(w => esc(w)).join(" ｜ ")}</div>`);
      }

      htmlParts.push(`
        <div class="hist-diff-stats">
          <div class="hist-stat-box"><div class="lbl">状态回归 (PASS→FAIL)</div><div class="val ${d.totals.stReg > 0 ? "hist-neg" : ""}">${d.totals.stReg}</div></div>
          <div class="hist-stat-box"><div class="lbl">状态修复 (FAIL→PASS)</div><div class="val ${d.totals.stFix > 0 ? "hist-pos" : ""}">${d.totals.stFix}</div></div>
          <div class="hist-stat-box"><div class="lbl">认证降级</div><div class="val ${d.totals.certReg > 0 ? "hist-neg" : ""}">${d.totals.certReg}</div></div>
          <div class="hist-stat-box"><div class="lbl">周期性能变慢</div><div class="val ${d.totals.perfReg > 0 ? "hist-neg" : ""}">${d.totals.perfReg}</div></div>
          <div class="hist-stat-box"><div class="lbl">周期性能提升</div><div class="val ${d.totals.perfImp > 0 ? "hist-pos" : ""}">${d.totals.perfImp}</div></div>
        </div>
      `);

      // 核级汇总表
      htmlParts.push(`
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th class="left">处理器核</th>
                <th class="center">存在性</th>
                <th class="center">认证变化</th>
                <th class="center">排名</th>
                <th>综合分 Δ</th>
                <th>速度分 Δ</th>
                <th>均值 CPI Δ</th>
                <th>CoreMark -O2 Δ</th>
                <th>通过数 Δ</th>
                <th class="center">上游 RTL</th>
              </tr>
            </thead>
            <tbody>
              ${d.coreDiffs.map(cd => {
                const certTxt = `${cd.certReg ? "🔴 " : (cd.certRec ? "🟢 " : "")}${esc(cd.certA)} → ${esc(cd.certB)}`;
                return `
                  <tr>
                    <td class="left"><span class="prog-name">${esc(cd.core)}</span></td>
                    <td class="center"><span class="tag">${esc(cd.presence)}</span></td>
                    <td class="center">${certTxt}</td>
                    <td class="center">${cd.rankA ?? "-"} → ${cd.rankB ?? "-"}</td>
                    <td>${fmtSigned(cd.compDelta, 1, true)}</td>
                    <td>${fmtSigned(cd.perfDelta, 1, true)}</td>
                    <td>${fmtSigned(cd.cpiDelta, 3, false)}</td>
                    <td>${fmtSigned(cd.cm2Delta, 3, true)}</td>
                    <td>${fmtSigned(cd.passDelta, 0, true)}</td>
                    <td class="center">${cd.rtlChanged ? "🔄 变更" : "一致"}</td>
                  </tr>
                `;
              }).join("")}
            </tbody>
          </table>
        </div>
      `);

      // 逐程序明细（按核）
      Object.keys(d.testDiffs).forEach(cn => {
        const td = d.testDiffs[cn];
        const gmTxt = td.gmRatio !== null ? `${td.gmRatio.toFixed(4)}x` : "-";
        const hasDetails = td.sReg.length || td.sFix.length || td.pReg.length || td.pImp.length;
        htmlParts.push(`<div class="hist-sub-section"><h4>🔍 逐程序变更：<code>${esc(cn)}</code>（共同周期几何平均比 <code>${gmTxt}</code>）</h4>`);
        if (!hasDetails) {
          htmlParts.push(`<div style="font-size:12px;color:var(--text-soft);">无状态回归/修复，且无超过 ±${diffThreshPct}% 的周期波动。</div>`);
        } else {
          if (td.sReg.length) {
            htmlParts.push(`<div style="margin-bottom:8px;font-size:12px;"><b>🔴 状态回归：</b>${td.sReg.map(ev => `<span class="tag" style="border-color:var(--fail);color:var(--fail);">${esc(ev.test)}${ev.visibility === "hidden" ? " 🔒" : ""}: ${esc(ev.stA)} → ${esc(ev.stB)}</span>`).join(" ")}</div>`);
          }
          if (td.sFix.length) {
            htmlParts.push(`<div style="margin-bottom:8px;font-size:12px;"><b>🟢 状态修复：</b>${td.sFix.map(ev => `<span class="tag" style="border-color:var(--pass);color:var(--pass);">${esc(ev.test)}${ev.visibility === "hidden" ? " 🔒" : ""}: ${esc(ev.stA)} → ${esc(ev.stB)}</span>`).join(" ")}</div>`);
          }
          const perfRows = [
            ...td.pReg.map(e => ({ ...e, kind: "reg" })),
            ...td.pImp.map(e => ({ ...e, kind: "imp" })),
          ];
          if (perfRows.length) {
            htmlParts.push(`
              <div class="table-wrap" style="margin-top:6px;">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th class="left">程序名</th>
                      <th class="center">层级</th>
                      <th>Base 周期</th>
                      <th>Target 周期</th>
                      <th>变化量</th>
                      <th>变化率</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${perfRows.map(ev => `
                      <tr>
                        <td class="left"><span class="prog-name">${esc(ev.test)}</span>${ev.visibility === "hidden" ? " 🔒" : ""}</td>
                        <td class="center"><span class="tag">${esc(ev.suite)}</span></td>
                        <td>${fmtInt(ev.cycA)}</td>
                        <td>${fmtInt(ev.cycB)}</td>
                        <td class="${ev.kind === "reg" ? "hist-neg" : "hist-pos"}">${ev.delta > 0 ? "+" : ""}${fmtInt(ev.delta)}</td>
                        <td class="${ev.kind === "reg" ? "hist-neg" : "hist-pos"}">${ev.kind === "reg" ? "🐢 +" : "🚀 "}${ev.pct.toFixed(2)}%</td>
                      </tr>
                    `).join("")}
                  </tbody>
                </table>
              </div>
            `);
          }
        }
        htmlParts.push("</div>");
      });

      body.innerHTML = htmlParts.join("");
    }

    // 3) 渲染不可变快照台账
    function renderHistoryLedger() {
      const tbody = document.getElementById("hist-ledger-body");
      document.getElementById("hist-ledger-hint").textContent = `共 ${snaps.length} 条记录`;
      tbody.innerHTML = snaps.slice().reverse().map((s, revIdx) => {
        const origIdx = snaps.length - 1 - revIdx;
        const summaryBits = (s.cores || []).map(c => {
          if (c.composite_score !== null && c.composite_score !== undefined) {
            return `<code>${esc(c.core)}</code>:${fmtNum(c.composite_score, 1)}`;
          }
          if (c.coremark_o2 !== null && c.coremark_o2 !== undefined) {
            return `<code>${esc(c.core)}</code>:CM=${fmtNum(c.coremark_o2, 3)}`;
          }
          return `<code>${esc(c.core)}</code>:${c.counts?.pass ?? 0}/${c.counts?.total ?? 0}`;
        }).join(" · ");
        return `
          <tr>
            <td class="center">${origIdx + 1}</td>
            <td class="left"><span class="prog-name">${esc(s.snapshot_id)}</span>${s.has_hidden ? " 🔒" : ""}</td>
            <td class="left"><code>${esc(s.recorded_at)}</code></td>
            <td class="center"><span class="tag">${esc(s.mode)}/${esc(s.board)}</span></td>
            <td class="center"><code>${esc(s.suite?.name || "-")}</code></td>
            <td class="center"><code>${esc(s.platform_commit_short || "-")}</code></td>
            <td class="left">${esc(s.label || "-")}</td>
            <td class="left">${summaryBits}</td>
            <td class="center">
              <button class="hist-mini-btn" data-set-base="${origIdx}">设为 Base</button>
              <button class="hist-mini-btn" data-set-target="${origIdx}">设为 Target</button>
            </td>
          </tr>
        `;
      }).join("");

      tbody.querySelectorAll("[data-set-base]").forEach(btn => {
        btn.addEventListener("click", () => {
          diffBaseIdx = Number(btn.getAttribute("data-set-base"));
          baseSel.value = String(diffBaseIdx);
          renderHistoryDiffPanel();
          document.getElementById("hist-card-diff").scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
      });
      tbody.querySelectorAll("[data-set-target]").forEach(btn => {
        btn.addEventListener("click", () => {
          diffTargetIdx = Number(btn.getAttribute("data-set-target"));
          targetSel.value = String(diffTargetIdx);
          renderHistoryDiffPanel();
          document.getElementById("hist-card-diff").scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
      });
    }

    renderHistCorePills();
    populateDiffSelectors();
    applyHistView();
    renderHistoryTrendChart();
    renderHistoryDiffPanel();
    renderHistoryLedger();
  }

  // Initial render
  renderBoardAndTrackControls();
  renderLeaderboard();
  renderFairnessContract();
  renderKPIs();
  renderCoreCards();
  renderMainChart();
  renderCPIChart();
  renderAuxChart();
  renderDiagnostics();
  renderCoverageSection();
  renderDynamicProfileSection();
  renderHistorySection();
  renderTableHeader();
  renderTable();
})();
</script>
</body>
</html>
"""


def render_html(payload: dict[str, Any]) -> str:
    safe_title = html.escape(payload["title"], quote=True)
    # 防止 JSON 字符串中出现 `</script>` 提前截断脚本块
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return (
        HTML_TEMPLATE.replace("__PAGE_TITLE__", safe_title).replace(
            "__REPORT_JSON__", safe_json
        )
    )


def generate_report_file(
    input_path: Path | None,
    output_path: Path,
    coverage_path: Path | None = None,
    title: str | None = None,
    history_path: Path | None = None,
    enable_history: bool = True,
    from_history: bool = False,
    history_selector: str = "latest",
    prefer_compare: bool = False,
    dynamic_profile_path: Path | None = None,
    enable_dynamic_profile: bool = True,
    audience: str = "contestant",
) -> Path:
    if from_history:
        eff_hist = history_path if history_path is not None else DEFAULT_HISTORY_PATH
        mode, data, snap_rec = synthesize_report_input_from_history(
            eff_hist,
            snapshot_selector=history_selector,
            prefer_compare=prefer_compare,
        )
        eff_source = eff_hist
        if title is None:
            lbl = snap_rec.get("label")
            commit_s = ((snap_rec.get("platform") or {}).get("repo_commit") or "")[:8]
            suffix = f" · {lbl}" if lbl else (f" · @{commit_s}" if commit_s else "")
            title = f"RISC-V 评测平台在线排行榜与历史演进看板{suffix}"
    else:
        if input_path is None:
            raise ValueError("非 --from-history 模式下必须提供 input_path")
        data = json.loads(input_path.read_text(encoding="utf-8"))
        if "cores" in data and "rows" in data:
            mode = "compare"
        elif "core" in data and "results" in data:
            mode = "single"
        else:
            raise ValueError(f"无法识别的结果 JSON 格式：{input_path}")
        eff_source = input_path

    payload = build_report_payload(
        mode,
        data,
        eff_source,
        coverage_path,
        title=title,
        history_path=history_path,
        enable_history=enable_history,
        dynamic_profile_path=dynamic_profile_path,
        enable_dynamic_profile=enable_dynamic_profile,
        audience=audience,
    )
    html_text = render_html(payload)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html_text, encoding="utf-8", newline="\n")
    return output_path


def main() -> int:
    ap = argparse.ArgumentParser(
        description="RISC-V 评测平台离线交互式可视化报告生成器 (report.py)"
    )
    ap.add_argument(
        "--compare-json",
        type=Path,
        default=None,
        help="多核横向对比 JSON（如 build/compare_ibex_vs_picorv32.json）",
    )
    ap.add_argument(
        "--results-json",
        type=Path,
        default=None,
        help="单核结果 JSON（如 build/ibex/results.json）",
    )
    ap.add_argument(
        "--audience",
        choices=VALID_AUDIENCES,
        default="contestant",
        help="报告视角：contestant（默认极简参赛者视角，仅含排行榜/功能合规/性能对比/失败诊断/历史趋势，构建期不打包内部审计数据）；maintainer（维护者完整分析视角，额外嵌入静态覆盖热力图与动态指令画像 SVG）",
    )
    ap.add_argument(
        "--coverage-json",
        type=Path,
        default=REPO_ROOT / "build" / "coverage_matrix.json",
        help="静态指令覆盖矩阵 JSON（仅 --audience maintainer 生效，默认 build/coverage_matrix.json）",
    )
    ap.add_argument(
        "--no-coverage",
        action="store_true",
        help="即使在 maintainer 视角下也不嵌入静态指令覆盖热力图区块",
    )
    ap.add_argument(
        "--dynamic-profile-json",
        type=Path,
        default=None,
        help="动态指令执行画像 JSON（仅 --audience maintainer 生效；默认自动探测同目录或 build/dynamic_profile.json）",
    )
    ap.add_argument(
        "--no-dynamic-profile",
        action="store_true",
        help="即使在 maintainer 视角下也不嵌入运行时动态指令画像区块",
    )
    ap.add_argument(
        "--history-jsonl",
        type=Path,
        default=DEFAULT_HISTORY_PATH,
        help="历史快照 JSONL 账本路径（默认 history/leaderboard_history.jsonl，不存在则自动跳过「历史演进」页签）",
    )
    ap.add_argument(
        "--no-history",
        action="store_true",
        help="不在报告中嵌入「历史演进」趋势与回归 Diff 页签",
    )
    ap.add_argument(
        "--from-history",
        action="store_true",
        help="直接基于 --history-jsonl 最新/指定快照独立生成完整静态排行榜与历史演进站点（供 GitHub Pages 发布）",
    )
    ap.add_argument(
        "--history-snapshot",
        default="latest",
        help="配合 --from-history 使用：主视图展示的历史快照选择器（默认 latest）",
    )
    ap.add_argument(
        "--prefer-compare",
        action="store_true",
        help="配合 --from-history 与 latest 使用：优先以最新一条多核 compare 快照作为主排行榜视图",
    )
    ap.add_argument(
        "-o",
        "--output",
        type=Path,
        default=REPO_ROOT / "build" / "report.html",
        help="输出 HTML 路径（默认 build/report.html）",
    )
    ap.add_argument("--title", default=None, help="自定义报告标题")
    args = ap.parse_args()

    if args.compare_json and args.results_json:
        print("[ERROR] --compare-json 与 --results-json 不可同时指定", file=sys.stderr)
        return 1

    is_maintainer = args.audience == "maintainer"
    cov_path = None if (args.no_coverage or not is_maintainer) else args.coverage_json
    if cov_path is not None and not cov_path.exists():
        cov_path = None

    if not is_maintainer and args.dynamic_profile_json is not None and not args.no_dynamic_profile:
        print(
            "[WARN] 当前为 contestant 参赛者极简视角，按构建期隔离策略已忽略 --dynamic-profile-json"
            "（如需嵌入静态覆盖热力图与动态画像，请显式添加 --audience maintainer）。",
            file=sys.stderr,
        )
    dyn_explicit = None if (args.no_dynamic_profile or not is_maintainer) else args.dynamic_profile_json
    if dyn_explicit is not None and not dyn_explicit.exists():
        print(f"[ERROR] --dynamic-profile-json 文件不存在: {dyn_explicit}", file=sys.stderr)
        return 1

    hist_path = None if args.no_history else args.history_jsonl
    if args.from_history:
        if args.no_history:
            print("[ERROR] --from-history 与 --no-history 不可同时指定", file=sys.stderr)
            return 1
        if hist_path is None or not hist_path.is_file():
            print(f"[ERROR] 历史账本不存在，无法执行 --from-history: {args.history_jsonl}", file=sys.stderr)
            return 1
        eff_dyn = (
            _resolve_dynamic_profile_path(
                dyn_explicit,
                hist_path.parent,
                enable_dynamic_profile=not args.no_dynamic_profile,
            )
            if is_maintainer
            else None
        )
        out = generate_report_file(
            None,
            args.output,
            coverage_path=cov_path,
            title=args.title,
            history_path=hist_path,
            enable_history=True,
            from_history=True,
            history_selector=args.history_snapshot,
            prefer_compare=args.prefer_compare,
            dynamic_profile_path=eff_dyn,
            enable_dynamic_profile=(is_maintainer and not args.no_dynamic_profile),
            audience=args.audience,
        )
        size_kb = out.stat().st_size / 1024
        print(
            f"[ OK ] 静态历史排行榜站点已生成: {safe_rel(out)} ({size_kb:.1f} KB) "
            f"[视角: {args.audience}, 账本: {safe_rel(hist_path)}"
            + (f", 覆盖矩阵: {safe_rel(cov_path)}" if cov_path else "")
            + (f", 动态画像: {safe_rel(eff_dyn)}" if eff_dyn else "")
            + "]"
        )
        return 0

    if args.compare_json:
        input_path = args.compare_json
    elif args.results_json:
        input_path = args.results_json
    else:
        try:
            _, input_path = discover_default_input()
        except FileNotFoundError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    if not input_path.exists():
        print(f"[ERROR] 输入文件不存在: {input_path}", file=sys.stderr)
        return 1

    eff_dyn = (
        _resolve_dynamic_profile_path(
            dyn_explicit,
            input_path.parent,
            enable_dynamic_profile=not args.no_dynamic_profile,
        )
        if is_maintainer
        else None
    )
    out = generate_report_file(
        input_path,
        args.output,
        coverage_path=cov_path,
        title=args.title,
        history_path=hist_path if (hist_path is not None and hist_path.is_file()) else None,
        enable_history=not args.no_history,
        dynamic_profile_path=eff_dyn,
        enable_dynamic_profile=(is_maintainer and not args.no_dynamic_profile),
        audience=args.audience,
    )
    size_kb = out.stat().st_size / 1024
    print(
        f"[ OK ] 可视化报告已生成: {safe_rel(out)} ({size_kb:.1f} KB) "
        f"[视角: {args.audience}, 数据源: {safe_rel(input_path)}"
        + (f", 覆盖矩阵: {safe_rel(cov_path)}" if cov_path else "")
        + (f", 动态画像: {safe_rel(eff_dyn)}" if eff_dyn else "")
        + (f", 历史账本: {safe_rel(hist_path)}" if (hist_path is not None and hist_path.is_file()) else "")
        + "]"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
