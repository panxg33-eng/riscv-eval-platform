#!/usr/bin/env python3
"""scripts/detect_ci_targets.py -- CI 变更路径分析器（按需触发 gate-rtl-smoke 与 PR/合入核检测）

职责：
  1. 根据 GitHub Actions 事件类型（push / pull_request / workflow_dispatch）与变更文件路径，
     决定是否需要运行平台公共基线冒烟 `gate-rtl-smoke`（PicoRV32 + Verilator）：
       - `workflow_dispatch`：留空或指定 `picorv32` 时触发，手动指定其他核时跳过重复冒烟；
       - `pull_request` / `push`：按变更路径精准判定——仅当改动触及平台公共代码/测试库/底座/CI/单测/PicoRV32 时触发；
         纯新增/修改或合入单个参赛核（仅改 `cores/<新核>/`、`flow/run_<新核>.sh`、`THIRD_PARTY_NOTICES.md` 或文档）
         跳过重复的 PicoRV32 冒烟，直接执行对应的 `gate-pr-core`；
         当 `push` 为首次初始化推送或无法解析 `before..HEAD` 差异时，安全回退为执行 PicoRV32 基线冒烟。
  2. 检测 PR、合入 main 的 push 或手动触发涉及的新核/修改核，核验其 `core.yaml`、`adapter/build_sim.sh`、`run_script` 与
     `source.upstream` 完整性，输出 `has_cores` 与 `cores` JSON 矩阵供 `gate-pr-core` 使用。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

# 触及以下任意路径前缀或文件时，必须执行 gate-rtl-smoke（PicoRV32 平台基线冒烟）
SMOKE_TRIGGER_PREFIXES = (
    "platform/",
    "bench/",
    "cores/common/",
    "cores/picorv32/",
    "docker/",
    "scripts/",
    "tests/",
    ".github/",
)
SMOKE_TRIGGER_FILES = {
    "flow/run_picorv32.sh",
    "flow/run_axi4_core.sh",
    "requirements.txt",
}


def is_smoke_trigger_path(rel_path: str) -> bool:
    """判断单个仓库相对路径是否属于需要触发平台公共冒烟（PicoRV32）的范围。"""
    norm = rel_path.replace("\\", "/").lstrip("./")
    if norm in SMOKE_TRIGGER_FILES:
        return True
    return any(norm.startswith(prefix) for prefix in SMOKE_TRIGGER_PREFIXES)


def _git_pr_changed_files(repo_root: Path, base_ref: str) -> list[str] | None:
    """获取 PR 相对 origin/<base_ref> 的变更文件列表；若 git diff 失败则返回 None 以便安全回退。"""
    subprocess.run(
        ["git", "fetch", "--no-tags", "--depth=1", "origin", base_ref],
        cwd=repo_root,
        check=False,
    )
    proc = subprocess.run(
        ["git", "diff", "--name-only", f"origin/{base_ref}...HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _git_push_changed_files(repo_root: Path, push_before: str) -> list[str] | None:
    """获取 push 事件相对 push_before 的变更文件列表；首次推送或无法解析时返回 None 以便安全回退。"""
    before = (push_before or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", before) or before == "0" * 40:
        return None
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{before}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if exists.returncode != 0:
        subprocess.run(
            ["git", "fetch", "--no-tags", "--depth=1", "origin", before],
            cwd=repo_root,
            capture_output=True,
            check=False,
        )
    proc = subprocess.run(
        ["git", "diff", "--name-only", f"{before}..HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def detect_ci_targets(
    repo_root: Path,
    event: str,
    base_ref: str = "",
    manual_core: str = "",
    changed_files: list[str] | None = None,
    push_before: str = "",
) -> dict[str, Any]:
    """计算 CI 门禁输出：need_smoke、has_cores、cores、notes 与 smoke_reason。"""
    event = (event or "").strip()
    base_ref = (base_ref or "").strip()
    manual_core = (manual_core or "").strip()
    push_before = (push_before or "").strip()

    candidates: list[str] = []
    notes: list[str] = []
    need_smoke = True
    smoke_reason = "默认执行基线冒烟"

    if event == "workflow_dispatch":
        if manual_core and not re.fullmatch(r"[a-z0-9][a-z0-9_]*", manual_core):
            raise ValueError(f"非法的手动指定处理器核标识 manual_core={manual_core!r}（仅允许小写字母、数字与下划线）")
        if not manual_core or manual_core == "picorv32":
            need_smoke = True
            smoke_reason = "手动触发未指定其他核（或显式指定 picorv32），执行默认 PicoRV32 基线冒烟"
            if manual_core == "picorv32":
                notes.append("- 手动指定 `picorv32`：由默认基线任务 `gate-rtl-smoke` 执行，无需重复触发。")
        else:
            need_smoke = False
            smoke_reason = f"手动指定单核 `{manual_core}`，跳过重复的 PicoRV32 基线冒烟，仅执行 `gate-pr-core`"
            candidates.append(manual_core)
    elif event in ("pull_request", "push"):
        diff_files = changed_files
        if diff_files is None:
            if event == "pull_request" and base_ref:
                diff_files = _git_pr_changed_files(repo_root, base_ref)
            elif event == "push" and push_before:
                diff_files = _git_push_changed_files(repo_root, push_before)

        evt_label = "PR" if event == "pull_request" else "Push"
        if diff_files is None:
            need_smoke = True
            smoke_reason = f"无法获取 {evt_label} diff 文件清单（或首次初始化推送），安全回退为执行 PicoRV32 基线冒烟"
        else:
            smoke_hits = [f for f in diff_files if is_smoke_trigger_path(f)]
            if smoke_hits:
                need_smoke = True
                sample = ", ".join(f"`{p}`" for p in smoke_hits[:3])
                more = f" 等 {len(smoke_hits)} 个文件" if len(smoke_hits) > 3 else ""
                smoke_reason = f"{evt_label} 触及平台公共/基线路径（{sample}{more}），执行 PicoRV32 基线冒烟"
            else:
                need_smoke = False
                smoke_reason = f"{evt_label} 未触及平台公共代码/测试库/底座/PicoRV32，按需跳过重复的 PicoRV32 基线冒烟"

            found: set[str] = set()
            for line in diff_files:
                norm = line.replace("\\", "/").lstrip("./")
                m1 = re.match(r"^cores/([a-z0-9][a-z0-9_]*)/", norm)
                if m1 and m1.group(1) != "common":
                    found.add(m1.group(1))
                m2 = re.match(r"^flow/run_([a-z0-9][a-z0-9_]*)\.sh$", norm)
                if m2 and m2.group(1) != "axi4_core":
                    found.add(m2.group(1))
            for c in sorted(found):
                if c == "picorv32":
                    notes.append("- 检测到 `picorv32` 改动：已由基线门禁 `gate-rtl-smoke` 覆盖。")
                    continue
                candidates.append(c)
    else:
        need_smoke = True
        smoke_reason = f"`{event or 'unknown'}` 事件默认执行 PicoRV32 基线冒烟以守护主干"

    notes.insert(0, f"- **基线冒烟判定 (`need_smoke={str(need_smoke).lower()}`)**：{smoke_reason}。")

    runnable: list[str] = []
    for core in candidates:
        yaml_path = repo_root / "cores" / core / "core.yaml"
        build_sh = repo_root / "cores" / core / "adapter" / "build_sim.sh"
        rtl_flist = repo_root / "cores" / core / "adapter" / "rtl_files.f"
        if not yaml_path.is_file():
            notes.append(f"- `{core}`：缺少 `cores/{core}/core.yaml`，跳过云端仿真。")
            continue
        doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        run_script_rel = str(doc.get("sim", {}).get("run_script", "")).strip()
        run_script = repo_root / run_script_rel if run_script_rel else Path("__missing__")
        upstream = str(doc.get("source", {}).get("upstream", "")).strip().split()
        upstream_url = upstream[0] if upstream else ""

        missing = []
        if not build_sh.is_file() and not rtl_flist.is_file():
            missing.append(f"cores/{core}/adapter/rtl_files.f（或 build_sim.sh）")
        if not run_script_rel or not run_script.is_file():
            missing.append(run_script_rel or "sim.run_script")
        if not upstream_url.startswith(("http://", "https://")):
            missing.append("合法的 source.upstream URL")

        if missing:
            notes.append(
                f"- `{core}`：已通过 `core.yaml` Schema 校验；暂缺 {', '.join(missing)}，"
                "跳过云端自动 RTL 仿真（档位 1 交接或适配层尚未补齐）。"
            )
        else:
            runnable.append(core)
            notes.append(
                f"- `{core}`：已具备完整适配层与运行脚本，将自动拉取 `{upstream_url}` 并在云端执行 RTL 仿真测试。"
            )

    return {
        "need_smoke": need_smoke,
        "has_cores": bool(runnable),
        "cores": runnable if runnable else ["__none__"],
        "runnable_cores": runnable,
        "smoke_reason": smoke_reason,
        "notes": notes,
    }


def main() -> int:
    repo_root = Path.cwd().resolve()
    res = detect_ci_targets(
        repo_root=repo_root,
        event=os.environ.get("EVENT_NAME", ""),
        base_ref=os.environ.get("BASE_REF", ""),
        manual_core=os.environ.get("MANUAL_CORE", ""),
        push_before=os.environ.get("PUSH_BEFORE", ""),
    )

    need_smoke_str = "true" if res["need_smoke"] else "false"
    has_cores_str = "true" if res["has_cores"] else "false"
    matrix_json = json.dumps(res["cores"])

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with Path(gh_out).open("a", encoding="utf-8") as f:
            f.write(f"need_smoke={need_smoke_str}\n")
            f.write(f"has_cores={has_cores_str}\n")
            f.write(f"cores={matrix_json}\n")

    print(f"[INFO] need_smoke={need_smoke_str} has_cores={has_cores_str} cores={matrix_json}")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if res["notes"] and summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as sf:
            sf.write("## PR / 手动核变更与路径触发判定结果\n\n")
            sf.write("\n".join(res["notes"]) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
