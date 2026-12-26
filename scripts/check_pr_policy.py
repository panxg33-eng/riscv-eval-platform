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
    "CORE_NAME",
    "CORE_LOG_FILE",
}

FORBIDDEN_SIM_ENV_SUFFIXES = ("_SIM", "_DIR", "_BUILD_DIR", "_ROOT", "_PATH")
SAFE_SIM_ENV_KEY_RE = re.compile(r"^CORE_CFG_[A-Z0-9_]{1,48}$")
SAFE_SIM_ENV_VAL_RE = re.compile(r"^(?:[A-Za-z0-9_]+(?:[.=][A-Za-z0-9_]+)*)?$")

STANDARD_MEMORY_MAP = {
    "ram_base": 0x00100000,
    "ram_size": 0x00100000,
    "entry": 0x00100080,
    "uart_out": 0x00020000,
    "halt_addr": 0x00020008,
    "timer_base": 0x00030000,
}

# 参赛核 PR 禁止在 adapter/ 下提交任何宿主机可执行代码（强制由平台 build_axi4_sim.sh 与 run_axi4_core.sh 接管）
FORBIDDEN_PR_ADAPTER_EXTS = {
    ".sh", ".bash", ".zsh", ".cpp", ".cc", ".cxx", ".c", ".hpp", ".h", ".py", ".pl", ".rb", ".mk",
}
FORBIDDEN_PR_ADAPTER_NAMES = {"Makefile", "GNUmakefile", "CMakeLists.txt"}
ALLOWED_RTL_FILELIST_EXTS = {".v", ".vh", ".sv", ".svh"}
RTL_FILELIST_REL_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
RTL_FILELIST_DEFINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:=[A-Za-z0-9_]+)?$")
FORGED_HOST_OBFUSCATED_RE = re.compile(
    r"(Host[\s\"']+timer[\s\"']+reads|Executed[\s\"']+cycles)",
    re.I,
)
SIM_MAIN_FORBIDDEN_IO_RE = re.compile(
    r"\b(printf|fprintf|sprintf|snprintf|puts|fputs|putchar|cout|cerr|ofstream|fopen|system|popen|exec[lv]|fork)\b"
)
RTL_FORBIDDEN_PRIMITIVE_RE = re.compile(
    r"(\$c(?:32|64)?\s*\(|\b(?:import|export)\s+\"DPI(?:-C)?\"|\$system\s*\("
    r"|\$(?:fopen|fclose|fdump|fgets|fscanf|fread|fwrite|fdisplay|fstrobe|fmonitor|readmem[bh]|writemem[bh])\b"
    r"|verilator[\s_]+public)"
)
RTL_UNSAFE_INCLUDE_RE = re.compile(r"`include\s+[\"<]([^\">]+)[\">]")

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


def _validate_rtl_filelist(flist_path: Path, repo_root: Path, core_name: str) -> list[str]:
    """严格校验纯声明式 adapter/rtl_files.f，防止 Verilator 参数/路径注入。"""
    errs: list[str] = []
    rel_disp = flist_path.relative_to(repo_root).as_posix()
    has_adapter_rtl = False
    for lineno, raw in enumerate(flist_path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith(("rtl:", "adapter:")):
            prefix, val = line.split(":", 1)
            val = val.strip()
            if (
                not val
                or val.startswith(("/", "\\", "-"))
                or ".." in Path(val).parts
                or not RTL_FILELIST_REL_RE.match(val)
            ):
                errs.append(f"{rel_disp}:{lineno}: 非法路径声明 '{line}'")
            elif Path(val).suffix.lower() not in ALLOWED_RTL_FILELIST_EXTS:
                errs.append(
                    f"{rel_disp}:{lineno}: 仅允许声明硬件源码 ({sorted(ALLOWED_RTL_FILELIST_EXTS)})，拒绝 '{val}'"
                )
            elif prefix == "adapter":
                has_adapter_rtl = True
                target = (repo_root / "cores" / core_name / "adapter" / val).resolve()
                adapter_root = (repo_root / "cores" / core_name / "adapter").resolve()
                if adapter_root not in target.parents or not target.is_file():
                    errs.append(f"{rel_disp}:{lineno}: 声明的适配器源码不存在或越界 '{val}'")
        elif line.startswith(("incdir:rtl:", "incdir:adapter:")):
            val = line.split(":", 2)[2].strip()
            if (
                not val
                or val.startswith(("/", "\\", "-"))
                or ".." in Path(val).parts
                or not RTL_FILELIST_REL_RE.match(val)
            ):
                errs.append(f"{rel_disp}:{lineno}: 非法 incdir 路径 '{line}'")
        elif line.startswith("define:"):
            val = line[7:].strip()
            if not RTL_FILELIST_DEFINE_RE.match(val):
                errs.append(f"{rel_disp}:{lineno}: 非法 define 宏声明 '{line}'")
        else:
            errs.append(
                f"{rel_disp}:{lineno}: 非法清单条目 '{line}'（仅允许 rtl:/adapter:/incdir:rtl:/incdir:adapter:/define:）"
            )
    if not has_adapter_rtl:
        errs.append(f"{rel_disp}: 必须至少声明 1 份 adapter:<top>.sv/.v 顶层包装文件")
    return errs


def _validate_sim_main_cpp(fp: Path, repo_root: Path) -> list[str]:
    """核验传统 sim_main.cpp 是否严格复用平台模板（零自定义打印/文件IO/子进程调用）。"""
    errs: list[str] = []
    rel = fp.relative_to(repo_root).as_posix()
    raw = fp.read_text(encoding="utf-8", errors="replace")

    tpl_dir = repo_root / "cores" / "common" / "axi4_template"
    for tpl_name in ("sim_main_single.cpp", "sim_main_dual.cpp"):
        tpl = tpl_dir / tpl_name
        if tpl.is_file() and raw.replace("\r\n", "\n") == tpl.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n"):
            return []

    # 兼容内置基线核薄包装：去除注释后须 <= 25 行，必须包含 axi4_soc_base.hpp 并调用 run_axi4_*_port_sim，且零自定义 I/O
    no_block = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
    code_lines = [ln.strip() for ln in no_block.splitlines() if ln.strip() and not ln.strip().startswith("//")]
    code_joined = "\n".join(code_lines)
    if '#include "axi4_soc_base.hpp"' not in code_joined:
        errs.append(f"{rel}: sim_main.cpp 必须直接 #include \"axi4_soc_base.hpp\"（禁止仅写入注释绕过）")
    if not re.search(r"riscv_eval::run_axi4_(single|dual)_port_sim\s*<", code_joined):
        errs.append(f"{rel}: sim_main.cpp 必须直接委托 riscv_eval::run_axi4_{{single,dual}}_port_sim")
    if SIM_MAIN_FORBIDDEN_IO_RE.search(code_joined):
        errs.append(f"{rel}: sim_main.cpp 禁止包含自定义 I/O、打印或子进程调用")
    if len(code_lines) > 25:
        errs.append(f"{rel}: sim_main.cpp 非注释代码超长 ({len(code_lines)} 行 > 25)，请直接复用 axi4_template")
    return errs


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

    # 1.2 memory_map 6 项平台统一地址契约强校验
    mmap = doc.get("memory_map") or {}
    for mk, expected_val in STANDARD_MEMORY_MAP.items():
        got_val = mmap.get(mk)
        if got_val != expected_val:
            got_disp = f"0x{got_val:08x}" if isinstance(got_val, int) else repr(got_val)
            errors.append(
                f"cores/{core_name}/core.yaml: memory_map.{mk}={got_disp} 偏离平台标准地址 0x{expected_val:08x}"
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

    # 2. adapter/ 防伪造与受控 TCB 审计
    adapter_dir = core_dir / "adapter"
    flist_path = adapter_dir / "rtl_files.f"
    if adapter_dir.is_dir():
        uses_shared_base = flist_path.is_file()
        if flist_path.is_file():
            errors.extend(_validate_rtl_filelist(flist_path, repo_root, core_name))
        elif is_new_pr_core:
            errors.append(
                f"cores/{core_name}/adapter/: 新参评核 PR 必须采用纯声明式 adapter/rtl_files.f 接入平台统一构建入口"
            )

        for fp in sorted(adapter_dir.rglob("*")):
            if not fp.is_file():
                continue
            rel_fp = fp.relative_to(repo_root).as_posix()
            if is_new_pr_core and (
                fp.suffix.lower() in FORBIDDEN_PR_ADAPTER_EXTS or fp.name in FORBIDDEN_PR_ADAPTER_NAMES
            ):
                errors.append(
                    f"{rel_fp}: 参赛核 PR 禁止提交宿主机可执行脚本或 C/C++ 代码（请改用纯声明式 adapter/rtl_files.f + flow/run_axi4_core.sh）"
                )
            txt = fp.read_text(encoding="utf-8", errors="replace")
            if fp.name == "sim_main.cpp":
                errors.extend(_validate_sim_main_cpp(fp, repo_root))
                if '#include "axi4_soc_base.hpp"' in txt:
                    uses_shared_base = True
            elif any(k in txt for k in ("axi4_soc_base.hpp", "sim_soc_base.hpp", "axi4_template/sim_main_")):
                uses_shared_base = True
            if fp.suffix.lower() in ALLOWED_RTL_FILELIST_EXTS:
                no_blk = re.sub(r"/\*.*?\*/", " ", txt, flags=re.S)
                no_cmt = re.sub(r"//[^\n]*", "", no_blk)
                m_prim = RTL_FORBIDDEN_PRIMITIVE_RE.search(no_cmt)
                if m_prim:
                    errors.append(
                        f"{rel_fp}: 严禁在 RTL 源码中使用宿主机代码/文件交互原语 '{m_prim.group(0)}'"
                    )
                for m_inc in RTL_UNSAFE_INCLUDE_RE.finditer(no_cmt):
                    inc_t = m_inc.group(1).strip()
                    if inc_t.startswith(("/", "\\")) or ".." in Path(inc_t).parts:
                        errors.append(
                            f"{rel_fp}: 严禁在 RTL `include 中使用绝对路径或上级目录穿越 '{inc_t}'"
                        )
            for marker in FORGED_HOST_MARKERS:
                if marker in txt:
                    errors.append(
                        f"{rel_fp}: 检测到伪造主机审计日志关键字 '{marker}'"
                    )
            if FORGED_HOST_OBFUSCATED_RE.search(txt):
                errors.append(
                    f"{rel_fp}: 检测到疑似拼接伪造主机审计日志模式"
                )
        if not uses_shared_base:
            errors.append(
                f"cores/{core_name}/adapter/: 未检测到接入平台共享仿真底座 (adapter/rtl_files.f 或 axi4_soc_base.hpp)"
            )
    elif is_new_pr_core:
        errors.append(f"cores/{core_name}/adapter/: 缺少 adapter/ 目录与纯声明式 rtl_files.f")

    run_script_rel = str((doc.get("sim") or {}).get("run_script", "")).strip()
    uses_platform_axi4_runner = (run_script_rel == "flow/run_axi4_core.sh") or is_new_pr_core

    # 2.5 声明式 AXI4 参评核目录白名单（强制统一使用受保护 cores/common/sw/，严禁提交自定义 sw/ 或非硬件源码）
    if uses_platform_axi4_runner:
        for entry in sorted(core_dir.rglob("*")):
            if not entry.is_file():
                continue
            rel_inside = entry.relative_to(core_dir).as_posix()
            rel_repo = entry.relative_to(repo_root).as_posix()
            if rel_inside in ("core.yaml", "README.md", "adapter/rtl_files.f"):
                continue
            if rel_inside.startswith("adapter/") and entry.suffix.lower() in ALLOWED_RTL_FILELIST_EXTS:
                continue
            if rel_inside.startswith("sw/"):
                errors.append(
                    f"{rel_repo}: 参赛核禁止提交自定义 sw/ 裸机运行时（平台统一强制使用受保护的 cores/common/sw/）"
                )
            elif not rel_inside.startswith("adapter/"):
                errors.append(
                    f"{rel_repo}: 参赛核目录仅允许包含 core.yaml、README.md 与 adapter/ 硬件包装文件"
                )

    # 3. 兼容内置基线核 sw/ 计时器读取防缩放篡改审计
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

    # 4. sim.log_file / sim.timeout_regex / sim.run_script 入口受控性与编译公平性检查
    sim_cfg = doc.get("sim") or {}
    log_file_cfg = str(sim_cfg.get("log_file", "")).strip()
    if not log_file_cfg or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", log_file_cfg) or ".." in log_file_cfg:
        errors.append(
            f"cores/{core_name}/core.yaml: sim.log_file='{log_file_cfg}' 非法（仅允许无路径分隔符的安全文件名）"
        )

    timeout_rx_cfg = str(sim_cfg.get("timeout_regex", "")).strip()
    expected_std_timeout_rx = r"Simulation timeout of \d+ cycles reached"
    if not timeout_rx_cfg or len(timeout_rx_cfg) > 128:
        errors.append(f"cores/{core_name}/core.yaml: sim.timeout_regex 缺失或超长 (>128)")
    else:
        try:
            re.compile(timeout_rx_cfg)
        except re.error as exc:
            errors.append(f"cores/{core_name}/core.yaml: sim.timeout_regex 正则语法非法 ({exc})")
        if uses_platform_axi4_runner and timeout_rx_cfg != expected_std_timeout_rx:
            errors.append(
                f"cores/{core_name}/core.yaml: 平台受控 AXI4 参评核 sim.timeout_regex 必须固定为 '{expected_std_timeout_rx}'（当前为 '{timeout_rx_cfg}'）"
            )

    if run_script_rel:
        if is_new_pr_core and run_script_rel != "flow/run_axi4_core.sh":
            errors.append(
                f"cores/{core_name}/core.yaml: 参赛核 PR 必须使用平台受控入口 sim.run_script='flow/run_axi4_core.sh'（当前为 '{run_script_rel}'）"
            )
        if run_script_rel != "flow/run_axi4_core.sh" and not re.match(r"^flow/run_[a-z0-9][a-z0-9_]*\.sh$", run_script_rel):
            errors.append(
                f"cores/{core_name}/core.yaml: sim.run_script='{run_script_rel}' 必须为 flow/run_axi4_core.sh 或 flow/run_<core>.sh"
            )
        run_path = repo_root / run_script_rel
        if run_path.is_file() and run_script_rel != "flow/run_axi4_core.sh":
            run_txt = run_path.read_text(encoding="utf-8", errors="replace")
            for marker in FORGED_HOST_MARKERS:
                if marker in run_txt:
                    errors.append(
                        f"{run_script_rel}: 检测到伪造主机审计日志关键字 '{marker}'"
                    )
            if FORGED_HOST_OBFUSCATED_RE.search(run_txt):
                errors.append(
                    f"{run_script_rel}: 检测到疑似拼接伪造主机审计日志模式"
                )
            lines = run_txt.splitlines()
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
        if m2 and m2.group(1) not in ("picorv32", "axi4_core"):
            pr_cores.add(m2.group(1))

    if maintainer_mode or not pr_cores:
        return [], sorted(pr_cores)

    # 当 PR 涉及参赛新核提交时，强制锁定只允许修改所属新核目录与 THIRD_PARTY_NOTICES.md（禁止提交自定义 flow/run_<core>.sh）
    violations: list[str] = []
    allowed_exact = {"THIRD_PARTY_NOTICES.md"}
    allowed_prefixes = tuple(f"cores/{c}/" for c in pr_cores)
    for f in norm_files:
        if f in allowed_exact or f.startswith(allowed_prefixes):
            continue
        if f.startswith("flow/"):
            violations.append(f"参赛核 PR 禁止新增或修改自定义运行脚本（请统一复用 flow/run_axi4_core.sh）: {f}")
        elif f.startswith(PROTECTED_PREFIXES):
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
