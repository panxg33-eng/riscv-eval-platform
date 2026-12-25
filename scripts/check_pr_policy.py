#!/usr/bin/env python3
"""check_pr_policy.py -- 参赛核准入边界、适配器防篡改与编译公平性静态策略门禁。

检查维度：
  1. PR 变更路径白名单（当传入 --changed-files 或 --base-ref 检测非维护者新核 PR 时）：
     参评核 PR 仅允许新增/修改所属 `cores/<core_name>/`、`flow/run_<core_name>.sh` 与 `THIRD_PARTY_NOTICES.md`，
     严禁夹带修改 `platform/`、`cores/common/`、`cores/picorv32/`、`bench/`、`scripts/`、`history/`、`.github/` 等受保护路径。
  2. 适配器与计时契约防伪造审计（默认对仓内全部 `cores/*` 执行）：
     - `core.yaml` 的 `source.upstream` 必须为合法 `https://` 地址，`local_env` 必须以 `_DIR` 结尾（阻断 `BASH_ENV`/`LD_PRELOAD` 注入），
       `default_local_dir` 必须落在主仓外同级 `../_<name>_local`；
     - 新提交参评核在未显式授权（`--allow-ppa`）时禁止自报未经验证的 `ppa` 物理综合数据；
     - `cores/<core>/adapter/` 必须复用平台共享底座 `axi4_soc_base.hpp` / `sim_soc_base.hpp` / `axi4_template/sim_main_*.cpp`，
       严禁在被测核目录内硬编码伪造 `"Host timer reads:"` 或 `"Executed cycles:"` 主机审计输出；
     - `cores/<core>/sw/` 中读取 `TIMER_MTIME` 的代码严禁对计时器读数做右移或除法缩放篡改；
     - `flow/run_<core>.sh` 严禁在标准榜（非 `coremark_o3` 分支）硬编码 `-O3` / `-Ofast` / `-flto` / `-funroll-all-loops`。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_ENV_NAMES = {
    "BASH_ENV",
    "ENV",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "LD_AUDIT",
    "PATH",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "GIT_ASKPASS",
    "GIT_SSH_COMMAND",
    "GIT_CONFIG_GLOBAL",
    "HOME",
    "GITHUB_ENV",
    "GITHUB_PATH",
    "SHELLOPTS",
    "PS4",
    "TMPDIR",
}

FORBIDDEN_SIM_ENV_BUILD_KEYS = {
    "CC",
    "CXX",
    "CFLAGS",
    "CXXFLAGS",
    "LDFLAGS",
    "OPT",
    "ARCH",
    "EXTRA_CFLAGS",
    "CM_ITERS",
    "EMBENCH_GSF",
    "MEM_LATENCY",
    "MEM_STALL_SEED",
    "MEM_STALL_MAX",
}

FORBIDDEN_SIM_ENV_PATH_KEYS = {
    "IBEX_DIR",
    "OUT_ROOT",
    "LOAD_DATA",
    "DUMP_MEM",
    "WAVE",
    "WAVE_FILE",
    "PC_HIST",
}

FORBIDDEN_SIM_ENV_SUFFIXES = ("_SIM", "_DIR", "_BUILD_DIR", "_ROOT", "_PATH")
SAFE_SIM_ENV_KEY_RE = re.compile(r"^CORE_CFG_[A-Z0-9_]{1,48}$")
SAFE_SIM_ENV_VAL_RE = re.compile(r"^(?:[A-Za-z0-9_]+(?:[.=][A-Za-z0-9_]+)*)?$")

PROTECTED_PREFIXES = (
    ".github/",
    "platform/",
    "cores/common/",
    "cores/picorv32/",
    "bench/",
    "docker/",
    "scripts/",
    "history/",
    "tests/",
)

FORGED_HOST_MARKERS = (
    "Host timer reads:",
    "Executed cycles:",
)

TIMER_TAMPER_RE = re.compile(
    r"(TIMER_MTIME|timer_read)[^\n;]{0,120}(>>\s*[1-9]|/\s*[2-9]|/\s*[1-9][0-9])"
)


def _git_changed_files(repo_root: Path, base_ref: str) -> list[str]:
    for target in (f"origin/{base_ref}...HEAD", f"{base_ref}...HEAD"):
        res = subprocess.run(
            ["git", "diff", "--name-only", target],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return [ln.strip().replace("\\", "/") for ln in res.stdout.splitlines() if ln.strip()]
    return []


def check_core_directory(
    repo_root: Path,
    core_name: str,
    *,
    allow_ppa: bool = False,
    is_new_pr_core: bool = False,
) -> list[str]:
    errors: list[str] = []
    core_dir = repo_root / "cores" / core_name
    yaml_path = core_dir / "core.yaml"
    if not yaml_path.is_file():
        return [f"cores/{core_name}: 缺少 core.yaml"]

    try:
        doc: dict[str, Any] = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        return [f"cores/{core_name}/core.yaml: YAML 解析失败 ({exc})"]

    # 1. source 安全边界检查（双重防御 $GITHUB_ENV 注入与路径穿越）
    src = doc.get("source") or {}
    upstream = str(src.get("upstream", "")).strip()
    if not re.match(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_./-]+$", upstream):
        errors.append(f"cores/{core_name}/core.yaml: source.upstream 必须为无空格的 https:// 仓库地址，当前为 '{upstream}'")

    local_env = str(src.get("local_env", "")).strip()
    if local_env:
        if local_env in FORBIDDEN_ENV_NAMES or not re.match(r"^[A-Z][A-Z0-9_]*_DIR$", local_env):
            errors.append(
                f"cores/{core_name}/core.yaml: source.local_env='{local_env}' 非法（必须以 _DIR 结尾且禁止覆盖系统环境变量）"
            )

    default_local_dir = str(src.get("default_local_dir", "")).strip()
    if default_local_dir:
        if not re.match(r"^\.\./_[a-z0-9][a-z0-9_]*_local$", default_local_dir):
            errors.append(
                f"cores/{core_name}/core.yaml: source.default_local_dir='{default_local_dir}' 非法（必须为 ../_<core>_local）"
            )
        resolved = (repo_root / default_local_dir).resolve()
        if resolved == repo_root.resolve() or repo_root.resolve() in resolved.parents:
            errors.append(f"cores/{core_name}/core.yaml: default_local_dir 严禁解析到主仓库目录内部 ({resolved})")

    if is_new_pr_core and not allow_ppa and doc.get("ppa"):
        errors.append(
            f"cores/{core_name}/core.yaml: 参赛 PR 禁止自填未经平台实测认证的物理 ppa 数据（请移除 ppa 字段）"
        )

    cycles_src = (doc.get("metrics_support") or {}).get("cycles_source", "mmio_timer")
    if cycles_src != "mmio_timer":
        errors.append(
            f"cores/{core_name}/core.yaml: metrics_support.cycles_source 必须为 'mmio_timer'（当前为 '{cycles_src}'）"
        )

    # 1.5 sim.env 严格白名单与防逃逸/编译覆盖注入审计
    sim_env = (doc.get("sim") or {}).get("env")
    if sim_env is not None:
        if not isinstance(sim_env, dict):
            errors.append(f"cores/{core_name}/core.yaml: sim.env 必须为键值对象")
        else:
            for raw_k, raw_v in sim_env.items():
                ek = str(raw_k)
                if ek in FORBIDDEN_ENV_NAMES:
                    errors.append(
                        f"cores/{core_name}/core.yaml: sim.env 禁止注入危险系统环境变量 '{ek}'"
                    )
                elif ek in FORBIDDEN_SIM_ENV_BUILD_KEYS:
                    errors.append(
                        f"cores/{core_name}/core.yaml: sim.env 禁止注入编译/基准覆盖变量 '{ek}'"
                    )
                elif ek in FORBIDDEN_SIM_ENV_PATH_KEYS or ek.endswith(FORBIDDEN_SIM_ENV_SUFFIXES):
                    errors.append(
                        f"cores/{core_name}/core.yaml: sim.env 禁止注入宿主机路径或仿真器覆盖变量 '{ek}'"
                    )
                elif not SAFE_SIM_ENV_KEY_RE.match(ek):
                    errors.append(
                        f"cores/{core_name}/core.yaml: sim.env 键 '{ek}' 不在白名单内（仅允许 CORE_CFG_*）"
                    )

                if not isinstance(raw_v, str):
                    errors.append(f"cores/{core_name}/core.yaml: sim.env['{ek}'] 必须为字符串")
                else:
                    if (
                        ".." in raw_v
                        or "/" in raw_v
                        or "\\" in raw_v
                        or "$" in raw_v
                        or "`" in raw_v
                        or raw_v.startswith(("-", "~"))
                        or not SAFE_SIM_ENV_VAL_RE.match(raw_v)
                    ):
                        errors.append(
                            f"cores/{core_name}/core.yaml: sim.env['{ek}']='{raw_v}' 包含非法路径、参数或字符注入"
                        )

    # 2. adapter/ 防伪造审计
    adapter_dir = core_dir / "adapter"
    if adapter_dir.is_dir():
        uses_shared_base = False
        for fp in sorted(adapter_dir.rglob("*")):
            if not fp.is_file():
                continue
            txt = fp.read_text(encoding="utf-8", errors="replace")
            if any(k in txt for k in ("axi4_soc_base.hpp", "sim_soc_base.hpp", "axi4_template/sim_main_")):
                uses_shared_base = True
            for marker in FORGED_HOST_MARKERS:
                if marker in txt:
                    errors.append(
                        f"{fp.relative_to(repo_root).as_posix()}: 检测到伪造主机审计日志关键字 '{marker}'"
                    )
        if not uses_shared_base:
            errors.append(
                f"cores/{core_name}/adapter/: 未检测到接入平台共享仿真底座 (axi4_soc_base.hpp / axi4_template)"
            )

    # 3. sw/ 计时器读取防缩放篡改审计
    sw_dir = core_dir / "sw"
    if sw_dir.is_dir():
        for fp in sorted(sw_dir.rglob("*")):
            if not fp.is_file():
                continue
            txt = fp.read_text(encoding="utf-8", errors="replace")
            for marker in FORGED_HOST_MARKERS:
                if marker in txt:
                    errors.append(
                        f"{fp.relative_to(repo_root).as_posix()}: 检测到非法主机审计关键字 '{marker}'"
                    )
            if fp.name in ("simple_system_common.c", "simple_system_common.h", "riscv_test.h"):
                # 检查对 lo 或 64 位拼接计时结果执行右移/除法缩放（排除 `hi << 32` 合法左移）
                if TIMER_TAMPER_RE.search(txt) or re.search(
                    r"return\s*\([^;]*\blo\b[^;]*\)\s*(>>\s*[1-9]|/\s*[2-9])", txt
                ):
                    errors.append(
                        f"{fp.relative_to(repo_root).as_posix()}: 检测到对硬件计时器读数的疑似位移/除法缩放篡改"
                    )

    # 4. flow/run_<core>.sh 编译优化公平性检查
    run_script_rel = str((doc.get("sim") or {}).get("run_script", "")).strip()
    if run_script_rel:
        if not re.match(r"^flow/run_[a-z0-9][a-z0-9_]*\.sh$", run_script_rel):
            errors.append(
                f"cores/{core_name}/core.yaml: sim.run_script='{run_script_rel}' 必须位于 flow/run_<core>.sh"
            )
        run_path = repo_root / run_script_rel
        if run_path.is_file():
            lines = run_path.read_text(encoding="utf-8", errors="replace").splitlines()
            in_cm_o3 = False
            for lineno, raw in enumerate(lines, 1):
                stripped = raw.strip()
                if stripped.startswith("#"):
                    continue
                if '"coremark_o3"' in stripped or "'coremark_o3'" in stripped:
                    in_cm_o3 = True
                elif in_cm_o3 and stripped.startswith(("elif ", "else", "fi")):
                    in_cm_o3 = False

                if not in_cm_o3:
                    if re.search(r'(^|\s|"|=)-(O3|Ofast|flto|funroll-all-loops)(\s|"|$)', stripped):
                        errors.append(
                            f"{run_script_rel}:{lineno}: 标准榜编译路径禁止硬编码高阶优化参数 ({stripped})"
                        )
    return errors


def check_pr_changed_paths(changed_files: list[str], maintainer_mode: bool = False) -> tuple[list[str], list[str]]:
    """返回 (violations, detected_pr_cores)。"""
    norm_files = [f.replace("\\", "/").lstrip("./") for f in changed_files if f.strip()]
    pr_cores: set[str] = set()
    for f in norm_files:
        m1 = re.match(r"^cores/([a-z0-9][a-z0-9_]*)/", f)
        if m1 and m1.group(1) not in ("common", "picorv32"):
            pr_cores.add(m1.group(1))
        m2 = re.match(r"^flow/run_([a-z0-9][a-z0-9_]*)\.sh$", f)
        if m2 and m2.group(1) != "picorv32":
            pr_cores.add(m2.group(1))

    if maintainer_mode or not pr_cores:
        return [], sorted(pr_cores)

    # 当 PR 涉及参赛新核提交时，强制锁定只允许修改所属新核目录、对应 run 脚本与 THIRD_PARTY_NOTICES.md
    violations: list[str] = []
    allowed_exact = {"THIRD_PARTY_NOTICES.md"} | {f"flow/run_{c}.sh" for c in pr_cores}
    allowed_prefixes = tuple(f"cores/{c}/" for c in pr_cores)
    for f in norm_files:
        if f in allowed_exact or f.startswith(allowed_prefixes):
            continue
        if f.startswith(PROTECTED_PREFIXES):
            violations.append(f"参赛核 PR 严禁修改受保护平台文件: {f}")
        else:
            violations.append(f"参赛核 PR 包含越界修改路径: {f}")
    return violations, sorted(pr_cores)


def run_policy_check(
    repo_root: Path = REPO_ROOT,
    *,
    target_cores: list[str] | None = None,
    changed_files: list[str] | None = None,
    maintainer_mode: bool = False,
    allow_ppa: bool = False,
) -> list[str]:
    errors: list[str] = []
    pr_cores: list[str] = []
    if changed_files is not None:
        path_errs, pr_cores = check_pr_changed_paths(changed_files, maintainer_mode=maintainer_mode)
        errors.extend(path_errs)

    if target_cores:
        cores_to_check = target_cores
    else:
        cores_dir = repo_root / "cores"
        cores_to_check = sorted(
            d.name
            for d in cores_dir.iterdir()
            if d.is_dir() and d.name != "common" and (d / "core.yaml").is_file()
        )

    for c in cores_to_check:
        errors.extend(
            check_core_directory(
                repo_root,
                c,
                allow_ppa=(allow_ppa or c == "picorv32"),
                is_new_pr_core=(c in pr_cores),
            )
        )
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="校验参评核目录防作弊策略与 PR 变更路径白名单")
    ap.add_argument("--core", action="append", dest="cores", help="仅检查指定处理器核（可多次传入；默认检查全部核）")
    ap.add_argument("--base-ref", default="", help="Git PR 目标基线分支（如 main），用于提取 PR 变更路径")
    ap.add_argument("--changed-file", action="append", dest="changed_files", help="显式指定变更文件路径（供测试或 CI 使用）")
    ap.add_argument("--maintainer", action="store_true", help="平台维护者跨模块维护模式（放行平台受保护目录变更）")
    ap.add_argument("--allow-ppa", action="store_true", help="允许经平台维护者核实的物理 PPA 字段")
    args = ap.parse_args(argv)

    changed: list[str] | None = args.changed_files
    base_ref = args.base_ref or os.environ.get("BASE_REF", "")
    if changed is None and base_ref:
        changed = _git_changed_files(REPO_ROOT, base_ref)

    maintainer_mode = args.maintainer or (os.environ.get("PR_MAINTAINER_OVERRIDE") == "1")
    errors = run_policy_check(
        REPO_ROOT,
        target_cores=args.cores,
        changed_files=changed,
        maintainer_mode=maintainer_mode,
        allow_ppa=args.allow_ppa,
    )
    if errors:
        print(f"[FAIL] 参赛准入与防作弊策略检查拦截到 {len(errors)} 项违规：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print("[PASS] 参赛准入与防作弊策略检查通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
