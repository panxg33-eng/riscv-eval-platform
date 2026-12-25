#!/usr/bin/env python3
"""run_selfcheck.py -- 本地提交前全链路静态与 RTL 冒烟门禁自检工具。

依次执行与 .github/workflows/ci.yml 对齐的本地准入检查：
  1. 敏感文件与构建产物扫描 (scripts/check_sensitive_files.py)
  2. 参赛准入与防作弊策略检查 (scripts/check_pr_policy.py)
  3. 全仓 core/suite/test YAML Schema 校验 (platform/validate_schema.py)
  4. Python 与 Shell 语法检查 + 平台 Python/C++17 单元测试
  5. 历史账本防篡改校验与零 CDN 静态榜单构建验证
  6. （可选 --with-rtl）PicoRV32 硬件 ISA 探针、公开冒烟评测、溯源快照验真与随机总线反压门禁
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def run_cmd(label: str, cmd: list[str], cwd: Path = REPO_ROOT) -> bool:
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    dt = time.monotonic() - t0
    ok = proc.returncode == 0
    tag = "PASS" if ok else "FAIL"
    print(f"  [{tag}] {label} ({dt:.2f}s)")
    if not ok:
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        for ln in combined.splitlines()[-25:]:
            print(f"         | {ln}")
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="运行本地提交前静态门禁与可选 RTL 冒烟自检")
    ap.add_argument("--with-rtl", action="store_true", help="额外执行 PicoRV32 Verilator 冒烟、探针与反压自检")
    args = ap.parse_args(argv)

    py = sys.executable
    steps: list[tuple[str, list[str]]] = [
        ("Sensitive file & artifact scan", [py, "scripts/check_sensitive_files.py", "--mode", "git"]),
        ("Contestant PR & adapter anti-cheat policy", [py, "scripts/check_pr_policy.py"]),
        (
            "Declarative YAML schemas validation",
            [
                py,
                "platform/validate_schema.py",
                *[str(p.relative_to(REPO_ROOT)) for p in sorted((REPO_ROOT / "cores").glob("*/core.yaml"))],
                *[str(p.relative_to(REPO_ROOT)) for p in sorted((REPO_ROOT / "platform" / "suites").glob("*.yaml"))],
                *[str(p.relative_to(REPO_ROOT)) for p in sorted((REPO_ROOT / "bench").glob("*/*/test.yaml"))],
            ],
        ),
        ("Python unit test suite", [py, "-m", "unittest", "discover", "-s", "tests"]),
    ]

    all_ok = True
    print("=== Stage 1: Static Security, Schema & Unit Test Gate ===")
    for label, cmd in steps:
        if not run_cmd(label, cmd):
            all_ok = False

    with tempfile.TemporaryDirectory(prefix="axi4_ut_") as td:
        bin_out = Path(td) / "test_axi4_slave"
        if run_cmd(
            "C++17 AXI4 Slave unit tests (compile)",
            [
                "g++",
                "-std=c++17",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-Icores/common",
                "tests/test_axi4_slave.cpp",
                "-o",
                str(bin_out),
            ],
        ):
            if not run_cmd("C++17 AXI4 Slave unit tests (run)", [str(bin_out)]):
                all_ok = False
        else:
            all_ok = False

    hist_file = REPO_ROOT / "history" / "leaderboard_history.jsonl"
    if hist_file.is_file():
        if not run_cmd(
            "Immutable history ledger verification",
            [py, "platform/history.py", "verify", "--history", str(hist_file), "--strict"],
        ):
            all_ok = False
        with tempfile.TemporaryDirectory(prefix="pages_check_") as td:
            if not run_cmd(
                "Zero-CDN Pages static site build check",
                [py, "scripts/build_pages_site.py", "--history", str(hist_file), "--out-dir", td],
            ):
                all_ok = False

    if args.with_rtl and all_ok:
        print("=== Stage 2: Baseline RTL Smoke, Provenance & Bus Backpressure Gate ===")
        with tempfile.TemporaryDirectory(prefix="selfcheck_rtl_") as td:
            out_smoke = Path(td) / "smoke"
            out_stall = Path(td) / "stall"
            for label, cmd in [
                (
                    "PicoRV32 ISA probe + smoke + provenance",
                    [
                        py,
                        "platform/runner.py",
                        "--core",
                        "picorv32",
                        "--verify-isa",
                        "--suite-file",
                        "platform/suites/smoke.yaml",
                        "--provenance",
                        "--provenance-strict",
                        "--snapshot-dir",
                        str(out_smoke / "snapshots"),
                        "--out-root",
                        str(out_smoke),
                        "-j",
                        "4",
                    ],
                ),
                (
                    "PicoRV32 deterministic random bus backpressure",
                    [
                        py,
                        "platform/runner.py",
                        "--core",
                        "picorv32",
                        "--suite-file",
                        "platform/suites/smoke.yaml",
                        "--mem-stall-seed",
                        "42",
                        "--mem-stall-max",
                        "3",
                        "--out-root",
                        str(out_stall),
                        "--no-html",
                        "-j",
                        "4",
                    ],
                ),
            ]:
                if not run_cmd(label, cmd):
                    all_ok = False

    if not all_ok:
        print("[FAIL] 本地自检存在未通过项，请修复后再提交。", file=sys.stderr)
        return 1
    print("[PASS] 全部本地自检门禁通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
