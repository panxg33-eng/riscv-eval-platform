#!/usr/bin/env python3
"""platform/history.py -- RISC-V 打榜平台 · 历史版本持久化、防篡改哈希链与跨提交回归 Diff 引擎

核心职责：
  1. 不可变 JSONL 历史账本（默认 history/leaderboard_history.jsonl）：
     - 兼容摄入 platform/runner.py 生成的多核横向对比 JSON（compare_*.json）与单核结果 JSON（results.json）；
     - 每条快照记录按 platform/schemas/history_snapshot.schema.json (Draft 2020-12) 严格校验；
     - 通过 prev_record_sha256 + record_sha256 构成防篡改追加哈希链（删行、改值、重排均可被 verify 精准捕获）；
     - 严格继承 公开/隐藏测试防作弊边界：仅落盘脱敏后的公开分/隐藏分与测试状态/周期/CPI/体积，
       严禁写入隐藏用例原始失败原因、输入路径、串口日志或黄金答案；
     - 绑定平台仓 Git Commit 与各被测核 1 场景 A 溯源锚点（upstream_commit / rtl_tree_sha256）。
  2. 趋势时序聚合（trend）与前端离线看板数据出口（build_history_report_payload / export-payload）：
     - 按核提取跨提交得分、CPI、CoreMark/MHz、周期比、通过率等时序曲线，供 report.py「历史演进」页签
       直接内嵌渲染零 CDN 折线图与前端任意双版本交互 Diff。
  3. 任意双版本回归 Diff 引擎（diff）：
     - 支持按 snapshot_id（精确或唯一前缀）、label、commit 前缀、latest / prev / HEAD~N / 整数下标选择任意两版；
     - 对比核心得分/排名/认证状态/CoreMark/CPI/上游 RTL 变更，以及逐程序状态回归（PASS -> FAIL）、
       修复（FAIL -> PASS）、周期性能回归/提升与几何平均周期比；支持 --fail-on-regression 作为 CI 门禁。

常用子命令：
  python3 platform/history.py record build/compare_ibex_vs_picorv32.json --label v0.2.0
  python3 platform/history.py list --last 10
  python3 platform/history.py verify --strict
  python3 platform/history.py trend --core ibex --metric composite_score --markdown
  python3 platform/history.py diff prev latest --cycle-threshold-pct 2.0 --markdown
  python3 platform/history.py export-payload --out build/history_payload.json
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - optional fallback on minimal host Python
    yaml = None

try:
    from jsonschema import Draft202012Validator  # type: ignore
except ImportError:  # pragma: no cover - optional fallback on minimal host Python
    Draft202012Validator = None


REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = Path(__file__).resolve().parent / "schemas"
CORES_DIR = REPO_ROOT / "cores"
HISTORY_SCHEMA_PATH = SCHEMAS_DIR / "history_snapshot.schema.json"
DEFAULT_HISTORY_PATH = REPO_ROOT / "history" / "leaderboard_history.jsonl"

SCHEMA_VERSION = 1
DEFAULT_CYCLE_THRESHOLD_PCT = 2.0

ST_PASS = "PASS"
ST_FAIL_WRONG = "FAIL_WRONG_RESULT"
ST_FAIL_COMPILE = "FAIL_COMPILE"
ST_FAIL_SIM = "FAIL_SIM_ERROR"
ST_TIMEOUT = "TIMEOUT"
ST_SKIP = "SKIP_INCOMPATIBLE"
ST_SKIP_GATED = "SKIP_FUNC_GATE"

FAIL_STATES = frozenset({ST_FAIL_WRONG, ST_FAIL_COMPILE, ST_FAIL_SIM, ST_TIMEOUT})
VALID_STATUSES = frozenset({ST_PASS, ST_SKIP, ST_SKIP_GATED, *FAIL_STATES})
VALID_SUITES = frozenset({"isa", "bench", "custom", "smoke"})
FUNC_SUITES = frozenset({"isa", "custom"})
PERF_SUITES = frozenset({"bench"})
VALID_BOARDS = frozenset({"standard", "extreme", "ablation", "single", "custom"})
VALID_CERTIFICATIONS = frozenset({"CERTIFIED", "DISQUALIFIED", "UNVERIFIED"})
STANDARD_ISA_CLASSES = ("RV32I", "RV32IM", "RV32IMC")

COMMIT_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SNAPSHOT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,127}$")
UTC_TS_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
HEAD_TILDE_RE = re.compile(r"^HEAD~(\d+)$", re.IGNORECASE)
INT_INDEX_RE = re.compile(r"^-?\d+$")

# 严格允许落盘到历史快照每个测试条目的字段白名单（防 隐藏信息外泄）
ALLOWED_TEST_METRIC_KEYS = frozenset({
    "suite",
    "visibility",
    "benchmark_tier",
    "status",
    "cycles",
    "instret",
    "cpi",
    "text_bytes",
    "score",
    "bus_wait_cycles",
})

# 趋势图表与 CLI 支持的核心指标定义（同时导出给 report.py 前端下拉菜单）
TREND_METRICS: list[dict[str, Any]] = [
    {"key": "composite_score", "label": "综合分", "unit": "分", "higher_is_better": True},
    {"key": "perf_score", "label": "同频速度分", "unit": "分", "higher_is_better": True},
    {"key": "compliance_score", "label": "功能合规分", "unit": "分", "higher_is_better": True},
    {"key": "code_density_score", "label": "代码密度分", "unit": "分", "higher_is_better": True},
    {"key": "public_score", "label": "公开集综合分", "unit": "分", "higher_is_better": True},
    {"key": "hidden_score", "label": "隐藏集综合分", "unit": "分", "higher_is_better": True},
    {"key": "avg_cpi", "label": "均值 CPI", "unit": "CPI", "higher_is_better": False},
    {"key": "cycle_ratio", "label": "周期比 (相对基线)", "unit": "x", "higher_is_better": False},
    {"key": "coremark_o2", "label": "CoreMark -O2 (仿真估算)", "unit": "CM/MHz", "higher_is_better": True},
    {"key": "coremark_o3", "label": "CoreMark -O3 (仿真估算)", "unit": "CM/MHz", "higher_is_better": True},
    {"key": "compat_pass_rate_pct", "label": "兼容通过率", "unit": "%", "higher_is_better": True},
    {"key": "pass_count", "label": "通过用例数", "unit": "项", "higher_is_better": True},
    {"key": "fail_count", "label": "失败用例数", "unit": "项", "higher_is_better": False},
]
TREND_METRIC_KEYS = {m["key"] for m in TREND_METRICS}

_VALIDATOR_CACHE: Any = None


# ---------------------------------------------------------------------------
# 基础工具：哈希、时间、脱敏路径、Git / CI 上下文、核心元数据兜底
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json_line(obj: dict[str, Any]) -> str:
    """将单条快照记录序列化为确定性紧凑单行 JSON（无换行符，键按字典序排列）。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_record_sha256(record: dict[str, Any]) -> str:
    """计算快照记录的自校验 SHA-256（覆盖除 record_sha256 外全部字段，含 prev_record_sha256）。"""
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    return sha256_bytes(canonical_json_line(body).encode("utf-8"))


def compute_snapshot_content_fingerprint(record: dict[str, Any]) -> str:
    """计算快照的核心评测内容指纹（剥离时间/ID/CI 运行号/链哈希），用于 --skip-if-unchanged 去重。"""
    payload = {
        "mode": record.get("mode"),
        "board": record.get("board"),
        "baseline": record.get("baseline"),
        "perf_baseline": record.get("perf_baseline"),
        "suite": record.get("suite"),
        "repo_commit": (record.get("platform") or {}).get("repo_commit"),
        "fairness": record.get("fairness"),
        "cores": record.get("cores"),
        "sub_boards": record.get("sub_boards"),
        "tests": record.get("tests"),
    }
    return sha256_bytes(canonical_json_line(payload).encode("utf-8"))


def normalize_utc_timestamp(ts: str | None = None) -> str:
    """生成或规范化 UTC ISO-8601 时间戳（固定 YYYY-MM-DDTHH:MM:SSZ 格式）。"""
    if ts is None:
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = ts.strip()
    if UTC_TS_RE.fullmatch(raw):
        # 校验日期合法性
        datetime.datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ")
        return raw
    iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    dt = datetime.datetime.fromisoformat(iso_candidate)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = dt.astimezone(datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_source_label(path: Path, base: Path = REPO_ROOT) -> str:
    """返回安全的源路径标识：仓内用相对 POSIX 路径，仓外仅保留 basename 以防泄漏宿主机私密路径。"""
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.name or "input.json"


def _geomean(values: list[float]) -> float | None:
    pos = [v for v in values if v is not None and v > 0]
    if not pos:
        return None
    return math.exp(sum(math.log(v) for v in pos) / len(pos))


def _to_int_or_none(val: Any, *, min_val: int = 0) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return iv if iv >= min_val else None


def _to_float_or_none(
    val: Any,
    *,
    min_val: float | None = None,
    exclusive_min: float | None = None,
    max_val: float | None = None,
    digits: int | None = None,
) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(fv) or math.isinf(fv):
        return None
    if min_val is not None and fv < min_val:
        return None
    if exclusive_min is not None and fv <= exclusive_min:
        return None
    if max_val is not None and fv > max_val:
        return None
    return round(fv, digits) if digits is not None else fv


def _clean_hex(val: Any, length: int, *, lower: bool = True) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if len(s) != length:
        return None
    try:
        int(s, 16)
    except ValueError:
        return None
    return s.lower() if lower else s


def _run_git(cmd: list[str], cwd: Path, timeout: float = 10.0) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *cmd],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            return None
        return (proc.stdout or "").strip()
    except Exception:
        return None


def collect_platform_git_context(
    repo_dir: Path = REPO_ROOT,
    *,
    commit_override: str | None = None,
    branch_override: str | None = None,
    tag_override: str | None = None,
    dirty_override: bool | None = None,
) -> dict[str, Any]:
    """采集平台仓库当前 Git 元数据（支持 CLI 显式覆写，便于离线/CI/测试复现）。"""
    repo_commit: str | None = None
    repo_branch: str | None = None
    repo_tag: str | None = None
    repo_dirty: bool | None = None
    commit_subject: str | None = None
    commit_author_date: str | None = None

    if (repo_dir / ".git").exists():
        head = _run_git(["rev-parse", "HEAD"], repo_dir)
        repo_commit = _clean_hex(head, 40)
        branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_dir)
        if branch and branch != "HEAD":
            repo_branch = branch
        tag = _run_git(["describe", "--tags", "--exact-match"], repo_dir)
        if tag:
            repo_tag = tag
        status = _run_git(["status", "--porcelain"], repo_dir, timeout=30.0)
        if status is not None:
            repo_dirty = bool(status.strip())
        subj = _run_git(["show", "-s", "--format=%s", "HEAD"], repo_dir)
        if subj:
            commit_subject = subj.splitlines()[0][:200]
        adate = _run_git(["show", "-s", "--format=%cI", "HEAD"], repo_dir)
        if adate:
            commit_author_date = adate.splitlines()[0]

    if commit_override is not None:
        cleaned = _clean_hex(commit_override, 40)
        if not cleaned:
            raise ValueError(f"--commit 必须为 40 位完整 Git SHA，收到: {commit_override!r}")
        repo_commit = cleaned
    if branch_override is not None:
        repo_branch = branch_override.strip() or None
    if tag_override is not None:
        repo_tag = tag_override.strip() or None
    if dirty_override is not None:
        repo_dirty = bool(dirty_override)

    return {
        "repo_commit": repo_commit,
        "repo_branch": repo_branch,
        "repo_tag": repo_tag,
        "repo_dirty": repo_dirty,
        "commit_subject": commit_subject,
        "commit_author_date": commit_author_date,
    }


def collect_ci_context(env: dict[str, str] | None = None) -> dict[str, Any]:
    """采集 GitHub Actions 运行上下文（本地运行时 provider=local）。"""
    e = os.environ if env is None else env
    in_ci = str(e.get("GITHUB_ACTIONS", "")).lower() == "true"
    server = e.get("GITHUB_SERVER_URL", "").strip()
    repo = e.get("GITHUB_REPOSITORY", "").strip()
    run_id = e.get("GITHUB_RUN_ID", "").strip() or None
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if (server and repo and run_id) else None
    return {
        "in_ci": in_ci,
        "provider": "github_actions" if in_ci else "local",
        "run_id": run_id,
        "run_attempt": e.get("GITHUB_RUN_ATTEMPT", "").strip() or None,
        "run_url": run_url,
        "workflow": e.get("GITHUB_WORKFLOW", "").strip() or None,
        "event_name": e.get("GITHUB_EVENT_NAME", "").strip() or None,
        "ref": e.get("GITHUB_REF", "").strip() or None,
        "actor": e.get("GITHUB_ACTOR", "").strip() or None,
    }


def derive_standard_isa_class(xlen: int, extensions: list[str] | set[str]) -> str | None:
    """与 runner.py 对齐：将核扩展集合归类为标准三类分榜 (RV32I / RV32IM / RV32IMC)。"""
    if xlen != 32:
        return None
    exts = {str(e).strip() for e in extensions if str(e).strip()}
    if "I" not in exts:
        return None
    has_m = "M" in exts
    has_c = "C" in exts
    if has_m and has_c:
        return "RV32IMC"
    if has_m:
        return "RV32IM"
    if not has_c:
        return "RV32I"
    return "RV32IMC"


def _derive_cache_label(microarch: dict[str, Any] | None) -> tuple[bool, str]:
    if not isinstance(microarch, dict):
        return False, "无 Cache"
    cache = microarch.get("cache")
    if isinstance(cache, dict):
        has_c = cache.get("has_cache")
        lbl = cache.get("label")
        if isinstance(has_c, bool):
            if has_c:
                if isinstance(lbl, str) and lbl.strip():
                    return True, lbl.strip()
                parts: list[str] = []
                ikb = cache.get("icache_kb")
                dkb = cache.get("dcache_kb")
                if ikb:
                    parts.append(f"I${ikb}KB")
                if dkb:
                    parts.append(f"D${dkb}KB")
                return True, "+".join(parts) if parts else "有 Cache"
            return False, str(lbl).strip() if isinstance(lbl, str) and lbl.strip() else "无 Cache"
        ic = cache.get("icache")
        dc = cache.get("dcache")
        has_ic = isinstance(ic, dict) and bool(ic.get("enabled", ic.get("size_kb")))
        has_dc = isinstance(dc, dict) and bool(dc.get("enabled", dc.get("size_kb")))
        if has_ic or has_dc:
            parts = []
            if has_ic:
                sz = ic.get("size_kb")
                parts.append(f"I${sz}KB" if sz else "I$")
            if has_dc:
                sz = dc.get("size_kb")
                parts.append(f"D${sz}KB" if sz else "D$")
            return True, "+".join(parts)
    return False, "无 Cache"


def _load_core_yaml_meta(core_name: str) -> dict[str, Any]:
    """尽力读取 cores/<core>/core.yaml 元数据用于补齐单核/旧版 JSON 缺失字段，缺省安全返回空字典。"""
    p = CORES_DIR / core_name / "core.yaml"
    if not p.is_file():
        return {}
    try:
        text = p.read_text(encoding="utf-8")
        if yaml is not None:
            doc = yaml.safe_load(text)
            return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}
    return {}


def _read_provenance_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and doc.get("schema_version") == 1 and "upstream_rtl" in doc:
            return doc
    except Exception:
        return None
    return None


def _load_provenance_anchor(
    core_name: str,
    *,
    embedded_profile: dict[str, Any] | None = None,
    provenance_dir: Path | None = None,
    source_dir: Path | None = None,
    core_yaml_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """提取 1 场景 A 溯源锚点（upstream_commit / rtl_tree_sha256 / attestation_status / digest）。"""
    upstream_commit: str | None = None
    rtl_tree_sha256: str | None = None
    attestation_status: str | None = None
    provenance_digest: str | None = None

    # 1) 优先从 compare JSON 中已嵌入的 core_profiles 提取
    if isinstance(embedded_profile, dict):
        att = embedded_profile.get("provenance_attestation")
        if isinstance(att, dict):
            upstream_commit = _clean_hex(att.get("pinned_commit") or att.get("upstream_commit"), 40)
            rtl_tree_sha256 = _clean_hex(att.get("rtl_tree_sha256"), 64)
            st = att.get("attestation_status")
            if st in ("verified_ci", "reproducible_local", "unverified_dirty"):
                attestation_status = st
            provenance_digest = _clean_hex(att.get("provenance_digest_sha256"), 64)
        prov_meta = embedded_profile.get("provenance")
        if not upstream_commit and isinstance(prov_meta, dict):
            upstream_commit = _clean_hex(prov_meta.get("commit"), 40)

    # 2) 若缺失则按候选目录探测 provenance.json
    if not (rtl_tree_sha256 and provenance_digest):
        candidates: list[Path] = []
        if provenance_dir is not None:
            candidates.append(provenance_dir / f"{core_name}_provenance.json")
            candidates.append(provenance_dir / core_name / "provenance.json")
            candidates.append(provenance_dir / "provenance.json")
        if source_dir is not None:
            candidates.append(source_dir / "provenance.json")
            candidates.append(source_dir / core_name / "provenance.json")
        candidates.append(REPO_ROOT / "build" / core_name / "provenance.json")

        for cand in candidates:
            pdoc = _read_provenance_json(cand)
            if pdoc is not None and (pdoc.get("core") or {}).get("name") == core_name:
                up = pdoc.get("upstream_rtl") or {}
                upstream_commit = upstream_commit or _clean_hex(up.get("pinned_commit"), 40)
                rtl_tree_sha256 = rtl_tree_sha256 or _clean_hex(up.get("rtl_tree_sha256"), 64)
                st = pdoc.get("attestation_status")
                if not attestation_status and st in ("verified_ci", "reproducible_local", "unverified_dirty"):
                    attestation_status = st
                provenance_digest = provenance_digest or _clean_hex(pdoc.get("provenance_digest_sha256"), 64)
                break

    # 3) 若仍缺 upstream_commit，回退读取 core.yaml 的 source.commit
    if not upstream_commit and isinstance(core_yaml_meta, dict):
        src = core_yaml_meta.get("source")
        if isinstance(src, dict):
            upstream_commit = _clean_hex(src.get("commit"), 40)

    return {
        "upstream_commit": upstream_commit,
        "rtl_tree_sha256": rtl_tree_sha256,
        "attestation_status": attestation_status,
        "provenance_digest_sha256": provenance_digest,
    }


# ---------------------------------------------------------------------------
# Schema 校验
# ---------------------------------------------------------------------------

def _get_schema_validator() -> Any:
    global _VALIDATOR_CACHE
    if _VALIDATOR_CACHE is not None:
        return _VALIDATOR_CACHE
    if Draft202012Validator is None:
        return None
    schema = json.loads(HISTORY_SCHEMA_PATH.read_text(encoding="utf-8"))
    _VALIDATOR_CACHE = Draft202012Validator(schema)
    return _VALIDATOR_CACHE


def validate_snapshot_doc(doc: dict[str, Any], *, require_jsonschema: bool = False) -> list[str]:
    """使用 history_snapshot.schema.json (Draft 2020-12) 校验单条快照文档。"""
    validator = _get_schema_validator()
    if validator is None:
        if require_jsonschema:
            return ["未安装 jsonschema 库，无法执行 Draft 2020-12 Schema 校验（请使用 venv 或 pip install jsonschema）"]
        # 最小结构兜底（仅在宿主机无依赖环境下使用）
        errs: list[str] = []
        for req in ("schema_version", "snapshot_id", "recorded_at", "mode", "board", "cores", "tests", "record_sha256"):
            if req not in doc:
                errs.append(f"<root>: missing required key {req!r}")
        if doc.get("schema_version") != SCHEMA_VERSION:
            errs.append(f"schema_version: expected {SCHEMA_VERSION}")
        return errs

    errors = sorted(validator.iter_errors(doc), key=lambda e: list(e.path))
    return [f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errors]


# ---------------------------------------------------------------------------
# 严格脱敏与快照规范化构造
# ---------------------------------------------------------------------------

def _sanitize_test_metric(
    raw: dict[str, Any],
    *,
    fallback_suite: str = "custom",
    forced_visibility: str | None = None,
) -> dict[str, Any]:
    """将 runner.py 的单条测试结果脱敏为快照白名单指标。

    安全红线（对齐 ）：
      - 绝不拷贝 reason / rel_dir / log / expected_file / input_file 或任意额外字段；
      - 即使输入包含未脱敏的隐藏失败原因，也绝不会进入 history/leaderboard_history.jsonl。
    """
    suite = str(raw.get("suite") or fallback_suite or "custom").strip()
    if suite not in VALID_SUITES:
        suite = "custom"

    raw_vis = str(raw.get("visibility") or "").strip().lower()
    raw_rel = str(raw.get("rel_dir") or "")
    is_hidden = (
        forced_visibility == "hidden"
        or raw_vis == "hidden"
        or raw_rel.startswith("<hidden>")
    )
    visibility = "hidden" if is_hidden else "public"

    status = str(raw.get("status") or ST_FAIL_SIM).strip()
    if status not in VALID_STATUSES:
        status = ST_FAIL_SIM

    metric: dict[str, Any] = {
        "suite": suite,
        "visibility": visibility,
        "status": status,
        "cycles": _to_int_or_none(raw.get("cycles"), min_val=0),
        "instret": _to_int_or_none(raw.get("instret"), min_val=0),
        "cpi": _to_float_or_none(raw.get("cpi"), min_val=0.0, digits=3),
        "text_bytes": _to_int_or_none(raw.get("text_bytes"), min_val=0),
        "score": None if is_hidden else _to_float_or_none(raw.get("score"), min_val=0.0, max_val=1_000_000.0, digits=4),
        "bus_wait_cycles": _to_int_or_none(raw.get("bus_wait_cycles"), min_val=0),
    }
    raw_tier = str(raw.get("benchmark_tier") or "").strip()
    if raw_tier in ("shortened_sim", "formal_hardware"):
        metric["benchmark_tier"] = raw_tier
    return metric


_HIDDEN_ALIAS_RE = re.compile(r"^hidden_(?:perf|func)_\d{2,}$")


def _build_hidden_alias_map(items: list[tuple[str, str, str]]) -> dict[str, str]:
    """防御性对隐藏测试真实题名做确定性、幂等盲测匿名化（hidden_perf_XX / hidden_func_XX）。"""
    perf_real: set[str] = set()
    func_real: set[str] = set()
    alias_map: dict[str, str] = {}
    used_p: set[str] = set()
    used_f: set[str] = set()
    for name, suite, vis in items:
        if vis != "hidden":
            continue
        if _HIDDEN_ALIAS_RE.match(name):
            alias_map[name] = name
            (used_p if name.startswith("hidden_perf_") else used_f).add(name)
        elif suite in PERF_SUITES:
            perf_real.add(name)
        else:
            func_real.add(name)
    ip = 1
    for rn in sorted(perf_real):
        while f"hidden_perf_{ip:02d}" in used_p:
            ip += 1
        alias_map[rn] = f"hidden_perf_{ip:02d}"
        used_p.add(alias_map[rn])
        ip += 1
    if_idx = 1
    for rn in sorted(func_real):
        while f"hidden_func_{if_idx:02d}" in used_f:
            if_idx += 1
        alias_map[rn] = f"hidden_func_{if_idx:02d}"
        used_f.add(alias_map[rn])
        if_idx += 1
    return alias_map


def _infer_snapshot_benchmark_tier(
    data: dict[str, Any],
    tests_by_core: dict[str, dict[str, dict[str, Any]]],
) -> str:
    """推断快照的评测档位（shortened_sim / formal_hardware / mixed）。"""
    ts = data.get("tier_summary") if isinstance(data.get("tier_summary"), dict) else {}
    eff = str(ts.get("effective_tier") or "").strip()
    if eff in ("shortened_sim", "formal_hardware", "mixed"):
        return eff
    fc = data.get("fairness_contract") if isinstance(data.get("fairness_contract"), dict) else {}
    fc_tier = str(fc.get("benchmark_tier") or "").strip()
    if fc_tier in ("shortened_sim", "formal_hardware", "mixed"):
        return fc_tier
    tiers: set[str] = set()
    perf_tiers: set[str] = set()
    for tmap in tests_by_core.values():
        for m in tmap.values():
            t = str(m.get("benchmark_tier") or "shortened_sim")
            tiers.add(t)
            if m.get("suite") in PERF_SUITES:
                perf_tiers.add(t)
    basis = perf_tiers or tiers
    if len(basis) > 1:
        return "mixed"
    if basis == {"formal_hardware"}:
        return "formal_hardware"
    return "shortened_sim"


def _detect_input_mode(data: dict[str, Any]) -> str:
    if isinstance(data.get("cores"), list) and isinstance(data.get("rows"), list):
        return "compare"
    if isinstance(data.get("core"), str) and isinstance(data.get("results"), list):
        return "single"
    raise ValueError("无法识别输入 JSON 类型：需要 runner.py 生成的多核 compare JSON 或单核 results.json")


def _infer_board(
    mode: str,
    data: dict[str, Any],
    core_summaries: list[dict[str, Any]],
    suite_name: str | None,
    row_names: set[str],
    explicit_board: str | None,
) -> str:
    if explicit_board is not None:
        b = explicit_board.strip().lower()
        if b not in VALID_BOARDS:
            raise ValueError(f"非法 --board 取值: {explicit_board!r}，可选 {sorted(VALID_BOARDS)}")
        return b
    sn = (suite_name or "").lower()
    if "extreme" in sn or ("coremark_o3" in row_names) or ("coremark_os" in row_names):
        return "extreme"
    if mode == "single":
        return "single"
    ab_cnt = sum(1 for c in core_summaries if c["role"] == "ablation")
    if ab_cnt > 0:
        return "ablation"
    return "standard"


def _normalize_compare_snapshot(
    data: dict[str, Any],
    *,
    source_dir: Path | None,
    provenance_dir: Path | None,
) -> dict[str, Any]:
    core_names = [str(c) for c in data.get("cores") or []]
    if not core_names:
        raise ValueError("compare JSON 中 cores 列表为空")
    baseline = str(data.get("baseline") or core_names[0])
    perf_baseline = data.get("perf_baseline")
    perf_baseline = str(perf_baseline) if perf_baseline else None

    rows = data.get("rows") or []
    core_profiles = data.get("core_profiles") or {}
    counts_map = data.get("counts") or {}
    cert_map = data.get("certifications") or {}
    vis_summary_map = data.get("visibility_summary") or {}
    avg_cpi_map = data.get("avg_cpi") or {}
    gm_all_map = data.get("geomean_cycle_ratio_all_common") or data.get("geomean_cycle_ratio_over_baseline") or {}
    fc = data.get("fairness_contract") or {}
    sp = data.get("suite_profile") or {}

    # 提取脱敏后的逐程序测试指标（防御性对隐藏题名做严格盲测匿名化）
    tests_by_core: dict[str, dict[str, dict[str, Any]]] = {cn: {} for cn in core_names}
    row_names: set[str] = set()
    any_hidden_row = bool(data.get("has_hidden", False))

    alias_inputs: list[tuple[str, str, str]] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        rn = str(row["name"])
        rs = str(row.get("suite") or "custom")
        r_is_h = str(row.get("visibility") or "").lower() == "hidden" or any(
            isinstance(row.get(cn), dict)
            and (
                str(row[cn].get("visibility") or "").lower() == "hidden"
                or str(row[cn].get("rel_dir") or "").startswith("<hidden>")
            )
            for cn in core_names
        )
        alias_inputs.append((rn, rs, "hidden" if r_is_h else "public"))
    hidden_alias_map = _build_hidden_alias_map(alias_inputs)

    for row in rows:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        raw_tname = str(row["name"])
        r_suite = str(row.get("suite") or "custom")
        row_vis = "hidden" if (
            str(row.get("visibility") or "").lower() == "hidden"
            or raw_tname in hidden_alias_map
        ) else None
        tname = hidden_alias_map.get(raw_tname, raw_tname) if row_vis == "hidden" else raw_tname
        row_names.add(tname)
        if row_vis == "hidden":
            any_hidden_row = True
        for cn in core_names:
            raw_item = row.get(cn)
            if isinstance(raw_item, dict):
                metric = _sanitize_test_metric(raw_item, fallback_suite=r_suite, forced_visibility=row_vis)
                if metric["visibility"] == "hidden":
                    any_hidden_row = True
                tests_by_core[cn][tname] = metric

    # 优先依据 leaderboard 字段提取核心汇总（保留排名顺序），兼容缺省 leaderboard 的旧版 compare JSON
    lb_entries = data.get("leaderboard") or []
    lb_by_core = {str(e["core"]): e for e in lb_entries if isinstance(e, dict) and e.get("core")}
    ordered_cores = [str(e["core"]) for e in lb_entries if isinstance(e, dict) and e.get("core") in core_names]
    for cn in core_names:
        if cn not in ordered_cores:
            ordered_cores.append(cn)

    core_summaries: list[dict[str, Any]] = []
    for cn in ordered_cores:
        lb = lb_by_core.get(cn) or {}
        prof = core_profiles.get(cn) if isinstance(core_profiles, dict) else None
        prof = prof if isinstance(prof, dict) else {}
        ymeta = _load_core_yaml_meta(cn)
        tmap = tests_by_core.get(cn) or {}

        # 计数统计（优先 leaderboard，缺失则从 counts_map 或 tmap 现算）
        c_counts_raw = counts_map.get(cn) if isinstance(counts_map, dict) else {}
        c_counts_raw = c_counts_raw if isinstance(c_counts_raw, dict) else {}
        pass_cnt = _to_int_or_none(lb.get("pass_count"))
        if pass_cnt is None:
            pass_cnt = _to_int_or_none(c_counts_raw.get(ST_PASS))
        if pass_cnt is None:
            pass_cnt = sum(1 for m in tmap.values() if m["status"] == ST_PASS)

        skip_cnt = _to_int_or_none(lb.get("skip_count"))
        if skip_cnt is None:
            skip_cnt = _to_int_or_none(c_counts_raw.get(ST_SKIP))
        if skip_cnt is None:
            skip_cnt = sum(1 for m in tmap.values() if m["status"] == ST_SKIP)

        gated_cnt = _to_int_or_none(lb.get("gated_count"))
        if gated_cnt is None:
            gated_cnt = _to_int_or_none(c_counts_raw.get(ST_SKIP_GATED))
        if gated_cnt is None:
            gated_cnt = sum(1 for m in tmap.values() if m["status"] == ST_SKIP_GATED)

        fail_cnt = _to_int_or_none(lb.get("fail_count"))
        if fail_cnt is None:
            fail_cnt = sum(_to_int_or_none(c_counts_raw.get(st)) or 0 for st in FAIL_STATES) if c_counts_raw else sum(
                1 for m in tmap.values() if m["status"] in FAIL_STATES
            )

        total_cnt = _to_int_or_none(lb.get("total_count"))
        if total_cnt is None:
            total_cnt = len(tmap) if tmap else (pass_cnt + fail_cnt + skip_cnt + gated_cnt)

        compat_denom = total_cnt - skip_cnt - gated_cnt
        compat_rate = _to_float_or_none(lb.get("compat_pass_rate_pct"), min_val=0.0, max_val=100.0, digits=1)
        if compat_rate is None and compat_denom > 0:
            compat_rate = round(100.0 * pass_cnt / compat_denom, 1)
        full_rate = _to_float_or_none(lb.get("full_pass_rate_pct"), min_val=0.0, max_val=100.0, digits=1)
        if full_rate is None and total_cnt > 0:
            full_rate = round(100.0 * pass_cnt / total_cnt, 1)

        cert_info = cert_map.get(cn) if isinstance(cert_map, dict) else None
        cert_info = cert_info if isinstance(cert_info, dict) else {}
        cert_status = str(lb.get("certification") or cert_info.get("status") or "UNVERIFIED")
        if cert_status not in VALID_CERTIFICATIONS:
            cert_status = "UNVERIFIED"
        eligible = bool(lb.get("eligible_for_rank", cert_info.get("eligible_for_rank", cert_status != "DISQUALIFIED")))
        gate_blocked = bool(lb.get("gate_blocked", cert_info.get("gate_blocked", False)))

        # CoreMark 兜底提取
        cm2 = _to_float_or_none(lb.get("coremark_o2"), min_val=0.0, digits=4)
        if cm2 is None and "coremark_o2" in tmap:
            cm2 = _to_float_or_none(tmap["coremark_o2"].get("score"), min_val=0.0, digits=4)
        cm3 = _to_float_or_none(lb.get("coremark_o3"), min_val=0.0, digits=4)
        if cm3 is None and "coremark_o3" in tmap:
            cm3 = _to_float_or_none(tmap["coremark_o3"].get("score"), min_val=0.0, digits=4)

        # 公开 / 隐藏双维计分统计
        vis_sum = vis_summary_map.get(cn) if isinstance(vis_summary_map, dict) else None
        vis_sum = vis_sum if isinstance(vis_sum, dict) else {}
        pub_bucket = vis_sum.get("public") if isinstance(vis_sum.get("public"), dict) else {}
        hid_bucket = vis_sum.get("hidden") if isinstance(vis_sum.get("hidden"), dict) else {}

        pub_total = _to_int_or_none(lb.get("public_total_count"))
        if pub_total is None:
            pub_total = _to_int_or_none(pub_bucket.get("total"))
        if pub_total is None:
            pub_total = sum(1 for m in tmap.values() if m["visibility"] == "public")

        pub_pass = _to_int_or_none(lb.get("public_pass_count"))
        if pub_pass is None:
            pub_pass = _to_int_or_none(pub_bucket.get("pass"))
        if pub_pass is None:
            pub_pass = sum(1 for m in tmap.values() if m["visibility"] == "public" and m["status"] == ST_PASS)

        hid_total = _to_int_or_none(lb.get("hidden_total_count"))
        if hid_total is None:
            hid_total = _to_int_or_none(hid_bucket.get("total"))
        if hid_total is None:
            hid_total = sum(1 for m in tmap.values() if m["visibility"] == "hidden")

        hid_pass = _to_int_or_none(lb.get("hidden_pass_count"))
        if hid_pass is None:
            hid_pass = _to_int_or_none(hid_bucket.get("pass"))
        if hid_pass is None:
            hid_pass = sum(1 for m in tmap.values() if m["visibility"] == "hidden" and m["status"] == ST_PASS)

        core_has_hidden = bool(lb.get("has_hidden", vis_sum.get("has_hidden", hid_total > 0 or any_hidden_row)))
        if hid_total > 0:
            any_hidden_row = True

        # ISA / Cache / Provenance 元数据
        exts = lb.get("isa_extensions") or prof.get("extensions") or (ymeta.get("isa") or {}).get("extensions") or []
        xlen = _to_int_or_none(prof.get("xlen") or (ymeta.get("isa") or {}).get("xlen")) or 32
        std_cls = lb.get("standard_isa_class") or prof.get("standard_isa_class") or derive_standard_isa_class(xlen, exts)
        if std_cls not in STANDARD_ISA_CLASSES:
            std_cls = None

        role = str(lb.get("role") or ymeta.get("role") or "standard").strip()
        if role not in ("standard", "ablation"):
            role = "standard"

        has_cache_val = lb.get("has_cache")
        cache_label_val = lb.get("cache_label")
        if has_cache_val is None or not cache_label_val:
            hc, cl = _derive_cache_label(ymeta.get("microarch") if isinstance(ymeta, dict) else None)
            has_cache_val = hc if has_cache_val is None else bool(has_cache_val)
            cache_label_val = str(cache_label_val or cl)
        else:
            has_cache_val = bool(has_cache_val)
            cache_label_val = str(cache_label_val)

        probe = lb.get("isa_probe") or prof.get("isa_probe")
        probe_status = str(probe.get("status")) if isinstance(probe, dict) and probe.get("status") else None

        ymicro = ymeta.get("microarch") if isinstance(ymeta.get("microarch"), dict) else {}
        bus_proto = lb.get("bus_protocol") or prof.get("bus_protocol") or ymicro.get("bus_protocol")
        bus_proto = str(bus_proto) if bus_proto else None

        prov_anchor = _load_provenance_anchor(
            cn,
            embedded_profile=prof,
            provenance_dir=provenance_dir,
            source_dir=source_dir,
            core_yaml_meta=ymeta,
        )

        core_summaries.append({
            "core": cn,
            "display_name": str(lb.get("display_name") or ymeta.get("display_name") or cn),
            "role": role,
            "architecture": str(lb.get("architecture") or ymicro.get("architecture") or ""),
            "isa_base": str(lb.get("isa_base") or prof.get("isa_base") or ""),
            "isa_profile": str(lb.get("isa_profile") or prof.get("isa_profile") or ""),
            "isa_track": str(lb.get("isa_track") or prof.get("isa_track") or ""),
            "standard_isa_class": std_cls,
            "bus_protocol": bus_proto,
            "has_cache": has_cache_val,
            "cache_label": cache_label_val,
            "rank": _to_int_or_none(lb.get("rank"), min_val=1),
            "certification": cert_status,
            "eligible_for_rank": eligible,
            "gate_blocked": gate_blocked,
            "composite_score": _to_float_or_none(lb.get("composite_score"), min_val=0.0, digits=2),
            "perf_score": _to_float_or_none(lb.get("perf_score"), min_val=0.0, digits=2),
            "embench_perf_score": _to_float_or_none(lb.get("embench_perf_score"), min_val=0.0, digits=2),
            "compliance_score": _to_float_or_none(lb.get("compliance_score"), min_val=0.0, max_val=100.0, digits=2),
            "code_density_score": _to_float_or_none(lb.get("code_density_score"), min_val=0.0, digits=2),
            "cycle_ratio": _to_float_or_none(
                lb.get("cycle_ratio_all_common") if lb.get("cycle_ratio_all_common") is not None else gm_all_map.get(cn),
                exclusive_min=0.0,
                digits=4,
            ),
            "avg_cpi": _to_float_or_none(
                lb.get("avg_cpi") if lb.get("avg_cpi") is not None else avg_cpi_map.get(cn),
                exclusive_min=0.0,
                digits=3,
            ),
            "coremark_o2": cm2,
            "coremark_o3": cm3,
            "counts": {
                "pass": pass_cnt,
                "fail": fail_cnt,
                "skip": skip_cnt,
                "gated": gated_cnt,
                "total": total_cnt,
            },
            "compat_pass_rate_pct": compat_rate,
            "full_pass_rate_pct": full_rate,
            "visibility": {
                "has_hidden": core_has_hidden,
                "public_score": _to_float_or_none(lb.get("public_score"), min_val=0.0, digits=2),
                "public_perf_score": _to_float_or_none(lb.get("public_perf_score"), min_val=0.0, digits=2),
                "public_compliance_score": _to_float_or_none(
                    lb.get("public_compliance_score", pub_bucket.get("compat_pass_rate_pct")),
                    min_val=0.0,
                    max_val=100.0,
                    digits=2,
                ),
                "public_pass_count": pub_pass,
                "public_total_count": pub_total,
                "hidden_score": _to_float_or_none(lb.get("hidden_score"), min_val=0.0, digits=2) if core_has_hidden else None,
                "hidden_perf_score": _to_float_or_none(lb.get("hidden_perf_score"), min_val=0.0, digits=2) if core_has_hidden else None,
                "hidden_compliance_score": _to_float_or_none(
                    lb.get("hidden_compliance_score", hid_bucket.get("compat_pass_rate_pct")),
                    min_val=0.0,
                    max_val=100.0,
                    digits=2,
                ) if core_has_hidden else None,
                "hidden_pass_count": hid_pass if core_has_hidden else 0,
                "hidden_total_count": hid_total if core_has_hidden else 0,
            },
            "provenance": prov_anchor,
            "isa_probe_status": probe_status,
        })

    # 提取三类标准 ISA 分榜快照（RV32I / RV32IM / RV32IMC）
    sub_boards: dict[str, Any] = {}
    boards_obj = data.get("boards")
    if isinstance(boards_obj, dict):
        std_board = boards_obj.get("standard")
        raw_subs = std_board.get("sub_boards") if isinstance(std_board, dict) else None
        if isinstance(raw_subs, dict):
            for cls in STANDARD_ISA_CLASSES:
                sb = raw_subs.get(cls)
                if not isinstance(sb, dict):
                    continue
                sb_lb = []
                for e in sb.get("leaderboard") or []:
                    if not isinstance(e, dict) or not e.get("core"):
                        continue
                    c_st = str(e.get("certification") or "UNVERIFIED")
                    if c_st not in VALID_CERTIFICATIONS:
                        c_st = "UNVERIFIED"
                    sb_lb.append({
                        "core": str(e["core"]),
                        "rank": _to_int_or_none(e.get("rank"), min_val=1),
                        "composite_score": _to_float_or_none(e.get("composite_score"), min_val=0.0, digits=2),
                        "perf_score": _to_float_or_none(e.get("perf_score"), min_val=0.0, digits=2),
                        "compliance_score": _to_float_or_none(e.get("compliance_score"), min_val=0.0, max_val=100.0, digits=2),
                        "cycle_ratio": _to_float_or_none(e.get("cycle_ratio_all_common"), exclusive_min=0.0, digits=4),
                        "certification": c_st,
                    })
                sub_boards[cls] = {
                    "baseline": str(sb["baseline"]) if sb.get("baseline") else None,
                    "cores": [str(c) for c in (sb.get("cores") or [])],
                    "leaderboard": sb_lb,
                }

    tc = fc.get("toolchain") if isinstance(fc.get("toolchain"), dict) else {}
    suite_info = {
        "name": str(sp["name"]) if sp.get("name") else None,
        "display_name": str(sp["display_name"]) if sp.get("display_name") else None,
        "category": str(sp["category"]) if sp.get("category") else None,
        "selected_count": _to_int_or_none(sp.get("selected_count")) if sp.get("selected_count") is not None else len(row_names),
    }

    fairness = {
        "freq_mhz": _to_float_or_none(fc.get("freq_mhz"), exclusive_min=0.0) or 100,
        "timing_source": str(fc.get("timing_source") or "mmio_timer (TIMER_MTIME @ 0x00030000)"),
        "compiler_policy": str(fc.get("compiler_policy") or "uniform_O2"),
        "memory_map_consistent": fc.get("memory_map_consistent") if isinstance(fc.get("memory_map_consistent"), bool) else None,
        "total_programs": _to_int_or_none(fc.get("total_programs")) if fc.get("total_programs") is not None else len(row_names),
        "common_pass_count": _to_int_or_none(data.get("common_pass_count")) or 0,
        "perf_common_pass_count": _to_int_or_none(data.get("perf_common_pass_count")),
        "perf_total_count": _to_int_or_none(data.get("perf_total_count")),
        "perf_basis": str(data["perf_basis"]) if data.get("perf_basis") else None,
        "has_hidden": any_hidden_row,
        "benchmark_tier": _infer_snapshot_benchmark_tier(data, tests_by_core),
        "toolchain": {
            "gcc": str(tc.get("gcc") or ""),
            "verilator": str(tc.get("verilator") or ""),
            "ghdl": str(tc.get("ghdl") or ""),
        },
    }

    return {
        "mode": "compare",
        "baseline": baseline,
        "perf_baseline": perf_baseline,
        "suite": suite_info,
        "fairness": fairness,
        "cores": core_summaries,
        "sub_boards": sub_boards,
        "tests": tests_by_core,
        "row_names": row_names,
    }


def _normalize_single_snapshot(
    data: dict[str, Any],
    *,
    source_dir: Path | None,
    provenance_dir: Path | None,
) -> dict[str, Any]:
    cn = str(data.get("core") or "").strip()
    if not cn:
        raise ValueError("单核 results.json 缺少 core 字段")
    ymeta = _load_core_yaml_meta(cn)
    results = data.get("results") or []

    tmap: dict[str, dict[str, Any]] = {}
    row_names: set[str] = set()
    pass_cpis: list[float] = []
    any_hidden = bool((data.get("visibility_summary") or {}).get("has_hidden", False))

    alias_inputs_s: list[tuple[str, str, str]] = []
    for raw in results:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        rn = str(raw["name"])
        rs = str(raw.get("suite") or "custom")
        r_is_h = (
            str(raw.get("visibility") or "").strip().lower() == "hidden"
            or str(raw.get("rel_dir") or "").startswith("<hidden>")
        )
        alias_inputs_s.append((rn, rs, "hidden" if r_is_h else "public"))
    hidden_alias_s = _build_hidden_alias_map(alias_inputs_s)

    for raw in results:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        raw_tname = str(raw["name"])
        metric = _sanitize_test_metric(raw)
        tname = hidden_alias_s.get(raw_tname, raw_tname) if metric["visibility"] == "hidden" else raw_tname
        row_names.add(tname)
        tmap[tname] = metric
        if metric["visibility"] == "hidden":
            any_hidden = True
        if metric["status"] == ST_PASS and metric["cpi"] is not None and metric["cpi"] > 0:
            pass_cpis.append(metric["cpi"])

    pass_cnt = sum(1 for m in tmap.values() if m["status"] == ST_PASS)
    skip_cnt = sum(1 for m in tmap.values() if m["status"] == ST_SKIP)
    gated_cnt = sum(1 for m in tmap.values() if m["status"] == ST_SKIP_GATED)
    fail_cnt = sum(1 for m in tmap.values() if m["status"] in FAIL_STATES)
    total_cnt = len(tmap)
    compat_denom = total_cnt - skip_cnt - gated_cnt
    compat_rate = round(100.0 * pass_cnt / compat_denom, 1) if compat_denom > 0 else None
    full_rate = round(100.0 * pass_cnt / total_cnt, 1) if total_cnt > 0 else None

    cert_raw = data.get("certification") if isinstance(data.get("certification"), dict) else {}
    cert_status = str(cert_raw.get("status") or "UNVERIFIED")
    if cert_status not in VALID_CERTIFICATIONS:
        cert_status = "UNVERIFIED"
    eligible = bool(cert_raw.get("eligible_for_rank", cert_status != "DISQUALIFIED"))
    gate_blocked = bool(cert_raw.get("gate_blocked", False))

    compliance_score = _to_float_or_none(cert_raw.get("func_compat_rate_pct"), min_val=0.0, max_val=100.0, digits=2)
    if compliance_score is None:
        compliance_score = compat_rate

    avg_cpi = round(sum(pass_cpis) / len(pass_cpis), 3) if pass_cpis else None
    cm2 = _to_float_or_none((tmap.get("coremark_o2") or {}).get("score"), min_val=0.0, digits=4)
    cm3 = _to_float_or_none((tmap.get("coremark_o3") or {}).get("score"), min_val=0.0, digits=4)

    # 公开/隐藏统计
    vis_sum = data.get("visibility_summary") if isinstance(data.get("visibility_summary"), dict) else {}
    pub_b = vis_sum.get("public") if isinstance(vis_sum.get("public"), dict) else {}
    hid_b = vis_sum.get("hidden") if isinstance(vis_sum.get("hidden"), dict) else {}

    pub_items = [m for m in tmap.values() if m["visibility"] == "public"]
    hid_items = [m for m in tmap.values() if m["visibility"] == "hidden"]
    pub_total = _to_int_or_none(pub_b.get("total"))
    pub_total = len(pub_items) if pub_total is None else pub_total
    pub_pass = _to_int_or_none(pub_b.get("pass"))
    pub_pass = sum(1 for m in pub_items if m["status"] == ST_PASS) if pub_pass is None else pub_pass

    hid_total = _to_int_or_none(hid_b.get("total"))
    hid_total = len(hid_items) if hid_total is None else hid_total
    hid_pass = _to_int_or_none(hid_b.get("pass"))
    hid_pass = sum(1 for m in hid_items if m["status"] == ST_PASS) if hid_pass is None else hid_pass
    if hid_total > 0:
        any_hidden = True

    def _bucket_comp(items: list[dict[str, Any]]) -> float | None:
        f_items = [m for m in items if m["suite"] in FUNC_SUITES]
        target = f_items if f_items else items
        denom = sum(1 for m in target if m["status"] not in (ST_SKIP, ST_SKIP_GATED))
        if denom <= 0:
            return None
        return round(100.0 * sum(1 for m in target if m["status"] == ST_PASS) / denom, 2)

    pub_comp = _to_float_or_none(pub_b.get("compat_pass_rate_pct"), min_val=0.0, max_val=100.0, digits=2)
    if pub_comp is None:
        pub_comp = _bucket_comp(pub_items)
    hid_comp = _to_float_or_none(hid_b.get("compat_pass_rate_pct"), min_val=0.0, max_val=100.0, digits=2)
    if hid_comp is None and any_hidden:
        hid_comp = _bucket_comp(hid_items)

    exts = data.get("core_isa") or (ymeta.get("isa") or {}).get("extensions") or []
    xlen = _to_int_or_none(data.get("xlen") or (ymeta.get("isa") or {}).get("xlen")) or 32
    std_cls = derive_standard_isa_class(xlen, exts)

    role = str(ymeta.get("role") or "standard").strip()
    if role not in ("standard", "ablation"):
        role = "standard"

    ymicro = ymeta.get("microarch") if isinstance(ymeta.get("microarch"), dict) else {}
    has_cache, cache_label = _derive_cache_label(ymicro)
    bus_proto = ymicro.get("bus_protocol")
    bus_proto = str(bus_proto) if bus_proto else None

    probe = data.get("isa_probe")
    probe_status = str(probe.get("status")) if isinstance(probe, dict) and probe.get("status") else None

    prov_anchor = _load_provenance_anchor(
        cn,
        provenance_dir=provenance_dir,
        source_dir=source_dir,
        core_yaml_meta=ymeta,
    )

    core_summary = {
        "core": cn,
        "display_name": str(data.get("display_name") or ymeta.get("display_name") or cn),
        "role": role,
        "architecture": str(data.get("architecture") or ymicro.get("architecture") or ""),
        "isa_base": str(data.get("isa_base") or ""),
        "isa_profile": str(data.get("isa_profile") or ""),
        "isa_track": str(data.get("isa_track") or ""),
        "standard_isa_class": std_cls,
        "bus_protocol": bus_proto,
        "has_cache": has_cache,
        "cache_label": cache_label,
        "rank": None,
        "certification": cert_status,
        "eligible_for_rank": eligible,
        "gate_blocked": gate_blocked,
        "composite_score": None,
        "perf_score": None,
        "embench_perf_score": None,
        "compliance_score": compliance_score,
        "code_density_score": None,
        "cycle_ratio": None,
        "avg_cpi": avg_cpi,
        "coremark_o2": cm2,
        "coremark_o3": cm3,
        "counts": {
            "pass": pass_cnt,
            "fail": fail_cnt,
            "skip": skip_cnt,
            "gated": gated_cnt,
            "total": total_cnt,
        },
        "compat_pass_rate_pct": compat_rate,
        "full_pass_rate_pct": full_rate,
        "visibility": {
            "has_hidden": any_hidden,
            "public_score": None,
            "public_perf_score": None,
            "public_compliance_score": pub_comp,
            "public_pass_count": pub_pass,
            "public_total_count": pub_total,
            "hidden_score": None,
            "hidden_perf_score": None,
            "hidden_compliance_score": hid_comp if any_hidden else None,
            "hidden_pass_count": hid_pass if any_hidden else 0,
            "hidden_total_count": hid_total if any_hidden else 0,
        },
        "provenance": prov_anchor,
        "isa_probe_status": probe_status,
    }

    sp = data.get("suite_profile") if isinstance(data.get("suite_profile"), dict) else {}
    perf_items = [m for m in tmap.values() if m["suite"] in PERF_SUITES]
    perf_pass = sum(1 for m in perf_items if m["status"] == ST_PASS)

    suite_info = {
        "name": str(sp["name"]) if sp.get("name") else None,
        "display_name": str(sp["display_name"]) if sp.get("display_name") else None,
        "category": str(sp["category"]) if sp.get("category") else None,
        "selected_count": _to_int_or_none(sp.get("selected_count")) if sp.get("selected_count") is not None else total_cnt,
    }

    fairness = {
        "freq_mhz": 100,
        "timing_source": "mmio_timer (TIMER_MTIME @ 0x00030000)",
        "compiler_policy": "uniform_O2",
        "memory_map_consistent": True,
        "total_programs": total_cnt,
        "common_pass_count": pass_cnt,
        "perf_common_pass_count": perf_pass if perf_items else None,
        "perf_total_count": len(perf_items),
        "perf_basis": "single_core_run",
        "has_hidden": any_hidden,
        "benchmark_tier": _infer_snapshot_benchmark_tier(data, {cn: tmap}),
        "toolchain": {"gcc": "", "verilator": "", "ghdl": ""},
    }

    return {
        "mode": "single",
        "baseline": cn,
        "perf_baseline": None,
        "suite": suite_info,
        "fairness": fairness,
        "cores": [core_summary],
        "sub_boards": {},
        "tests": {cn: tmap},
        "row_names": row_names,
    }


def _generate_snapshot_id(
    recorded_at: str,
    repo_commit: str | None,
    source_sha256: str,
    existing_ids: set[str],
) -> str:
    compact_ts = recorded_at.replace("-", "").replace(":", "")
    commit_tag = (repo_commit[:8] if repo_commit else "nogit")
    base_id = f"snap_{compact_ts}_{commit_tag}_{source_sha256[:8]}"
    if base_id not in existing_ids:
        return base_id
    seq = 2
    while f"{base_id}_{seq}" in existing_ids:
        seq += 1
    return f"{base_id}_{seq}"


def build_snapshot_record(
    input_path: Path,
    *,
    prev_record_sha256: str | None = None,
    existing_ids: set[str] | None = None,
    snapshot_id: str | None = None,
    recorded_at: str | None = None,
    board: str | None = None,
    label: str | None = None,
    note: str = "",
    repo_dir: Path = REPO_ROOT,
    commit_override: str | None = None,
    branch_override: str | None = None,
    tag_override: str | None = None,
    dirty_override: bool | None = None,
    provenance_dir: Path | None = None,
    env: dict[str, str] | None = None,
    require_jsonschema: bool = False,
) -> dict[str, Any]:
    """从 runner.py 输出的 compare 或 single JSON 构造并签发一条通过 Schema 校验的不可变快照记录。"""
    if not input_path.is_file():
        raise FileNotFoundError(f"输入结果 JSON 不存在: {input_path}")

    raw_bytes = input_path.read_bytes()
    source_sha = sha256_bytes(raw_bytes)
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"输入文件顶层必须为 JSON 对象: {input_path}")

    mode = _detect_input_mode(data)
    if mode == "compare":
        norm = _normalize_compare_snapshot(data, source_dir=input_path.parent, provenance_dir=provenance_dir)
    else:
        norm = _normalize_single_snapshot(data, source_dir=input_path.parent, provenance_dir=provenance_dir)

    ts_utc = normalize_utc_timestamp(recorded_at)
    plat_ctx = collect_platform_git_context(
        repo_dir=repo_dir,
        commit_override=commit_override,
        branch_override=branch_override,
        tag_override=tag_override,
        dirty_override=dirty_override,
    )
    ci_ctx = collect_ci_context(env=env)
    eff_board = _infer_board(mode, data, norm["cores"], norm["suite"].get("name"), norm["row_names"], board)

    used_ids = existing_ids or set()
    if snapshot_id is not None:
        sid = snapshot_id.strip()
        if not SNAPSHOT_ID_RE.fullmatch(sid):
            raise ValueError(f"非法 snapshot_id: {snapshot_id!r}（需匹配 {SNAPSHOT_ID_RE.pattern}）")
        if sid in used_ids:
            raise ValueError(f"snapshot_id 已存在于历史账本中（禁止重复写入）: {sid}")
    else:
        sid = _generate_snapshot_id(ts_utc, plat_ctx.get("repo_commit"), source_sha, used_ids)

    if prev_record_sha256 is not None and not SHA256_RE.fullmatch(prev_record_sha256):
        raise ValueError(f"非法 prev_record_sha256: {prev_record_sha256!r}")

    clean_label = label.strip() if isinstance(label, str) and label.strip() else None
    clean_note = str(note or "").strip()[:512]
    src_gen_at = str(data["generated_at"]) if data.get("generated_at") else None

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": sid,
        "recorded_at": ts_utc,
        "source_generated_at": src_gen_at,
        "mode": mode,
        "board": eff_board,
        "label": clean_label,
        "note": clean_note,
        "source_file": safe_source_label(input_path),
        "source_sha256": source_sha,
        "baseline": norm["baseline"],
        "perf_baseline": norm["perf_baseline"],
        "suite": norm["suite"],
        "platform": plat_ctx,
        "ci_context": ci_ctx,
        "fairness": norm["fairness"],
        "cores": norm["cores"],
        "sub_boards": norm["sub_boards"],
        "tests": norm["tests"],
        "prev_record_sha256": prev_record_sha256,
    }
    record["record_sha256"] = compute_record_sha256(record)

    schema_errs = validate_snapshot_doc(record, require_jsonschema=require_jsonschema)
    if schema_errs:
        raise ValueError("生成的历史快照未通过 Schema 校验:\n  - " + "\n  - ".join(schema_errs[:10]))
    return record


# ---------------------------------------------------------------------------
# JSONL 读写、原子追加与哈希链验真
# ---------------------------------------------------------------------------

def read_history_lines(history_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """逐行读取 JSONL 账本，返回 (已解析记录列表, 解析错误列表[含 1-based 行号])。"""
    if not history_path.is_file():
        return [], []
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    text = history_path.read_text(encoding="utf-8")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            errors.append({"line": lineno, "error": "检测到空行（不可变 JSONL 禁止空白行）"})
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append({"line": lineno, "error": f"JSON 语法损坏: {exc}"})
            continue
        if not isinstance(obj, dict):
            errors.append({"line": lineno, "error": f"记录顶层非 JSON 对象: {type(obj).__name__}"})
            continue
        records.append(obj)
    return records, errors


def load_history(history_path: Path = DEFAULT_HISTORY_PATH) -> list[dict[str, Any]]:
    """读取 JSONL 历史账本全部记录；若文件不存在返回空列表，若 JSONL 损坏抛出 ValueError。"""
    records, parse_errs = read_history_lines(history_path)
    if parse_errs:
        detail = "; ".join(f"L{e['line']}: {e['error']}" for e in parse_errs[:5])
        raise ValueError(f"历史账本损坏 ({history_path}): {detail}")
    return records


def verify_history(
    history_path: Path = DEFAULT_HISTORY_PATH,
    *,
    strict: bool = False,
) -> tuple[bool, list[dict[str, Any]]]:
    """全链路验真历史账本：UTF-8/LF、JSONL 语法、Draft 2020-12 Schema、自摘要、哈希链、唯一 ID、防泄密与时间序。"""
    checks: list[dict[str, Any]] = []
    if not history_path.is_file():
        checks.append({"check": "file_exists", "status": "FAIL", "detail": f"历史账本不存在: {history_path}"})
        return False, checks

    raw_bytes = history_path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    has_crlf = b"\r\n" in raw_bytes
    if has_bom:
        checks.append({"check": "encoding_lf", "status": "FAIL", "detail": "文件含 UTF-8 BOM，请转为无 BOM UTF-8"})
    elif has_crlf:
        checks.append({
            "check": "encoding_lf",
            "status": "FAIL" if strict else "WARN",
            "detail": "检测到 CRLF 换行符（推荐统一 LF）",
        })
    else:
        checks.append({"check": "encoding_lf", "status": "PASS", "detail": f"UTF-8 无 BOM + LF ({len(raw_bytes):,} B)"})

    records, parse_errs = read_history_lines(history_path)
    if parse_errs:
        checks.append({
            "check": "jsonl_parse",
            "status": "FAIL",
            "detail": "; ".join(f"L{e['line']}: {e['error']}" for e in parse_errs[:5]),
        })
        return False, checks
    checks.append({"check": "jsonl_parse", "status": "PASS", "detail": f"共解析 {len(records)} 条 JSONL 快照记录"})

    if not records:
        checks.append({
            "check": "non_empty",
            "status": "FAIL" if strict else "WARN",
            "detail": "历史账本为空（0 条记录）",
        })
        ok = all(c["status"] != "FAIL" for c in checks)
        return ok, checks

    schema_failures: list[str] = []
    digest_failures: list[str] = []
    chain_failures: list[str] = []
    dup_ids: list[str] = []
    hygiene_failures: list[str] = []
    ts_inversions: list[str] = []

    seen_ids: set[str] = set()
    prev_sha: str | None = None
    prev_ts: str | None = None

    for idx, rec in enumerate(records):
        lineno = idx + 1
        sid = str(rec.get("snapshot_id") or f"<line-{lineno}>")

        # 1) Schema 校验
        serrs = validate_snapshot_doc(rec, require_jsonschema=strict)
        if serrs:
            schema_failures.append(f"L{lineno} ({sid}): {serrs[0]}")

        # 2) 自校验摘要
        expected_sha = compute_record_sha256(rec)
        actual_sha = rec.get("record_sha256")
        if actual_sha != expected_sha:
            digest_failures.append(
                f"L{lineno} ({sid}): record_sha256 不匹配 (got={str(actual_sha)[:12]}, exp={expected_sha[:12]})"
            )

        # 3) 哈希链连续性
        actual_prev = rec.get("prev_record_sha256")
        if idx == 0:
            if actual_prev is not None:
                chain_failures.append(f"L1 ({sid}): 创世首行 prev_record_sha256 必须为 null")
        else:
            if actual_prev != prev_sha:
                chain_failures.append(
                    f"L{lineno} ({sid}): 哈希链断裂 (prev={str(actual_prev)[:12]} != 上行 {str(prev_sha)[:12]})"
                )
        prev_sha = actual_sha if isinstance(actual_sha, str) else expected_sha

        # 4) snapshot_id 唯一性
        if sid in seen_ids:
            dup_ids.append(f"L{lineno}: 重复 snapshot_id={sid}")
        seen_ids.add(sid)

        # 5) 防作弊脱敏卫生检查（tests 内禁止出现白名单外字段）
        tests_obj = rec.get("tests")
        if isinstance(tests_obj, dict):
            for cn, tmap in tests_obj.items():
                if not isinstance(tmap, dict):
                    continue
                for tname, metric in tmap.items():
                    if isinstance(metric, dict):
                        extra = set(metric.keys()) - ALLOWED_TEST_METRIC_KEYS
                        if extra:
                            hygiene_failures.append(f"L{lineno} {cn}/{tname}: 含禁止落盘字段 {sorted(extra)}")

        # 6) 时间戳单调性检查
        cur_ts = rec.get("recorded_at")
        if isinstance(cur_ts, str) and isinstance(prev_ts, str) and cur_ts < prev_ts:
            ts_inversions.append(f"L{lineno} ({sid}): {cur_ts} < 上行 {prev_ts}")
        if isinstance(cur_ts, str):
            prev_ts = cur_ts

    schema_mode_note = "" if Draft202012Validator is not None else "（轻量结构兜底：当前环境未安装 jsonschema）"
    checks.append({
        "check": "schema_validation",
        "status": "FAIL" if schema_failures else "PASS",
        "detail": (
            "; ".join(schema_failures[:5])
            if schema_failures
            else f"全部 {len(records)} 条记录通过 history_snapshot.schema.json 校验{schema_mode_note}"
        ),
    })
    checks.append({
        "check": "record_self_digest",
        "status": "FAIL" if digest_failures else "PASS",
        "detail": "; ".join(digest_failures[:5]) if digest_failures else f"全部 {len(records)} 条记录自校验 SHA-256 完好",
    })
    checks.append({
        "check": "hash_chain_continuity",
        "status": "FAIL" if chain_failures else "PASS",
        "detail": "; ".join(chain_failures[:5]) if chain_failures else f"创世到末尾 {len(records)} 节不可变哈希链完全连续",
    })
    checks.append({
        "check": "unique_snapshot_ids",
        "status": "FAIL" if dup_ids else "PASS",
        "detail": "; ".join(dup_ids[:5]) if dup_ids else f"{len(seen_ids)} 个 snapshot_id 全局唯一",
    })
    checks.append({
        "check": "anti_cheat_redaction_hygiene",
        "status": "FAIL" if hygiene_failures else "PASS",
        "detail": "; ".join(hygiene_failures[:5]) if hygiene_failures else "全部测试条目严格符合脱敏白名单（零日志/原因/路径外泄）",
    })
    checks.append({
        "check": "timestamp_monotonicity",
        "status": ("FAIL" if strict else "WARN") if ts_inversions else "PASS",
        "detail": "; ".join(ts_inversions[:5]) if ts_inversions else "所有快照 recorded_at UTC 时间戳单调不减",
    })

    ok = all(c["status"] != "FAIL" for c in checks)
    return ok, checks


_HISTORY_PROCESS_LOCK = threading.Lock()


@contextlib.contextmanager
def _history_exclusive_lock(history_path: Path):
    """获取跨线程 + 跨进程排他文件锁，防止并发调用 record_snapshot 时出现覆盖丢记录竞态。"""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = history_path.with_name(f".{history_path.name}.lock")
    with _HISTORY_PROCESS_LOCK:
        with lock_path.open("a+b") as lf:
            if os.name == "nt":
                import msvcrt  # noqa: PLC0415

                lf.seek(0, os.SEEK_END)
                if lf.tell() == 0:
                    lf.write(b"\0")
                    lf.flush()
                lf.seek(0)
                deadline = time.monotonic() + 15.0
                locked = False
                while True:
                    try:
                        msvcrt.locking(lf.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"获取历史账本文件锁超时: {lock_path}") from None
                        time.sleep(0.02)
                try:
                    yield
                finally:
                    if locked:
                        lf.seek(0)
                        with contextlib.suppress(OSError):
                            msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl  # noqa: PLC0415

                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def record_snapshot(
    input_path: Path,
    history_path: Path = DEFAULT_HISTORY_PATH,
    *,
    snapshot_id: str | None = None,
    recorded_at: str | None = None,
    board: str | None = None,
    label: str | None = None,
    note: str = "",
    skip_if_unchanged: bool = False,
    repo_dir: Path = REPO_ROOT,
    commit_override: str | None = None,
    branch_override: str | None = None,
    tag_override: str | None = None,
    dirty_override: bool | None = None,
    provenance_dir: Path | None = None,
    env: dict[str, str] | None = None,
    require_jsonschema: bool = False,
) -> tuple[dict[str, Any], bool]:
    """向不可变 JSONL 历史账本原子追加一条新快照；返回 (record, appended)。

    安全策略：
      - 若历史账本已存在，先校验其哈希链与自校验摘要无损，拒绝在已被篡改/损坏的账本上继续追加；
      - 若 skip_if_unchanged=True 且最新同维度（mode/board/suite/cores）快照内容指纹完全一致，
        直接返回 (该旧快照, False) 不做冗余追加；
      - 采用「保留原字节 + 追加单行规范 JSON + 同目录临时文件 os.replace」保证原子写入且历史字节零变动。
    """
    with _history_exclusive_lock(history_path):
        existing_records: list[dict[str, Any]] = []
        existing_bytes = b""
        if history_path.is_file():
            ok, checks = verify_history(history_path, strict=False)
            if not ok:
                failed = [f"{c['check']}: {c['detail']}" for c in checks if c["status"] == "FAIL"]
                raise ValueError("历史账本验真未通过，拒绝追加写入:\n  - " + "\n  - ".join(failed))
            existing_records = load_history(history_path)
            existing_bytes = history_path.read_bytes()

        existing_ids = {str(r["snapshot_id"]) for r in existing_records}
        prev_sha = existing_records[-1]["record_sha256"] if existing_records else None

        new_rec = build_snapshot_record(
            input_path=input_path,
            prev_record_sha256=prev_sha,
            existing_ids=existing_ids,
            snapshot_id=snapshot_id,
            recorded_at=recorded_at,
            board=board,
            label=label,
            note=note,
            repo_dir=repo_dir,
            commit_override=commit_override,
            branch_override=branch_override,
            tag_override=tag_override,
            dirty_override=dirty_override,
            provenance_dir=provenance_dir,
            env=env,
            require_jsonschema=require_jsonschema,
        )

        if skip_if_unchanged and existing_records:
            new_fp = compute_snapshot_content_fingerprint(new_rec)
            new_scope = (
                new_rec["mode"],
                new_rec["board"],
                (new_rec.get("suite") or {}).get("name"),
                tuple(sorted(c["core"] for c in new_rec.get("cores") or [])),
            )
            for prev_rec in reversed(existing_records):
                prev_scope = (
                    prev_rec["mode"],
                    prev_rec["board"],
                    (prev_rec.get("suite") or {}).get("name"),
                    tuple(sorted(c["core"] for c in prev_rec.get("cores") or [])),
                )
                if prev_scope == new_scope:
                    if compute_snapshot_content_fingerprint(prev_rec) == new_fp:
                        return prev_rec, False
                    break

        line_bytes = (canonical_json_line(new_rec) + "\n").encode("utf-8")
        history_path.parent.mkdir(parents=True, exist_ok=True)
        if existing_bytes and not existing_bytes.endswith(b"\n"):
            existing_bytes += b"\n"

        tmp_path = history_path.with_name(f".{history_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
        try:
            tmp_path.write_bytes(existing_bytes + line_bytes)
            os.replace(tmp_path, history_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return new_rec, True


# ---------------------------------------------------------------------------
# 过滤、趋势聚合与快照定位
# ---------------------------------------------------------------------------

def filter_snapshots(
    records: list[dict[str, Any]],
    *,
    board: str | None = None,
    suite: str | None = None,
    mode: str | None = None,
    core_filter: list[str] | None = None,
    last: int | None = None,
) -> list[dict[str, Any]]:
    """按榜单/测试集/模式/核心筛选快照列表，并可选截取最近 N 条。"""
    wanted_cores = set(core_filter) if core_filter else None
    out: list[dict[str, Any]] = []
    for rec in records:
        if board and rec.get("board") != board:
            continue
        if mode and rec.get("mode") != mode:
            continue
        if suite and (rec.get("suite") or {}).get("name") != suite:
            continue
        if wanted_cores:
            rec_cores = {c["core"] for c in (rec.get("cores") or [])}
            if not (rec_cores & wanted_cores):
                continue
        out.append(rec)
    if last is not None and last > 0:
        out = out[-last:]
    return out


def _core_metric_value(core_entry: dict[str, Any], metric: str) -> float | int | None:
    if metric in ("public_score", "hidden_score"):
        return (core_entry.get("visibility") or {}).get(metric)
    if metric in ("pass_count", "fail_count"):
        key = "pass" if metric == "pass_count" else "fail"
        return (core_entry.get("counts") or {}).get(key)
    return core_entry.get(metric)


def extract_trends(
    records: list[dict[str, Any]],
    *,
    core_filter: list[str] | None = None,
    board: str | None = None,
    suite: str | None = None,
    isa_class: str | None = None,
    certified_only: bool = False,
    last: int | None = None,
) -> dict[str, Any]:
    """按核提取跨提交演进时序数据（支持直接喂给终端表格、Markdown 或 report.py 折线图）。"""
    filtered = filter_snapshots(records, board=board, suite=suite, core_filter=core_filter, last=last)
    wanted_cores = set(core_filter) if core_filter else None

    series_by_core: dict[str, list[dict[str, Any]]] = {}
    core_meta_map: dict[str, dict[str, Any]] = {}

    for rec in filtered:
        plat = rec.get("platform") or {}
        ci = rec.get("ci_context") or {}
        suite_name = (rec.get("suite") or {}).get("name")
        commit_full = plat.get("repo_commit")
        commit_short = commit_full[:8] if isinstance(commit_full, str) else None

        for c in rec.get("cores") or []:
            cn = c["core"]
            if wanted_cores and cn not in wanted_cores:
                continue
            if isa_class and c.get("standard_isa_class") != isa_class:
                continue
            if certified_only and c.get("certification") != "CERTIFIED":
                continue

            core_meta_map[cn] = {
                "core": cn,
                "display_name": c.get("display_name") or cn,
                "role": c.get("role") or "standard",
                "standard_isa_class": c.get("standard_isa_class"),
                "isa_profile": c.get("isa_profile") or "",
            }
            vis = c.get("visibility") or {}
            cnts = c.get("counts") or {}
            prov = c.get("provenance") or {}
            up_commit = prov.get("upstream_commit")

            series_by_core.setdefault(cn, []).append({
                "snapshot_id": rec["snapshot_id"],
                "recorded_at": rec["recorded_at"],
                "label": rec.get("label"),
                "mode": rec.get("mode"),
                "board": rec.get("board"),
                "suite": suite_name,
                "baseline": rec.get("baseline"),
                "platform_commit": commit_full,
                "platform_commit_short": commit_short,
                "platform_branch": plat.get("repo_branch"),
                "upstream_commit": up_commit,
                "upstream_commit_short": up_commit[:8] if isinstance(up_commit, str) else None,
                "ci_run_id": ci.get("run_id"),
                "ci_run_url": ci.get("run_url"),
                "rank": c.get("rank"),
                "certification": c.get("certification"),
                "composite_score": c.get("composite_score"),
                "perf_score": c.get("perf_score"),
                "compliance_score": c.get("compliance_score"),
                "code_density_score": c.get("code_density_score"),
                "public_score": vis.get("public_score"),
                "hidden_score": vis.get("hidden_score"),
                "avg_cpi": c.get("avg_cpi"),
                "cycle_ratio": c.get("cycle_ratio"),
                "coremark_o2": c.get("coremark_o2"),
                "coremark_o3": c.get("coremark_o3"),
                "compat_pass_rate_pct": c.get("compat_pass_rate_pct"),
                "pass_count": cnts.get("pass"),
                "fail_count": cnts.get("fail"),
                "total_count": cnts.get("total"),
            })

    summary_by_core: dict[str, dict[str, Any]] = {}
    for cn, pts in series_by_core.items():
        metric_stats: dict[str, dict[str, Any]] = {}
        for mdef in TREND_METRICS:
            mk = mdef["key"]
            vals = [p[mk] for p in pts if p.get(mk) is not None]
            if not vals:
                continue
            first_v, last_v = vals[0], vals[-1]
            delta = round(last_v - first_v, 4)
            metric_stats[mk] = {
                "count": len(vals),
                "first": first_v,
                "latest": last_v,
                "delta": delta,
                "min": min(vals),
                "max": max(vals),
            }
        summary_by_core[cn] = {
            **core_meta_map[cn],
            "point_count": len(pts),
            "first_recorded_at": pts[0]["recorded_at"],
            "latest_recorded_at": pts[-1]["recorded_at"],
            "metrics": metric_stats,
        }

    return {
        "snapshot_count": len(filtered),
        "cores": sorted(series_by_core.keys()),
        "core_meta": core_meta_map,
        "series_by_core": series_by_core,
        "summary_by_core": summary_by_core,
    }


def resolve_snapshot(records: list[dict[str, Any]], selector: str) -> dict[str, Any]:
    """将版本选择器解析为唯一快照记录。

    支持选择器（按优先级匹配）：
      1. 关键字: latest / HEAD -> 末尾；prev / HEAD~1 -> 倒数第二；HEAD~N -> 倒数第 N+1
      2. 整数下标: 0, 1, -1, -2...
      3. 精确 snapshot_id
      4. 精确 label（若唯一）
      5. 唯一 snapshot_id 前缀
      6. 平台仓 repo_commit 前缀（>=4 位十六进制；若命中同一提交的多条快照取最新一条，若命中多个不同提交则报错防歧义）
    """
    if not records:
        raise ValueError("历史账本为空，无法解析快照选择器")

    if not isinstance(selector, str):
        raise ValueError(f"无效的快照选择器类型: {type(selector).__name__}")
    sel = selector.strip()
    if not sel or len(sel) > 128 or any(ord(ch) < 32 for ch in sel):
        raise ValueError("快照选择器为空、超长 (>128) 或包含控制字符")
    low = sel.lower()
    if low in ("latest", "head"):
        return records[-1]
    if low == "prev":
        if len(records) < 2:
            raise ValueError("历史账本不足 2 条记录，无法解析 'prev'")
        return records[-2]

    m_ht = HEAD_TILDE_RE.fullmatch(sel)
    if m_ht:
        offset = int(m_ht.group(1))
        idx = len(records) - 1 - offset
        if idx < 0 or idx >= len(records):
            raise ValueError(f"选择器 {selector!r} 越界（共 {len(records)} 条记录）")
        return records[idx]

    if INT_INDEX_RE.fullmatch(sel):
        # 4+ 位纯数字可能是全数字 Git Commit 前缀（如 33333333），优先尝试 Commit 前缀匹配后再按整数下标解析
        idx = int(sel)
        if len(sel) < 4 or sel.startswith("-"):
            if idx < -len(records) or idx >= len(records):
                raise ValueError(f"下标选择器 {selector!r} 越界（共 {len(records)} 条记录）")
            return records[idx]

    # 精确 snapshot_id
    for rec in records:
        if rec.get("snapshot_id") == sel:
            return rec

    # 精确 label
    label_hits = [rec for rec in records if rec.get("label") == sel]
    if len(label_hits) == 1:
        return label_hits[0]
    if len(label_hits) > 1:
        ids = ", ".join(r["snapshot_id"] for r in label_hits)
        raise ValueError(f"标签选择器 {selector!r} 命中多条快照，请改用精确 snapshot_id: {ids}")

    # snapshot_id 唯一前缀
    prefix_hits = [rec for rec in records if str(rec.get("snapshot_id") or "").startswith(sel)]
    if len(prefix_hits) == 1:
        return prefix_hits[0]
    if len(prefix_hits) > 1:
        ids = ", ".join(r["snapshot_id"] for r in prefix_hits[:5])
        raise ValueError(f"snapshot_id 前缀 {selector!r} 不唯一（命中 {len(prefix_hits)} 条: {ids}）")

    # 平台 commit SHA 前缀（>=4 位十六进制）
    if len(sel) >= 4 and all(ch in "0123456789abcdefABCDEF" for ch in sel):
        needle = sel.lower()
        commit_hits = [
            rec for rec in records
            if isinstance((rec.get("platform") or {}).get("repo_commit"), str)
            and rec["platform"]["repo_commit"].lower().startswith(needle)
        ]
        if commit_hits:
            distinct_commits = {r["platform"]["repo_commit"].lower() for r in commit_hits}
            if len(distinct_commits) > 1:
                raise ValueError(
                    f"Commit 前缀 {selector!r} 命中多个不同提交 ({', '.join(sorted(c[:10] for c in distinct_commits))})，请提供更长前缀"
                )
            return commit_hits[-1]

    # 回退到非负大整数下标（>=4 位纯数字但未命中任何 Commit）
    if INT_INDEX_RE.fullmatch(sel):
        idx = int(sel)
        if idx < -len(records) or idx >= len(records):
            raise ValueError(f"下标选择器 {selector!r} 越界（共 {len(records)} 条记录）")
        return records[idx]

    raise ValueError(f"未在历史账本中找到匹配选择器 {selector!r} 的快照")


# ---------------------------------------------------------------------------
# 任意双版本回归 Diff 引擎
# ---------------------------------------------------------------------------

def _metric_delta(a: float | int | None, b: float | int | None, *, digits: int = 3, with_pct: bool = False) -> dict[str, Any]:
    delta = round(b - a, digits) if (a is not None and b is not None) else None
    out: dict[str, Any] = {"base": a, "target": b, "delta": delta}
    if with_pct:
        pct = round(100.0 * (b - a) / a, 2) if (a is not None and b is not None and a != 0) else None
        out["pct"] = pct
    return out


def _snapshot_meta_brief(rec: dict[str, Any]) -> dict[str, Any]:
    plat = rec.get("platform") or {}
    commit = plat.get("repo_commit")
    return {
        "snapshot_id": rec["snapshot_id"],
        "recorded_at": rec["recorded_at"],
        "label": rec.get("label"),
        "mode": rec.get("mode"),
        "board": rec.get("board"),
        "suite_name": (rec.get("suite") or {}).get("name"),
        "baseline": rec.get("baseline"),
        "platform_commit": commit,
        "platform_commit_short": commit[:8] if isinstance(commit, str) else None,
        "platform_branch": plat.get("repo_branch"),
        "has_hidden": bool((rec.get("fairness") or {}).get("has_hidden", False)),
    }


def diff_snapshots(
    base_rec: dict[str, Any],
    target_rec: dict[str, Any],
    *,
    core_filter: list[str] | None = None,
    cycle_threshold_pct: float = DEFAULT_CYCLE_THRESHOLD_PCT,
    perf_fail_threshold_pct: float | None = None,
) -> dict[str, Any]:
    """对任意两条历史快照执行双版本回归分析（核级汇总 + 逐程序状态/周期/代码体积 Diff）。"""
    if cycle_threshold_pct < 0:
        raise ValueError("cycle_threshold_pct 不能为负数")

    base_meta = _snapshot_meta_brief(base_rec)
    target_meta = _snapshot_meta_brief(target_rec)

    comp_warnings: list[str] = []
    if base_meta["mode"] != target_meta["mode"]:
        comp_warnings.append(f"快照模式不同: {base_meta['mode']} vs {target_meta['mode']}")
    if base_meta["board"] != target_meta["board"]:
        comp_warnings.append(f"榜单类型不同: {base_meta['board']} vs {target_meta['board']}")
    if base_meta["suite_name"] != target_meta["suite_name"]:
        comp_warnings.append(f"测试组合不同: {base_meta['suite_name'] or '-'} vs {target_meta['suite_name'] or '-'}")
    if base_meta["mode"] == "compare" and target_meta["mode"] == "compare" and base_meta["baseline"] != target_meta["baseline"]:
        comp_warnings.append(f"对比基线核不同: {base_meta['baseline']} vs {target_meta['baseline']}（相对得分不可直接横比）")
    base_tier = str((base_rec.get("fairness") or {}).get("benchmark_tier") or "shortened_sim")
    target_tier = str((target_rec.get("fairness") or {}).get("benchmark_tier") or "shortened_sim")
    if base_tier != target_tier or base_tier == "mixed" or target_tier == "mixed":
        comp_warnings.append(
            f"评测档位不一致或混排: {base_tier} vs {target_tier}（缩短仿真估算 shortened_sim 与正式硬件全量 formal_hardware 不可直接横比）"
        )

    base_cores_map = {c["core"]: c for c in (base_rec.get("cores") or [])}
    target_cores_map = {c["core"]: c for c in (target_rec.get("cores") or [])}

    wanted = set(core_filter) if core_filter else None
    base_names = [cn for cn in base_cores_map if wanted is None or cn in wanted]
    target_names = [cn for cn in target_cores_map if wanted is None or cn in wanted]

    cores_common = [cn for cn in target_names if cn in base_cores_map]
    cores_added = [cn for cn in target_names if cn not in base_cores_map]
    cores_removed = [cn for cn in base_names if cn not in target_cores_map]

    core_diffs: list[dict[str, Any]] = []
    cert_regressions_total = 0
    cert_recoveries_total = 0

    for cn in [*cores_common, *cores_added, *cores_removed]:
        ca = base_cores_map.get(cn)
        cb = target_cores_map.get(cn)
        presence = "common" if (ca and cb) else ("added" if cb else "removed")
        cert_a = ca.get("certification") if ca else None
        cert_b = cb.get("certification") if cb else None
        cert_regressed = (cert_a == "CERTIFIED" and cert_b == "DISQUALIFIED")
        cert_recovered = (cert_a == "DISQUALIFIED" and cert_b == "CERTIFIED")
        if cert_regressed:
            cert_regressions_total += 1
        if cert_recovered:
            cert_recoveries_total += 1

        rank_a = ca.get("rank") if ca else None
        rank_b = cb.get("rank") if cb else None
        rank_delta = (rank_b - rank_a) if (rank_a is not None and rank_b is not None) else None

        va = (ca.get("visibility") or {}) if ca else {}
        vb = (cb.get("visibility") or {}) if cb else {}
        cnt_a = (ca.get("counts") or {}) if ca else {}
        cnt_b = (cb.get("counts") or {}) if cb else {}
        prov_a = (ca.get("provenance") or {}) if ca else {}
        prov_b = (cb.get("provenance") or {}) if cb else {}

        up_a = prov_a.get("upstream_commit")
        up_b = prov_b.get("upstream_commit")
        rtl_a = prov_a.get("rtl_tree_sha256")
        rtl_b = prov_b.get("rtl_tree_sha256")

        core_diffs.append({
            "core": cn,
            "display_name": (cb or ca or {}).get("display_name") or cn,
            "presence": presence,
            "rank_base": rank_a,
            "rank_target": rank_b,
            "rank_delta": rank_delta,
            "certification_base": cert_a,
            "certification_target": cert_b,
            "certification_changed": bool(presence == "common" and cert_a != cert_b),
            "certification_regressed": cert_regressed,
            "certification_recovered": cert_recovered,
            "composite_score": _metric_delta(ca.get("composite_score") if ca else None, cb.get("composite_score") if cb else None, digits=2),
            "perf_score": _metric_delta(ca.get("perf_score") if ca else None, cb.get("perf_score") if cb else None, digits=2),
            "compliance_score": _metric_delta(ca.get("compliance_score") if ca else None, cb.get("compliance_score") if cb else None, digits=2),
            "code_density_score": _metric_delta(ca.get("code_density_score") if ca else None, cb.get("code_density_score") if cb else None, digits=2),
            "public_score": _metric_delta(va.get("public_score"), vb.get("public_score"), digits=2),
            "hidden_score": _metric_delta(va.get("hidden_score"), vb.get("hidden_score"), digits=2),
            "avg_cpi": _metric_delta(ca.get("avg_cpi") if ca else None, cb.get("avg_cpi") if cb else None, digits=3, with_pct=True),
            "cycle_ratio": _metric_delta(ca.get("cycle_ratio") if ca else None, cb.get("cycle_ratio") if cb else None, digits=4, with_pct=True),
            "coremark_o2": _metric_delta(ca.get("coremark_o2") if ca else None, cb.get("coremark_o2") if cb else None, digits=4, with_pct=True),
            "coremark_o3": _metric_delta(ca.get("coremark_o3") if ca else None, cb.get("coremark_o3") if cb else None, digits=4, with_pct=True),
            "pass_count": _metric_delta(cnt_a.get("pass"), cnt_b.get("pass"), digits=0),
            "fail_count": _metric_delta(cnt_a.get("fail"), cnt_b.get("fail"), digits=0),
            "upstream_commit_base": up_a,
            "upstream_commit_target": up_b,
            "upstream_commit_changed": bool(up_a and up_b and up_a != up_b),
            "rtl_tree_sha256_base": rtl_a,
            "rtl_tree_sha256_target": rtl_b,
            "rtl_tree_changed": bool(rtl_a and rtl_b and rtl_a != rtl_b),
        })

    # 逐程序回归 Diff
    base_tests_all = base_rec.get("tests") or {}
    target_tests_all = target_rec.get("tests") or {}
    test_diffs_by_core: dict[str, dict[str, Any]] = {}

    status_reg_total = 0
    status_fix_total = 0
    status_other_total = 0
    perf_reg_total = 0
    perf_imp_total = 0
    perf_fail_breach = False
    added_tests_total = 0
    removed_tests_total = 0

    for cn in cores_common:
        ta_map = base_tests_all.get(cn) if isinstance(base_tests_all.get(cn), dict) else {}
        tb_map = target_tests_all.get(cn) if isinstance(target_tests_all.get(cn), dict) else {}
        all_t = sorted(set(ta_map.keys()) | set(tb_map.keys()))

        status_regressions: list[dict[str, Any]] = []
        status_fixes: list[dict[str, Any]] = []
        status_other_changes: list[dict[str, Any]] = []
        perf_regressions: list[dict[str, Any]] = []
        perf_improvements: list[dict[str, Any]] = []
        code_size_changes: list[dict[str, Any]] = []
        added_tests: list[dict[str, Any]] = []
        removed_tests: list[dict[str, Any]] = []
        common_cycle_ratios: list[float] = []
        compared_count = 0

        for tname in all_t:
            ma = ta_map.get(tname)
            mb = tb_map.get(tname)
            if ma is None and mb is not None:
                added_tests.append({
                    "test": tname,
                    "suite": mb.get("suite"),
                    "visibility": mb.get("visibility", "public"),
                    "status": mb.get("status"),
                    "cycles": mb.get("cycles"),
                })
                continue
            if mb is None and ma is not None:
                removed_tests.append({
                    "test": tname,
                    "suite": ma.get("suite"),
                    "visibility": ma.get("visibility", "public"),
                    "status": ma.get("status"),
                    "cycles": ma.get("cycles"),
                })
                continue
            assert ma is not None and mb is not None
            compared_count += 1
            st_a = ma.get("status")
            st_b = mb.get("status")
            vis = "hidden" if (ma.get("visibility") == "hidden" or mb.get("visibility") == "hidden") else "public"
            suite_k = mb.get("suite") or ma.get("suite")
            t_tier_a = str(ma.get("benchmark_tier") or "shortened_sim")
            t_tier_b = str(mb.get("benchmark_tier") or "shortened_sim")
            if t_tier_a != t_tier_b:
                warn_msg = f"程序 {cn}/{tname} 评测档位变更: {t_tier_a} -> {t_tier_b}（跨档周期不可直接横比）"
                if warn_msg not in comp_warnings:
                    comp_warnings.append(warn_msg)

            if st_a != st_b:
                ev = {
                    "test": tname,
                    "suite": suite_k,
                    "visibility": vis,
                    "status_base": st_a,
                    "status_target": st_b,
                    "cycles_base": ma.get("cycles"),
                    "cycles_target": mb.get("cycles"),
                }
                if st_a == ST_PASS and st_b in FAIL_STATES:
                    status_regressions.append(ev)
                elif st_a in FAIL_STATES and st_b == ST_PASS:
                    status_fixes.append(ev)
                else:
                    status_other_changes.append(ev)

            # 周期性能 Diff（仅当两版均为 PASS 且周期 > 0）
            ca_cyc = ma.get("cycles")
            cb_cyc = mb.get("cycles")
            if st_a == ST_PASS and st_b == ST_PASS and ca_cyc and cb_cyc and ca_cyc > 0 and cb_cyc > 0:
                common_cycle_ratios.append(cb_cyc / ca_cyc)
                cyc_delta = cb_cyc - ca_cyc
                cyc_pct = round(100.0 * cyc_delta / ca_cyc, 2)
                cpi_a, cpi_b = ma.get("cpi"), mb.get("cpi")
                cpi_delta = round(cpi_b - cpi_a, 3) if (cpi_a is not None and cpi_b is not None) else None
                txt_a, txt_b = ma.get("text_bytes"), mb.get("text_bytes")
                txt_delta = (txt_b - txt_a) if (txt_a is not None and txt_b is not None) else None

                p_ev = {
                    "test": tname,
                    "suite": suite_k,
                    "visibility": vis,
                    "cycles_base": ca_cyc,
                    "cycles_target": cb_cyc,
                    "cycle_delta": cyc_delta,
                    "cycle_pct": cyc_pct,
                    "cpi_base": cpi_a,
                    "cpi_target": cpi_b,
                    "cpi_delta": cpi_delta,
                    "text_bytes_base": txt_a,
                    "text_bytes_target": txt_b,
                    "text_bytes_delta": txt_delta,
                }
                if cyc_pct >= cycle_threshold_pct and cyc_delta > 0:
                    perf_regressions.append(p_ev)
                elif cyc_pct <= -cycle_threshold_pct and cyc_delta < 0:
                    perf_improvements.append(p_ev)
                if perf_fail_threshold_pct is not None and cyc_pct >= perf_fail_threshold_pct and cyc_delta > 0:
                    perf_fail_breach = True

            # 代码体积变化（.text）
            txt_a, txt_b = ma.get("text_bytes"), mb.get("text_bytes")
            if txt_a and txt_b and txt_a != txt_b:
                code_size_changes.append({
                    "test": tname,
                    "suite": suite_k,
                    "visibility": vis,
                    "text_bytes_base": txt_a,
                    "text_bytes_target": txt_b,
                    "text_bytes_delta": txt_b - txt_a,
                    "text_bytes_pct": round(100.0 * (txt_b - txt_a) / txt_a, 2),
                })

        perf_regressions.sort(key=lambda x: (-x["cycle_pct"], -x["cycle_delta"], x["test"]))
        perf_improvements.sort(key=lambda x: (x["cycle_pct"], x["cycle_delta"], x["test"]))
        code_size_changes.sort(key=lambda x: (-abs(x["text_bytes_pct"]), x["test"]))

        gm_ratio = _geomean(common_cycle_ratios)
        test_diffs_by_core[cn] = {
            "summary": {
                "total_compared": compared_count,
                "common_pass_cycles_count": len(common_cycle_ratios),
                "geomean_cycle_ratio_target_over_base": round(gm_ratio, 4) if gm_ratio is not None else None,
                "status_regressions_count": len(status_regressions),
                "status_fixes_count": len(status_fixes),
                "status_other_changes_count": len(status_other_changes),
                "perf_regressions_count": len(perf_regressions),
                "perf_improvements_count": len(perf_improvements),
                "code_size_changes_count": len(code_size_changes),
                "added_tests_count": len(added_tests),
                "removed_tests_count": len(removed_tests),
            },
            "status_regressions": status_regressions,
            "status_fixes": status_fixes,
            "status_other_changes": status_other_changes,
            "perf_regressions": perf_regressions,
            "perf_improvements": perf_improvements,
            "code_size_changes": code_size_changes,
            "added_tests": added_tests,
            "removed_tests": removed_tests,
        }

        status_reg_total += len(status_regressions)
        status_fix_total += len(status_fixes)
        status_other_total += len(status_other_changes)
        perf_reg_total += len(perf_regressions)
        perf_imp_total += len(perf_improvements)
        added_tests_total += len(added_tests)
        removed_tests_total += len(removed_tests)

    # 综合判定
    has_hard_regression = status_reg_total > 0 or cert_regressions_total > 0 or perf_fail_breach
    has_improvement = status_fix_total > 0 or cert_recoveries_total > 0 or perf_imp_total > 0
    if has_hard_regression or (perf_reg_total > 0 and not has_improvement):
        verdict = "REGRESSION"
    elif perf_reg_total > 0 and has_improvement:
        verdict = "MIXED"
    elif has_improvement:
        verdict = "IMPROVED"
    elif cores_added or cores_removed or added_tests_total or removed_tests_total or status_other_total:
        verdict = "CHANGED"
    else:
        verdict = "UNCHANGED"

    return {
        "base": base_meta,
        "target": target_meta,
        "comparability": {
            "comparable": len(comp_warnings) == 0,
            "warnings": comp_warnings,
        },
        "cycle_threshold_pct": cycle_threshold_pct,
        "perf_fail_threshold_pct": perf_fail_threshold_pct,
        "cores_common": cores_common,
        "cores_added": cores_added,
        "cores_removed": cores_removed,
        "core_diffs": core_diffs,
        "test_diffs_by_core": test_diffs_by_core,
        "totals": {
            "status_regressions": status_reg_total,
            "status_fixes": status_fix_total,
            "status_other_changes": status_other_total,
            "cert_regressions": cert_regressions_total,
            "cert_recoveries": cert_recoveries_total,
            "perf_regressions": perf_reg_total,
            "perf_improvements": perf_imp_total,
            "added_tests": added_tests_total,
            "removed_tests": removed_tests_total,
        },
        "verdict": verdict,
    }


# ---------------------------------------------------------------------------
# 前端 report.py 离线看板负载导出（供 Phase 2 零改造直接接入）
# ---------------------------------------------------------------------------

def build_history_report_payload(
    history_path: Path = DEFAULT_HISTORY_PATH,
    *,
    max_snapshots: int = 120,
    board: str | None = None,
    suite: str | None = None,
    core_filter: list[str] | None = None,
    cycle_threshold_pct: float = DEFAULT_CYCLE_THRESHOLD_PCT,
    include_tests: bool = True,
) -> dict[str, Any] | None:
    """为 platform/report.py「历史演进」页签构造紧凑、自包含、零敏感信息的 JSON 负载。"""
    if not history_path.is_file():
        return None

    chain_ok, checks = verify_history(history_path, strict=False)
    records, parse_errs = read_history_lines(history_path)
    if parse_errs or not records:
        return None

    total_in_file = len(records)
    filtered = filter_snapshots(records, board=board, suite=suite, core_filter=core_filter)
    if not filtered:
        return None

    truncated = False
    if max_snapshots > 0 and len(filtered) > max_snapshots:
        filtered = filtered[-max_snapshots:]
        truncated = True

    trends = extract_trends(filtered, core_filter=core_filter)

    available_cores_map: dict[str, dict[str, Any]] = {}
    available_suites: set[str] = set()
    available_boards: set[str] = set()
    compact_snapshots: list[dict[str, Any]] = []

    for rec in filtered:
        plat = rec.get("platform") or {}
        ci = rec.get("ci_context") or {}
        s_obj = rec.get("suite") or {}
        if s_obj.get("name"):
            available_suites.add(str(s_obj["name"]))
        if rec.get("board"):
            available_boards.add(str(rec["board"]))

        c_list = rec.get("cores") or []
        for c in c_list:
            available_cores_map[c["core"]] = {
                "core": c["core"],
                "display_name": c.get("display_name") or c["core"],
                "role": c.get("role") or "standard",
                "standard_isa_class": c.get("standard_isa_class"),
            }

        commit_full = plat.get("repo_commit")
        snap_entry: dict[str, Any] = {
            "snapshot_id": rec["snapshot_id"],
            "recorded_at": rec["recorded_at"],
            "label": rec.get("label"),
            "note": rec.get("note") or "",
            "mode": rec.get("mode"),
            "board": rec.get("board"),
            "suite": s_obj,
            "baseline": rec.get("baseline"),
            "platform_commit": commit_full,
            "platform_commit_short": commit_full[:8] if isinstance(commit_full, str) else None,
            "platform_branch": plat.get("repo_branch"),
            "platform_tag": plat.get("repo_tag"),
            "platform_dirty": plat.get("repo_dirty"),
            "ci_provider": ci.get("provider"),
            "ci_run_id": ci.get("run_id"),
            "ci_run_url": ci.get("run_url"),
            "has_hidden": bool((rec.get("fairness") or {}).get("has_hidden", False)),
            "cores": c_list,
            "sub_boards": rec.get("sub_boards") or {},
        }
        if include_tests:
            snap_entry["tests"] = rec.get("tests") or {}
        compact_snapshots.append(snap_entry)

    # 计算最新可比双版本默认 Diff（优先选与末尾同 mode/board/suite 的最近前序快照）
    latest_diff: dict[str, Any] | None = None
    if len(filtered) >= 2:
        latest = filtered[-1]
        latest_sig = (latest.get("mode"), latest.get("board"), (latest.get("suite") or {}).get("name"))
        prev_cand = filtered[-2]
        for cand in reversed(filtered[:-1]):
            if (cand.get("mode"), cand.get("board"), (cand.get("suite") or {}).get("name")) == latest_sig:
                prev_cand = cand
                break
        latest_diff = diff_snapshots(
            prev_cand,
            latest,
            core_filter=core_filter,
            cycle_threshold_pct=cycle_threshold_pct,
        )

    check_errors = [f"{c['check']}: {c['detail']}" for c in checks if c["status"] == "FAIL"]
    return {
        "schema_version": SCHEMA_VERSION,
        "source_path": safe_source_label(history_path),
        "total_records_in_file": total_in_file,
        "included_records": len(compact_snapshots),
        "truncated": truncated,
        "earliest_recorded_at": compact_snapshots[0]["recorded_at"],
        "latest_recorded_at": compact_snapshots[-1]["recorded_at"],
        "latest_snapshot_id": compact_snapshots[-1]["snapshot_id"],
        "chain_integrity": {
            "valid": chain_ok,
            "checked_records": total_in_file,
            "error_count": len(check_errors),
            "errors": check_errors[:5],
        },
        "available_cores": [available_cores_map[k] for k in sorted(available_cores_map.keys())],
        "available_suites": sorted(available_suites),
        "available_boards": sorted(available_boards),
        "available_metrics": TREND_METRICS,
        "snapshots": compact_snapshots,
        "series_by_core": trends["series_by_core"],
        "summary_by_core": trends["summary_by_core"],
        "latest_diff": latest_diff,
    }


# ---------------------------------------------------------------------------
# 人类可读 / Markdown 渲染器
# ---------------------------------------------------------------------------

def _fmt_num(val: float | int | None, digits: int = 1, suffix: str = "") -> str:
    if val is None:
        return "-"
    if isinstance(val, int) and digits == 0:
        return f"{val:,}{suffix}"
    return f"{val:.{digits}f}{suffix}"


def _fmt_signed(val: float | int | None, digits: int = 1, suffix: str = "") -> str:
    if val is None:
        return "-"
    if isinstance(val, int) and digits == 0:
        return f"{val:+,}{suffix}"
    return f"{val:+.{digits}f}{suffix}"


def render_list_markdown(records: list[dict[str, Any]]) -> str:
    if not records:
        return "_暂无历史快照记录。_"
    lines = [
        "| # | Snapshot ID | UTC 时间 | 模式/榜单 | Suite | Commit | 标签 | 核心概要 |",
        "| :---: | :--- | :--- | :---: | :---: | :---: | :--- | :--- |",
    ]
    for idx, rec in enumerate(records, start=1):
        plat = rec.get("platform") or {}
        c_short = (plat.get("repo_commit") or "-")[:8]
        suite_name = (rec.get("suite") or {}).get("name") or "-"
        lbl = rec.get("label") or "-"
        core_bits: list[str] = []
        for c in rec.get("cores") or []:
            sc = c.get("composite_score")
            cm2 = c.get("coremark_o2")
            cnt = c.get("counts") or {}
            if sc is not None:
                core_bits.append(f"`{c['core']}`:{sc:.1f}")
            elif cm2 is not None:
                core_bits.append(f"`{c['core']}`:CM={cm2:.3f}")
            else:
                core_bits.append(f"`{c['core']}`:{cnt.get('pass', 0)}/{cnt.get('total', 0)}")
        lines.append(
            f"| {idx} | `{rec['snapshot_id']}` | `{rec['recorded_at']}` | "
            f"`{rec['mode']}/{rec['board']}` | `{suite_name}` | `{c_short}` | {lbl} | "
            + ", ".join(core_bits) + " |"
        )
    return "\n".join(lines)


def render_trend_markdown(trend_data: dict[str, Any], metric: str = "composite_score") -> str:
    m_info = next((m for m in TREND_METRICS if m["key"] == metric), {"label": metric, "unit": ""})
    lines = [
        f"### 📈 历史趋势演进（指标：`{metric}` · {m_info['label']}）",
        "",
    ]
    series_map = trend_data.get("series_by_core") or {}
    if not series_map:
        lines.append("_无匹配的历史趋势数据。_")
        return "\n".join(lines)

    for cn in sorted(series_map.keys()):
        pts = series_map[cn]
        lines.append(f"#### `{cn}`（共 {len(pts)} 个快照点）")
        lines.append("")
        lines.append(f"| UTC 时间 | Snapshot ID | Commit | 标签 | {m_info['label']} | 认证 | 通过/总计 | 均值 CPI | CoreMark -O2 |")
        lines.append("| :--- | :--- | :---: | :--- | ---: | :---: | :---: | ---: | ---: |")
        for p in pts:
            val = p.get(metric)
            val_str = _fmt_num(val, digits=3 if metric in ("avg_cpi", "cycle_ratio", "coremark_o2", "coremark_o3") else (0 if metric in ("pass_count", "fail_count") else 1))
            lines.append(
                f"| `{p['recorded_at']}` | `{p['snapshot_id']}` | `{p.get('platform_commit_short') or '-'}` | "
                f"{p.get('label') or '-'} | **{val_str}** | `{p.get('certification') or '-'}` | "
                f"{p.get('pass_count', 0)}/{p.get('total_count', 0)} | "
                f"{_fmt_num(p.get('avg_cpi'), 3)} | {_fmt_num(p.get('coremark_o2'), 3)} |"
            )
        lines.append("")
    return "\n".join(lines)


def render_diff_markdown(diff_doc: dict[str, Any]) -> str:
    b = diff_doc["base"]
    t = diff_doc["target"]
    totals = diff_doc["totals"]
    verdict = diff_doc["verdict"]
    verdict_icon = {
        "REGRESSION": "🔴 REGRESSION",
        "IMPROVED": "🟢 IMPROVED",
        "MIXED": "🟡 MIXED",
        "CHANGED": "🔵 CHANGED",
        "UNCHANGED": "⚪ UNCHANGED",
    }.get(verdict, verdict)

    lines = [
        f"## 🔁 历史双版本回归对比（{verdict_icon}）",
        "",
        f"- **基线版本 (Base)**：`{b['snapshot_id']}` (`{b['recorded_at']}` · commit `{b['platform_commit_short'] or '-'}` · `{b['mode']}/{b['board']}` · suite `{b['suite_name'] or '-'}`" + (f" · label `{b['label']}`" if b.get("label") else "") + ")",
        f"- **目标版本 (Target)**：`{t['snapshot_id']}` (`{t['recorded_at']}` · commit `{t['platform_commit_short'] or '-'}` · `{t['mode']}/{t['board']}` · suite `{t['suite_name'] or '-'}`" + (f" · label `{t['label']}`" if t.get("label") else "") + ")",
        f"- **回归摘要**：状态回归 **{totals['status_regressions']}** ｜ 状态修复 **{totals['status_fixes']}** ｜ 认证降级 **{totals['cert_regressions']}** ｜ 性能回归 **{totals['perf_regressions']}** ｜ 性能提升 **{totals['perf_improvements']}**（周期变动阈值 `±{diff_doc['cycle_threshold_pct']}%`）",
    ]
    warns = (diff_doc.get("comparability") or {}).get("warnings") or []
    for w in warns:
        lines.append(f"- ⚠️ **可比性提示**：{w}")

    lines.extend([
        "",
        "### 一、处理器核汇总对比",
        "",
        "| 处理器核 | 存在性 | 认证变化 | 排名 | 综合分 Δ | 速度分 Δ | 均值 CPI Δ | CoreMark -O2 Δ | 通过 Δ | 上游 RTL 变更 |",
        "| :--- | :---: | :---: | :---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ])
    for cd in diff_doc.get("core_diffs") or []:
        cert_cell = f"`{cd['certification_base'] or '-'}` → `{cd['certification_target'] or '-'}`"
        if cd["certification_regressed"]:
            cert_cell = "🔴 " + cert_cell
        elif cd["certification_recovered"]:
            cert_cell = "🟢 " + cert_cell
        rank_cell = f"{cd['rank_base'] or '-'} → {cd['rank_target'] or '-'}"
        rtl_flag = "🔄 变更" if (cd["upstream_commit_changed"] or cd["rtl_tree_changed"]) else "一致"
        lines.append(
            f"| `{cd['core']}` | `{cd['presence']}` | {cert_cell} | {rank_cell} | "
            f"{_fmt_signed(cd['composite_score']['delta'], 1)} | {_fmt_signed(cd['perf_score']['delta'], 1)} | "
            f"{_fmt_signed(cd['avg_cpi']['delta'], 3)} | {_fmt_signed(cd['coremark_o2']['delta'], 3)} | "
            f"{_fmt_signed(cd['pass_count']['delta'], 0)} | {rtl_flag} |"
        )

    for cn, td in (diff_doc.get("test_diffs_by_core") or {}).items():
        sm = td["summary"]
        gm = sm.get("geomean_cycle_ratio_target_over_base")
        gm_str = f"`{gm:.4f}x`" if gm is not None else "-"
        lines.extend([
            "",
            f"### 二、逐程序回归明细：`{cn}`（共同周期几何平均比 {gm_str}）",
            "",
        ])
        if td["status_regressions"]:
            lines.append("**🔴 状态回归（PASS → FAIL）**：")
            for ev in td["status_regressions"]:
                vis_tag = " 🔒" if ev["visibility"] == "hidden" else ""
                lines.append(f"- `{ev['test']}`{vis_tag} (`{ev['suite']}`): `{ev['status_base']}` → **`{ev['status_target']}`**")
            lines.append("")
        if td["status_fixes"]:
            lines.append("**🟢 状态修复（FAIL → PASS）**：")
            for ev in td["status_fixes"]:
                vis_tag = " 🔒" if ev["visibility"] == "hidden" else ""
                lines.append(f"- `{ev['test']}`{vis_tag} (`{ev['suite']}`): `{ev['status_base']}` → **`{ev['status_target']}`**")
            lines.append("")
        if td["perf_regressions"]:
            lines.extend([
                "**🐢 周期性能回归（变慢）**：",
                "",
                "| 程序名 | 层级 | Base 周期 | Target 周期 | 变化量 | 变化率 |",
                "| :--- | :---: | ---: | ---: | ---: | ---: |",
            ])
            for ev in td["perf_regressions"]:
                vis_tag = " 🔒" if ev["visibility"] == "hidden" else ""
                lines.append(
                    f"| `{ev['test']}`{vis_tag} | `{ev['suite']}` | {ev['cycles_base']:,} | {ev['cycles_target']:,} | "
                    f"{ev['cycle_delta']:+,} | **+{ev['cycle_pct']:.2f}%** |"
                )
            lines.append("")
        if td["perf_improvements"]:
            lines.extend([
                "**🚀 周期性能提升（变快）**：",
                "",
                "| 程序名 | 层级 | Base 周期 | Target 周期 | 变化量 | 变化率 |",
                "| :--- | :---: | ---: | ---: | ---: | ---: |",
            ])
            for ev in td["perf_improvements"]:
                vis_tag = " 🔒" if ev["visibility"] == "hidden" else ""
                lines.append(
                    f"| `{ev['test']}`{vis_tag} | `{ev['suite']}` | {ev['cycles_base']:,} | {ev['cycles_target']:,} | "
                    f"{ev['cycle_delta']:+,} | **{ev['cycle_pct']:.2f}%** |"
                )
            lines.append("")
        if not (td["status_regressions"] or td["status_fixes"] or td["perf_regressions"] or td["perf_improvements"]):
            lines.append("_无显著状态变化或超出阈值的周期性能波动。_")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI 子命令入口
# ---------------------------------------------------------------------------

def _cmd_record(args: argparse.Namespace) -> int:
    try:
        dirty_override = True if args.dirty else (False if args.clean else None)
        rec, appended = record_snapshot(
            input_path=args.input.resolve(),
            history_path=args.history.resolve(),
            snapshot_id=args.snapshot_id,
            recorded_at=args.timestamp,
            board=args.board,
            label=args.label,
            note=args.note or "",
            skip_if_unchanged=args.skip_if_unchanged,
            commit_override=args.commit,
            branch_override=args.branch,
            tag_override=args.tag,
            dirty_override=dirty_override,
            provenance_dir=args.provenance_dir.resolve() if args.provenance_dir else None,
            require_jsonschema=args.strict_schema,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 记录历史快照失败: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({"appended": appended, "snapshot": rec}, indent=2, ensure_ascii=False))
        return 0

    tag = "OK " if appended else "SKIP"
    action = "已追加不可变历史快照" if appended else "内容与最新同维度快照一致，已跳过重复追加"
    cores_str = ", ".join(c["core"] for c in rec["cores"])
    print(f"[{tag}] {action}: {safe_source_label(args.history.resolve())}")
    print(f"       snapshot_id={rec['snapshot_id']}  recorded_at={rec['recorded_at']}")
    print(f"       mode={rec['mode']}  board={rec['board']}  suite={rec['suite'].get('name') or '-'}  cores=[{cores_str}]")
    print(f"       prev_sha256={str(rec['prev_record_sha256'])[:16] if rec['prev_record_sha256'] else 'GENESIS'}  record_sha256={rec['record_sha256'][:16]}...")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    try:
        records = load_history(args.history.resolve())
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 读取历史账本失败: {exc}", file=sys.stderr)
        return 1

    filtered = filter_snapshots(
        records,
        board=args.board,
        suite=args.suite,
        mode=args.mode,
        core_filter=args.core,
        last=args.last,
    )
    if args.json:
        brief = [
            {
                **_snapshot_meta_brief(r),
                "cores": [c["core"] for c in (r.get("cores") or [])],
                "record_sha256": r["record_sha256"],
            }
            for r in filtered
        ]
        print(json.dumps(brief, indent=2, ensure_ascii=False))
    elif args.markdown:
        print(render_list_markdown(filtered))
    else:
        if not filtered:
            print(f"[INFO] 历史账本无匹配记录: {args.history}")
            return 0
        for idx, rec in enumerate(filtered, start=1):
            plat = rec.get("platform") or {}
            c_short = (plat.get("repo_commit") or "--------")[:8]
            lbl = f" label={rec['label']}" if rec.get("label") else ""
            cores_s = ",".join(c["core"] for c in (rec.get("cores") or []))
            print(
                f"{idx:3d}. {rec['snapshot_id']}  {rec['recorded_at']}  "
                f"{rec['mode']}/{rec['board']}  suite={rec['suite'].get('name') or '-'}  "
                f"commit={c_short}  cores=[{cores_s}]{lbl}"
            )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    ok, checks = verify_history(args.history.resolve(), strict=args.strict)
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}, indent=2, ensure_ascii=False))
    else:
        for item in checks:
            print(f"  [{item['status']:4s}] {item['check']}: {item['detail']}")
        passed = sum(1 for c in checks if c["status"] == "PASS")
        print(f"[{'OK' if ok else 'FAIL'}] 历史账本验真{'通过' if ok else '失败'} ({passed}/{len(checks)} PASS)")
    return 0 if ok else 1


def _cmd_trend(args: argparse.Namespace) -> int:
    try:
        records = load_history(args.history.resolve())
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 读取历史账本失败: {exc}", file=sys.stderr)
        return 1

    trend_data = extract_trends(
        records,
        core_filter=args.core,
        board=args.board,
        suite=args.suite,
        isa_class=args.isa_class,
        certified_only=args.certified_only,
        last=args.last,
    )
    if args.json:
        print(json.dumps(trend_data, indent=2, ensure_ascii=False))
    elif args.markdown:
        print(render_trend_markdown(trend_data, metric=args.metric))
    else:
        if not trend_data["cores"]:
            print("[INFO] 无匹配的历史趋势数据。")
            return 0
        for cn in trend_data["cores"]:
            pts = trend_data["series_by_core"][cn]
            print(f"=== {cn} ({len(pts)} points, metric={args.metric}) ===")
            for p in pts:
                print(
                    f"  {p['recorded_at']}  {p['snapshot_id']}  "
                    f"commit={p.get('platform_commit_short') or '-'}  "
                    f"{args.metric}={p.get(args.metric)}  cert={p.get('certification')}"
                )
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    try:
        records = load_history(args.history.resolve())
        base_rec = resolve_snapshot(records, args.base)
        target_rec = resolve_snapshot(records, args.target)
        diff_doc = diff_snapshots(
            base_rec,
            target_rec,
            core_filter=args.core,
            cycle_threshold_pct=args.cycle_threshold_pct,
            perf_fail_threshold_pct=args.perf_fail_threshold_pct,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 计算双版本回归 Diff 失败: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(diff_doc, indent=2, ensure_ascii=False))
    elif args.markdown:
        print(render_diff_markdown(diff_doc))
    else:
        t = diff_doc["totals"]
        print(f"[DIFF] verdict={diff_doc['verdict']}  base={diff_doc['base']['snapshot_id']} -> target={diff_doc['target']['snapshot_id']}")
        for w in diff_doc["comparability"]["warnings"]:
            print(f"  [WARN] {w}")
        print(
            f"  totals: status_reg={t['status_regressions']} status_fix={t['status_fixes']} "
            f"cert_reg={t['cert_regressions']} perf_reg={t['perf_regressions']} perf_imp={t['perf_improvements']}"
        )
        for cn, td in diff_doc["test_diffs_by_core"].items():
            gm = td["summary"]["geomean_cycle_ratio_target_over_base"]
            print(f"  core={cn}: geomean_ratio={gm if gm is not None else '-'}x  "
                  f"reg={td['summary']['status_regressions_count']}  "
                  f"perf_reg={td['summary']['perf_regressions_count']}  "
                  f"perf_imp={td['summary']['perf_improvements_count']}")

    if args.fail_on_regression and diff_doc["verdict"] == "REGRESSION":
        return 2
    return 0


def _cmd_export_payload(args: argparse.Namespace) -> int:
    payload = build_history_report_payload(
        history_path=args.history.resolve(),
        max_snapshots=args.max_snapshots,
        board=args.board,
        suite=args.suite,
        core_filter=args.core,
        cycle_threshold_pct=args.cycle_threshold_pct,
        include_tests=not args.no_tests,
    )
    if payload is None:
        print(f"[FAIL] 无法导出历史负载（账本不存在、为空或已损坏）: {args.history}", file=sys.stderr)
        return 1

    encoded = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        out_path = args.out.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded, encoding="utf-8", newline="\n")
        print(f"[OK] 已导出前端历史演进负载: {safe_source_label(out_path)} ({payload['included_records']} snapshots)")
    else:
        print(encoded, end="")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="RISC-V 评测平台 · 不可变历史快照持久化、趋势提取与双版本回归 Diff 引擎"
    )
    ap.add_argument(
        "--history",
        type=Path,
        default=DEFAULT_HISTORY_PATH,
        help=f"历史 JSONL 账本路径（默认 {safe_source_label(DEFAULT_HISTORY_PATH)}）",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_rec = sub.add_parser("record", help="将 runner.py 输出的 compare/single JSON 追加记入不可变历史账本")
    p_rec.add_argument("input", type=Path, help="输入的 compare_*.json 或 results.json 路径")
    p_rec.add_argument("--history", type=Path, default=argparse.SUPPRESS, help="覆盖历史 JSONL 账本路径")
    p_rec.add_argument("--snapshot-id", default=None, help="可选：显式指定唯一 snapshot_id")
    p_rec.add_argument("--timestamp", default=None, help="可选：显式指定 UTC ISO-8601 时间戳")
    p_rec.add_argument("--board", choices=sorted(VALID_BOARDS), default=None, help="可选：显式指定榜单类型")
    p_rec.add_argument("--label", default=None, help="可选：版本/里程碑标签（如 v0.2.0）")
    p_rec.add_argument("--note", default="", help="可选：备注信息")
    p_rec.add_argument("--commit", default=None, help="可选：显式指定 40 位平台 Git Commit SHA")
    p_rec.add_argument("--branch", default=None, help="可选：显式指定分支名")
    p_rec.add_argument("--tag", default=None, help="可选：显式指定 Tag 名")
    dirty_grp = p_rec.add_mutually_exclusive_group()
    dirty_grp.add_argument("--dirty", action="store_true", help="显式标记平台工作区为 dirty")
    dirty_grp.add_argument("--clean", action="store_true", help="显式标记平台工作区为 clean")
    p_rec.add_argument("--provenance-dir", type=Path, default=None, help="可选：查找 provenance.json 的目录")
    p_rec.add_argument("--skip-if-unchanged", action="store_true", help="若内容与最近一条同维度快照完全一致则跳过追加")
    p_rec.add_argument("--strict-schema", action="store_true", help="强制要求 jsonschema 已安装并执行 Draft 2020-12 校验")
    p_rec.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    p_rec.set_defaults(func=_cmd_record)

    p_ls = sub.add_parser("list", help="列出历史快照记录")
    p_ls.add_argument("--history", type=Path, default=argparse.SUPPRESS, help="覆盖历史 JSONL 账本路径")
    p_ls.add_argument("--board", choices=sorted(VALID_BOARDS), default=None)
    p_ls.add_argument("--mode", choices=("compare", "single"), default=None)
    p_ls.add_argument("--suite", default=None)
    p_ls.add_argument("--core", action="append", default=None, help="按核心名过滤（可多次指定）")
    p_ls.add_argument("--last", type=int, default=None, help="仅显示最近 N 条")
    p_ls.add_argument("--markdown", action="store_true")
    p_ls.add_argument("--json", action="store_true")
    p_ls.set_defaults(func=_cmd_list)

    p_ver = sub.add_parser("verify", help="验真历史账本 Schema、自校验摘要、哈希链与防泄密卫生")
    p_ver.add_argument("--history", type=Path, default=argparse.SUPPRESS, help="覆盖历史 JSONL 账本路径")
    p_ver.add_argument("--strict", action="store_true", help="严格模式（CRLF、空账本或时间戳倒序均判失败）")
    p_ver.add_argument("--json", action="store_true")
    p_ver.set_defaults(func=_cmd_verify)

    p_tr = sub.add_parser("trend", help="提取指定核与指标的跨提交演进趋势")
    p_tr.add_argument("--history", type=Path, default=argparse.SUPPRESS, help="覆盖历史 JSONL 账本路径")
    p_tr.add_argument("--core", action="append", default=None, help="过滤处理器核（可多次指定）")
    p_tr.add_argument("--metric", choices=sorted(TREND_METRIC_KEYS), default="composite_score")
    p_tr.add_argument("--board", choices=sorted(VALID_BOARDS), default=None)
    p_tr.add_argument("--suite", default=None)
    p_tr.add_argument("--isa-class", choices=list(STANDARD_ISA_CLASSES), default=None)
    p_tr.add_argument("--certified-only", action="store_true")
    p_tr.add_argument("--last", type=int, default=None)
    p_tr.add_argument("--markdown", action="store_true")
    p_tr.add_argument("--json", action="store_true")
    p_tr.set_defaults(func=_cmd_trend)

    p_df = sub.add_parser("diff", help="对比任意两个历史版本快照并输出状态/周期回归分析")
    p_df.add_argument("base", help="基线版本选择器（snapshot_id/前缀/label/commit前缀/prev/HEAD~N/下标）")
    p_df.add_argument("target", help="目标版本选择器（同上，常用 latest）")
    p_df.add_argument("--history", type=Path, default=argparse.SUPPRESS, help="覆盖历史 JSONL 账本路径")
    p_df.add_argument("--core", action="append", default=None, help="仅对比指定处理器核（可多次指定）")
    p_df.add_argument("--cycle-threshold-pct", type=float, default=DEFAULT_CYCLE_THRESHOLD_PCT, help="周期性能变化报告阈值百分比（默认 2.0%%）")
    p_df.add_argument("--perf-fail-threshold-pct", type=float, default=None, help="可选：单测周期变慢超过该百分比即判 REGRESSION")
    p_df.add_argument("--fail-on-regression", action="store_true", help="若判定 verdict=REGRESSION 则返回退出码 2（用于 CI 门禁）")
    p_df.add_argument("--markdown", action="store_true")
    p_df.add_argument("--json", action="store_true")
    p_df.set_defaults(func=_cmd_diff)

    p_exp = sub.add_parser("export-payload", help="导出供 report.py「历史演进」页签直接消费的紧凑 JSON 负载")
    p_exp.add_argument("--history", type=Path, default=argparse.SUPPRESS, help="覆盖历史 JSONL 账本路径")
    p_exp.add_argument("--out", type=Path, default=None, help="输出 JSON 文件路径（省略则打印到 stdout）")
    p_exp.add_argument("--max-snapshots", type=int, default=120, help="最多包含最近 N 条快照（默认 120）")
    p_exp.add_argument("--board", choices=sorted(VALID_BOARDS), default=None)
    p_exp.add_argument("--suite", default=None)
    p_exp.add_argument("--core", action="append", default=None)
    p_exp.add_argument("--cycle-threshold-pct", type=float, default=DEFAULT_CYCLE_THRESHOLD_PCT)
    p_exp.add_argument("--no-tests", action="store_true", help="省略逐程序测试字典以进一步压缩负载体积")
    p_exp.set_defaults(func=_cmd_export_payload)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
