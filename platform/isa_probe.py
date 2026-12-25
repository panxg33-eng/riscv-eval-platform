#!/usr/bin/env python3
"""platform/isa_probe.py -- RISC-V 硬件 ISA 自动探针与 core.yaml 一致性校验器

功能：
  1. 向被测处理器核（DUT）下发零依赖裸机硬件探针 firmware（platform/probes/isa_probe/isa_probe.c），
     通过真实执行各扩展的原始机器码（.word/.half）检测硬件真实支持的扩展集合：
       I / M / C / Zicsr / Zifencei / Zicntr / A / B / F 以及 M-mode 特权与 misa CSR；
  2. 双模式自动适配所有 RISC-V 核：
     - TRAP_SAFE 快速路径：对支持 M-mode 异常恢复的核（Ibex / NEORV32 等），单次仿真完成全扩展探测；
     - ISOLATED 隔离微探针路径：对无 M-mode 异常句柄的极简核（PicoRV32 / 学生自研单周期核等），
       自动并行下发单扩展隔离微探针，通过合法执行 vs 硬件非法指令 trap 精确判定每个扩展；
  3. 自动将硬件实测结果与 cores/<core>/core.yaml 声明的 isa.extensions / isa.priv_modes 交叉核验：
     - VERIFIED        : 硬件实测与 core.yaml 完全一致；
     - WARN_UNDECLARED : core.yaml 声明的扩展全部真实存在，但硬件额外支持未声明扩展（如软件消融配置）；
     - FAIL_MISMATCH   : 存在虚报扩展或特权级（core.yaml 声明支持但硬件实测不支持）——门禁拦截！
  4. 输出结构化 JSON 报告 build/<core>/isa_probe.json，供 runner.py 与 report.py 自动嵌入排行榜与公平性契约。

用法示例：
  python3 platform/isa_probe.py --core ibex
  python3 platform/isa_probe.py --core all
  python3 platform/isa_probe.py --core ibex_rv32i --core-yaml /tmp/fake_core.yaml
  python3 platform/isa_probe.py --core ibex --strict
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PLATFORM_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLATFORM_DIR.parent
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

from runner import (  # noqa: E402
    CoreConfig,
    derive_isa_base,
    derive_isa_profile,
    discover_all_cores,
    load_core_config,
    safe_rel,
)
from sandbox import (  # noqa: E402
    DEFAULT_SANDBOX_IMAGE,
    SandboxConfig,
    run_test_in_docker_sandbox,
    validate_core_env,
    verify_sandbox_ready,
)

PROBE_DIR = PLATFORM_DIR / "probes" / "isa_probe"

# 探针检测顺序（覆盖 core.schema.json 支持的主流 RV32 扩展）
PROBED_EXTENSIONS = ("I", "M", "C", "Zicsr", "Zifencei", "Zicntr", "A", "B", "F")
PROBED_EXT_TARGETS = [
    ("I", "PROBE_TARGET_I"),
    ("M", "PROBE_TARGET_M"),
    ("C", "PROBE_TARGET_C"),
    ("Zicsr", "PROBE_TARGET_ZICSR"),
    ("Zifencei", "PROBE_TARGET_ZIFENCEI"),
    ("Zicntr", "PROBE_TARGET_ZICNTR"),
    ("A", "PROBE_TARGET_A"),
    ("B", "PROBE_TARGET_B"),
    ("F", "PROBE_TARGET_F"),
]

EXT_LINE_RE = re.compile(r"^PROBE_EXT\s+([A-Za-z0-9_]+)=([01])(?:\s+detail=(\S+))?", re.M)
PRIV_LINE_RE = re.compile(r"^PROBE_PRIV\s+([A-Za-z0-9_]+)=([01])(?:\s+detail=(\S+))?", re.M)
MISA_LINE_RE = re.compile(r"^MISA_RAW=(0x[0-9A-Fa-f]+|UNREADABLE)", re.M)


def decode_misa_bits(misa_hex: str | None) -> list[str]:
    """解析标准 RISC-V misa CSR 低 26 位扩展位图（A=bit0 .. Z=bit25）。"""
    if not misa_hex or not misa_hex.lower().startswith("0x"):
        return []
    val = int(misa_hex, 16)
    exts = []
    for idx in range(26):
        if (val >> idx) & 1:
            exts.append(chr(ord("A") + idx))
    return exts


def _run_probe_once(
    core_cfg: CoreConfig,
    out_root: Path,
    extra_cflag: str,
    max_cycles: int = 500000,
    timeout_s: float = 60.0,
    sandbox_cfg: SandboxConfig | None = None,
) -> tuple[int, str, str]:
    """调用 core.yaml 声明的 run_script 以纯 rv32i_zicsr 编译并运行一次探针（支持 Docker 断网只读沙箱）。"""
    safe_core_env = validate_core_env(core_cfg.env)
    use_docker_sandbox = sandbox_cfg is not None and sandbox_cfg.mode == "docker"

    env = os.environ.copy()
    for stale_key in (
        "LOAD_DATA", "DUMP_MEM", "EXTRA_CFLAGS", "CM_ITERS", "EMBENCH_GSF",
        "WAVE", "WAVE_FILE", "MEM_LATENCY", "MEM_STALL_SEED", "MEM_STALL_MAX",
        "ARCH", "OPT", "OUT_ROOT",
    ):
        env.pop(stale_key, None)
    for ek, ev in safe_core_env.items():
        env[ek] = ev
    env["OUT_ROOT"] = str(out_root)
    env["CORE_NAME"] = core_cfg.name
    env["CORE_LOG_FILE"] = core_cfg.log_file
    env["ARCH"] = "rv32i_zicsr"
    env["OPT"] = "O1"
    env["IBEX_TRACE"] = "0"
    env["EXTRA_CFLAGS"] = extra_cflag

    probe_out_dir = out_root / "isa_probe"
    if probe_out_dir.exists():
        shutil.rmtree(probe_out_dir, ignore_errors=True)
    out_root.mkdir(parents=True, exist_ok=True)

    if use_docker_sandbox:
        assert sandbox_cfg is not None
        sres = run_test_in_docker_sandbox(
            cfg=sandbox_cfg,
            repo_root=REPO_ROOT,
            run_script=core_cfg.run_script,
            test_dir=PROBE_DIR,
            test_name="isa_probe",
            scaled_cycles=max_cycles,
            work_out_root=out_root,
            core_name=core_cfg.name,
            core_env=core_cfg.env,
            exec_env=env,
            timeout_s=timeout_s,
        )
        rc = sres.returncode
        sim_out = (sres.stdout or "") + "\n" + (sres.stderr or "")
        if sres.violation_reason:
            sim_out = f"{sres.violation_reason}\n{sim_out}"
        elif sres.timed_out:
            sim_out = f"wall-clock timeout > {timeout_s:.1f}s (sandbox)\n{sim_out}"
    else:
        try:
            proc = subprocess.run(
                ["bash", str(core_cfg.run_script), str(PROBE_DIR), str(max_cycles)],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            rc = proc.returncode
            sim_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        except subprocess.TimeoutExpired as exc:
            rc = 124
            out_s = exc.stdout if isinstance(exc.stdout, str) else ""
            err_s = exc.stderr if isinstance(exc.stderr, str) else ""
            sim_out = f"wall-clock timeout > {timeout_s:.1f}s\n{out_s}\n{err_s}"

    log_path = out_root / "isa_probe" / "run" / core_cfg.log_file
    uart_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    return rc, uart_text, sim_out


def _parse_probe_uart(uart_text: str) -> tuple[dict[str, bool], dict[str, str], dict[str, bool], str | None]:
    ext_res: dict[str, bool] = {}
    ext_detail: dict[str, str] = {}
    priv_res: dict[str, bool] = {}
    for m in EXT_LINE_RE.finditer(uart_text):
        ext_res[m.group(1)] = m.group(2) == "1"
        ext_detail[m.group(1)] = m.group(3) or ""
    for m in PRIV_LINE_RE.finditer(uart_text):
        priv_res[m.group(1)] = m.group(2) == "1"
    m_misa = MISA_LINE_RE.search(uart_text)
    misa_raw = m_misa.group(1) if (m_misa and m_misa.group(1).startswith("0x")) else None
    return ext_res, ext_detail, priv_res, misa_raw


def run_hardware_isa_probe(
    core_cfg: CoreConfig,
    force_isolated: bool = False,
    jobs: int = 4,
    strict: bool = False,
    out_json: Path | None = None,
    sandbox_cfg: SandboxConfig | None = None,
) -> dict[str, Any]:
    """对单个处理器核执行硬件 ISA 探测并与 core.yaml 声明交叉比对。"""
    if sandbox_cfg is not None:
        sandbox_cfg.validate()
    validate_core_env(core_cfg.env)

    t0 = time.monotonic()
    probe_work_root = (
        (out_json.parent / "_isa_probe")
        if out_json is not None
        else (REPO_ROOT / "build" / core_cfg.name / "_isa_probe")
    )
    probe_work_root.mkdir(parents=True, exist_ok=True)

    probe_mode = "TRAP_SAFE"
    ext_results: dict[str, bool] = {}
    ext_details: dict[str, str] = {}
    priv_results: dict[str, bool] = {}
    misa_raw: str | None = None

    use_trap_safe = (not force_isolated) and ("M" in core_cfg.priv_modes)
    trap_safe_ok = False
    if use_trap_safe:
        rc, uart_text, _ = _run_probe_once(
            core_cfg,
            probe_work_root / "all_trap",
            "-DPROBE_TARGET_ALL_TRAP=1",
            sandbox_cfg=sandbox_cfg,
        )
        if rc == 0 and "RESULT: PASS" in uart_text:
            ext_results, ext_details, priv_results, misa_raw = _parse_probe_uart(uart_text)
            if len(ext_results) >= len(PROBED_EXTENSIONS):
                trap_safe_ok = True

    if not trap_safe_ok:
        probe_mode = "ISOLATED"

        def _probe_single(label: str, macro: str, is_priv: bool = False) -> tuple[str, bool, str, bool]:
            sub_root = probe_work_root / f"iso_{label.lower()}"
            rc, uart_text, sim_out = _run_probe_once(
                core_cfg,
                sub_root,
                f"-D{macro}=1",
                sandbox_cfg=sandbox_cfg,
            )
            if rc == 0 and "RESULT: PASS" in uart_text:
                er, ed, pr, _ = _parse_probe_uart(uart_text)
                if is_priv:
                    return label, bool(pr.get(label, False)), "mtvec_rw" if pr.get(label) else "failed", True
                return label, bool(er.get(label, False)), ed.get(label, "ok"), False
            # 非零退出通常意味着非法指令触发硬件 trap（如 PICORV32_TRAP）
            reason = "hw_trap"
            if "PICORV32_TRAP" in sim_out:
                reason = "picorv32_trap"
            elif rc != 0:
                reason = f"sim_exit_{rc}"
            return label, False, reason, is_priv

        work_items: list[tuple[str, str, bool]] = [(ext, macro, False) for ext, macro in PROBED_EXT_TARGETS]
        work_items.append(("M", "PROBE_TARGET_PRIV_M", True))

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(jobs, len(work_items)))) as pool:
            futs = [pool.submit(_probe_single, lbl, mac, isp) for lbl, mac, isp in work_items]
            for fut in concurrent.futures.as_completed(futs):
                lbl, ok, detail, is_priv = fut.result()
                if is_priv:
                    priv_results[lbl] = ok
                else:
                    ext_results[lbl] = ok
                    ext_details[lbl] = detail

    # 整理实测集合与声明集合（仅针对探针覆盖的扩展范围做交集校验）
    probed_set = set(PROBED_EXTENSIONS)
    detected_exts = sorted(ext for ext in PROBED_EXTENSIONS if ext_results.get(ext, False))
    declared_exts_all = sorted(core_cfg.isa_extensions)
    declared_probed = set(declared_exts_all) & probed_set
    detected_set = set(detected_exts)

    declared_but_missing = sorted(declared_probed - detected_set)
    detected_but_undeclared = sorted(detected_set - declared_probed)

    # misa 位图解析与交叉核验（含 S/U 特权位及单字母标准扩展 I/M/C/A/B/F）
    misa_letters = decode_misa_bits(misa_raw)
    misa_letter_set = set(misa_letters)

    detected_priv_m = bool(priv_results.get("M", False))
    detected_priv_modes: list[str] = []
    if detected_priv_m:
        detected_priv_modes.append("M")
        # 按 RISC-V 特权规范，misa bit18(S) / bit20(U) 指示硬件实现的 S/U 特权模式
        if "S" in misa_letter_set:
            detected_priv_modes.append("S")
        if "U" in misa_letter_set:
            detected_priv_modes.append("U")

    declared_priv_set = set(core_cfg.priv_modes)
    detected_priv_set = set(detected_priv_modes)
    priv_order = ("M", "S", "U")
    priv_declared_but_missing = [pm for pm in priv_order if pm in declared_priv_set and pm not in detected_priv_set]
    priv_detected_but_undeclared = [pm for pm in priv_order if pm in detected_priv_set and pm not in declared_priv_set]

    priv_mismatch: list[str] = []
    for pm in priv_declared_but_missing:
        src = "ecall/mtvec probe" if pm == "M" else f"misa.{pm}=0"
        priv_mismatch.append(f"{pm} (declared in core.yaml, not supported by HW: {src})")
    for pm in priv_detected_but_undeclared:
        src = "ecall/mtvec probe" if pm == "M" else f"misa.{pm}=1"
        priv_mismatch.append(f"{pm} (supported by HW via {src}, undeclared in core.yaml)")

    misa_check: dict[str, Any] | None = None
    if misa_raw:
        single_probed = {"I", "M", "C", "A", "B", "F"}
        misa_in_scope = sorted(misa_letter_set & single_probed)
        hw_in_scope = sorted(detected_set & single_probed)
        misa_priv_bits = [pm for pm in ("S", "U") if pm in misa_letter_set]
        misa_check = {
            "misa_raw": misa_raw,
            "misa_all_bits": misa_letters,
            "misa_std_in_scope": misa_in_scope,
            "hw_exec_in_scope": hw_in_scope,
            "misa_priv_bits": misa_priv_bits,
            "consistent": misa_in_scope == hw_in_scope,
        }

    # 判定最终结论：任何虚报扩展或虚报特权模式 (M/S/U) 均判 FAIL_MISMATCH 强制拦截
    over_claim = bool(declared_but_missing) or bool(priv_declared_but_missing)
    under_claim = bool(detected_but_undeclared) or bool(priv_detected_but_undeclared)
    if over_claim:
        status = "FAIL_MISMATCH"
    elif under_claim:
        status = "FAIL_MISMATCH" if strict else "WARN_UNDECLARED"
    else:
        status = "VERIFIED"

    detected_base = derive_isa_base(core_cfg.xlen, detected_set)
    detected_profile = derive_isa_profile(core_cfg.xlen, detected_set, detected_priv_modes)
    wall_s = round(time.monotonic() - t0, 2)

    report: dict[str, Any] = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "core": core_cfg.name,
        "display_name": core_cfg.display_name,
        "core_yaml": safe_rel(core_cfg.yaml_path),
        "probe_mode": probe_mode,
        "sandbox": sandbox_cfg.to_dict() if sandbox_cfg is not None else {"mode": "none"},
        "wall_s": wall_s,
        "status": status,
        "strict": strict,
        "declared_extensions": declared_exts_all,
        "detected_extensions": detected_exts,
        "declared_priv_modes": core_cfg.priv_modes,
        "detected_priv_modes": detected_priv_modes,
        "declared_profile": core_cfg.isa_profile,
        "detected_base": detected_base,
        "detected_profile": detected_profile,
        "declared_but_missing": declared_but_missing,
        "detected_but_undeclared": detected_but_undeclared,
        "priv_declared_but_missing": priv_declared_but_missing,
        "priv_detected_but_undeclared": priv_detected_but_undeclared,
        "priv_mismatch": priv_mismatch,
        "misa_raw": misa_raw,
        "misa_check": misa_check,
        "probe_matrix": [
            {
                "extension": ext,
                "declared": ext in core_cfg.isa_extensions,
                "detected": bool(ext_results.get(ext, False)),
                "detail": ext_details.get(ext, ""),
                "verdict": (
                    "MATCH"
                    if (ext in core_cfg.isa_extensions) == bool(ext_results.get(ext, False))
                    else ("MISSING_IN_HW" if ext in core_cfg.isa_extensions else "UNDECLARED_IN_YAML")
                ),
            }
            for ext in PROBED_EXTENSIONS
        ],
    }

    target_json = out_json if out_json is not None else (REPO_ROOT / "build" / core_cfg.name / "isa_probe.json")
    target_json.parent.mkdir(parents=True, exist_ok=True)
    target_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return report


def print_probe_report(rep: dict[str, Any]) -> None:
    st = rep["status"]
    icon = "✅" if st == "VERIFIED" else ("⚠️" if st == "WARN_UNDECLARED" else "❌")
    print(
        f"\n=== ISA HARDWARE PROBE: {rep['core']} ({rep['display_name']}) "
        f"[mode={rep['probe_mode']} | wall={rep['wall_s']:.2f}s] ==="
    )
    decl_priv = "/".join(rep["declared_priv_modes"]) + "-mode" if rep["declared_priv_modes"] else "无特权"
    det_priv = "/".join(rep["detected_priv_modes"]) + "-mode" if rep["detected_priv_modes"] else "无特权"
    print(f"  core.yaml 声明 : Profile={rep['declared_profile']} ({decl_priv})  exts={','.join(rep['declared_extensions'])}")
    print(f"  硬件实测结果   : Profile={rep['detected_profile']} ({det_priv})  exts={','.join(rep['detected_extensions'])}")
    if rep.get("misa_raw"):
        mc = rep.get("misa_check") or {}
        print(
            f"  misa CSR 核验  : {rep['misa_raw']} (bits={','.join(mc.get('misa_all_bits', []))}) "
            f"-> {'与实测一致' if mc.get('consistent') else '⚠️ 与实测存在差异'}"
        )
    print(f"  {'Ext':<10} {'core.yaml':<11} {'HW Probe':<11} {'Detail':<18} Verdict")
    print("  " + "-" * 64)
    for row in rep["probe_matrix"]:
        d_s = "YES" if row["declared"] else "no"
        h_s = "SUPPORTED" if row["detected"] else "no"
        v_s = row["verdict"]
        print(f"  {row['extension']:<10} {d_s:<11} {h_s:<11} {row['detail']:<18} {v_s}")
    print("  " + "-" * 64)
    if rep["declared_but_missing"]:
        print(f"  ❌ 虚报/硬件缺失扩展: {', '.join(rep['declared_but_missing'])}")
    if rep["detected_but_undeclared"]:
        print(f"  ℹ️ 硬件额外支持(未在 core.yaml 声明): {', '.join(rep['detected_but_undeclared'])}")
    if rep["priv_mismatch"]:
        print(f"  ⚠️ 特权模式差异: {'; '.join(rep['priv_mismatch'])}")
    print(f"  {icon} 综合判定: {st}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="RISC-V 硬件 ISA 自动探针与 core.yaml 一致性校验器")
    ap.add_argument(
        "--core",
        default="picorv32",
        help="待探测核名（逗号分隔，或填 all 探测全仓 cores/*/core.yaml，默认 picorv32）",
    )
    ap.add_argument("--core-yaml", type=Path, default=None, help="可选：指定替代 core.yaml 进行一致性校验测试")
    ap.add_argument("--isolated", action="store_true", help="强制使用隔离单扩展微探针模式")
    ap.add_argument("--strict", action="store_true", help="严格模式：硬件存在未声明扩展也判 FAIL_MISMATCH")
    ap.add_argument("-j", "--jobs", type=int, default=4, help="隔离微探针并行数（默认 4）")
    ap.add_argument("-o", "--output", type=Path, default=None, help="单核模式自定义 JSON 输出路径")
    ap.add_argument(
        "--sandbox",
        choices=("none", "docker"),
        default="none",
        help="执行隔离模式：none（本机直接运行）或 docker（断网只读限额 Docker 沙箱）",
    )
    ap.add_argument(
        "--sandbox-image",
        default=DEFAULT_SANDBOX_IMAGE,
        help=f"Docker 沙箱镜像名（默认 {DEFAULT_SANDBOX_IMAGE}）",
    )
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
    if sandbox_cfg.mode == "docker":
        sb_ok, sb_info = verify_sandbox_ready(sandbox_cfg)
        if not sb_ok:
            print(f"[ERROR] Docker 沙箱不可用: {sb_info}", file=sys.stderr)
            return 1
        print(
            f"[INFO] 硬件 ISA 探针 Docker 沙箱隔离已启用 ({sb_info}): --network=none --read-only "
            f"cpus={sandbox_cfg.cpus} mem={sandbox_cfg.normalized_memory}"
        )

    if args.core.strip().lower() == "all":
        core_names = discover_all_cores(include_ablation=True)
    else:
        core_names = [x.strip() for x in args.core.split(",") if x.strip()]

    if args.core_yaml and len(core_names) != 1:
        print("[ERROR] --core-yaml 仅支持单核调用", file=sys.stderr)
        return 1

    any_fail = False
    for cn in core_names:
        try:
            cfg = load_core_config(cn, core_yaml_override=args.core_yaml)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        out_path = args.output if (args.output and len(core_names) == 1) else None
        try:
            rep = run_hardware_isa_probe(
                cfg,
                force_isolated=args.isolated,
                jobs=args.jobs,
                strict=args.strict,
                out_json=out_path,
                sandbox_cfg=sandbox_cfg,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(f"[ERROR] 硬件 ISA 自动探针执行失败 ({cfg.name}): {exc}", file=sys.stderr)
            return 1
        print_probe_report(rep)
        if rep["status"] == "FAIL_MISMATCH":
            any_fail = True

    return 1 if any_fail else 0


if __name__ == "__main__":
    sys.exit(main())
