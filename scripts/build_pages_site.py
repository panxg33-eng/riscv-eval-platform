#!/usr/bin/env python3
"""scripts/build_pages_site.py -- 基于不可变历史账本构建零 CDN GitHub Pages 静态榜单站点

功能：
  1. 严格验真 history/leaderboard_history.jsonl（Schema + 自校验摘要 + 防篡改哈希链 + 防泄密卫生）；
  2. 可选附加一份新生成的 results.json / compare_*.json 到隔离临时副本（用于 CI 预览而不污染 Git 工作区）；
  3. 调用 platform/report.py (--from-history) 渲染零外部 CDN 的 site/index.html（内含主排行榜 + 「历史演进」SVG 趋势折线图与任意双版本回归 Diff）；
  4. 同步产出 site/leaderboard_history.jsonl、site/history_payload.json 与 site/.nojekyll，并对 HTML 零 CDN 与内嵌 JS 语法做强制自检。

示例用法：
  python3 scripts/build_pages_site.py --out-dir build/pages_site
  python3 scripts/build_pages_site.py --history history/leaderboard_history.jsonl --out-dir _site --prefer-compare
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLATFORM_DIR = REPO_ROOT / "platform"
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

import history  # noqa: E402
import report  # noqa: E402


def verify_static_html(html_path: Path, *, check_node_js: bool = True) -> None:
    """核验生成的静态页面零外部 CDN、内嵌 JSON 合法且所有内联 JS 通过 node --check。"""
    text = html_path.read_text(encoding="utf-8")
    if re.search(r"<(script|link)[^>]*(src|href)=[\"']https?://", text, re.I):
        raise ValueError(f"检测到外部 CDN 资源引用: {html_path}")
    script_tags = re.findall(r"<script([^>]*)>(.*?)</script>", text, re.S | re.I)
    js_blocks: list[str] = []
    json_blocks = 0
    for attrs, body in script_tags:
        if re.search(r'type=["\']application/json["\']', attrs, re.I):
            payload = json.loads(body)
            if not isinstance(payload, dict) or not payload.get("history"):
                raise ValueError("内嵌 JSON 缺少 history 负载段")
            json_blocks += 1
        else:
            js_blocks.append(body)
    if json_blocks < 1 or not js_blocks:
        raise ValueError(f"未在 {html_path} 中找到完整的内嵌 JSON / JS 代码块")

    if check_node_js and shutil.which("node"):
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write("\n".join(js_blocks))
            js_tmp = Path(tf.name)
        try:
            proc = subprocess.run(["node", "--check", str(js_tmp)], capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise ValueError(f"内联 JS 语法检查失败:\n{proc.stderr or proc.stdout}")
        finally:
            js_tmp.unlink(missing_ok=True)


def build_pages_site(
    *,
    history_path: Path = history.DEFAULT_HISTORY_PATH,
    out_dir: Path = REPO_ROOT / "build" / "pages_site",
    coverage_path: Path | None = None,
    dynamic_profile_path: Path | None = None,
    audience: str = "contestant",
    prefer_compare: bool = True,
    snapshot_selector: str = "latest",
    title: str | None = None,
    strict_verify: bool = True,
    append_preview_json: Path | None = None,
    preview_label: str | None = None,
) -> dict[str, object]:
    """构建完整静态榜单站点并返回构建摘要。"""
    with tempfile.TemporaryDirectory(prefix="riscv_pages_stage_") as stage_tmp:
        stage_hist = Path(stage_tmp) / "leaderboard_history.jsonl"
        if history_path.is_file():
            ok, checks = history.verify_history(history_path, strict=strict_verify)
            if not ok:
                failed = [f"{c['check']}: {c['detail']}" for c in checks if c["status"] == "FAIL"]
                raise ValueError("历史账本验真失败，中止静态榜单发布:\n  - " + "\n  - ".join(failed))
            shutil.copy2(history_path, stage_hist)
        elif append_preview_json is None:
            raise FileNotFoundError(f"历史账本不存在且未指定 --append-preview-json: {history_path}")

        if append_preview_json is not None:
            history.record_snapshot(
                input_path=append_preview_json.resolve(),
                history_path=stage_hist,
                label=preview_label,
                skip_if_unchanged=True,
                provenance_dir=append_preview_json.resolve().parent,
            )
            ok2, checks2 = history.verify_history(stage_hist, strict=strict_verify)
            if not ok2:
                failed = [f"{c['check']}: {c['detail']}" for c in checks2 if c["status"] == "FAIL"]
                raise ValueError("合并预览快照后历史账本验真失败:\n  - " + "\n  - ".join(failed))

        out_dir.mkdir(parents=True, exist_ok=True)
        index_html = out_dir / "index.html"
        is_maintainer = audience == "maintainer"
        cov_eff = coverage_path if (is_maintainer and coverage_path is not None and coverage_path.is_file()) else None
        dyn_eff = dynamic_profile_path if (is_maintainer and dynamic_profile_path is not None and dynamic_profile_path.is_file()) else None

        report.generate_report_file(
            input_path=None,
            output_path=index_html,
            coverage_path=cov_eff,
            title=title,
            history_path=stage_hist,
            enable_history=True,
            from_history=True,
            history_selector=snapshot_selector,
            prefer_compare=prefer_compare,
            dynamic_profile_path=dyn_eff,
            enable_dynamic_profile=(is_maintainer and dyn_eff is not None),
            audience=audience,
        )
        verify_static_html(index_html, check_node_js=True)

        # 导出配套开放审计产物与 .nojekyll
        dest_jsonl = out_dir / "leaderboard_history.jsonl"
        shutil.copy2(stage_hist, dest_jsonl)
        payload = history.build_history_report_payload(stage_hist, include_tests=True)
        if payload is None:
            raise ValueError("无法从历史账本导出 history_payload.json")
        dest_payload = out_dir / "history_payload.json"
        dest_payload.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        (out_dir / ".nojekyll").write_text("", encoding="utf-8", newline="\n")

        return {
            "out_dir": str(out_dir),
            "index_html": str(index_html),
            "index_size_bytes": index_html.stat().st_size,
            "snapshot_count": payload["included_records"],
            "latest_snapshot_id": payload["latest_snapshot_id"],
            "chain_valid": payload["chain_integrity"]["valid"],
        }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="构建零 CDN RISC-V 历史排行榜 GitHub Pages 静态站点")
    ap.add_argument("--history", type=Path, default=history.DEFAULT_HISTORY_PATH, help="历史 JSONL 账本路径")
    ap.add_argument("--out-dir", type=Path, default=REPO_ROOT / "build" / "pages_site", help="静态站点输出目录")
    ap.add_argument("--audience", choices=report.VALID_AUDIENCES, default="contestant", help="静态站点视角：contestant（默认极简公开榜单，不含内部覆盖热力图与动态画像）；maintainer（维护者完整版）")
    ap.add_argument("--coverage-json", type=Path, default=REPO_ROOT / "build" / "coverage_matrix.json", help="可选覆盖矩阵 JSON（仅 --audience maintainer 生效）")
    ap.add_argument("--dynamic-profile-json", type=Path, default=REPO_ROOT / "build" / "dynamic_profile.json", help="可选动态指令画像 JSON（仅 --audience maintainer 生效）")
    ap.add_argument("--snapshot", default="latest", help="主榜单展示的历史快照选择器（默认 latest）")
    ap.add_argument("--no-prefer-compare", action="store_true", help="不优先挑选最新多核 compare 快照，严格按 --snapshot 渲染")
    ap.add_argument("--title", default=None, help="自定义页面标题")
    ap.add_argument("--append-preview-json", type=Path, default=None, help="可选：在隔离副本中临时追加一份最新评测 JSON 一同发布")
    ap.add_argument("--preview-label", default=None, help="配合 --append-preview-json 的标签")
    ap.add_argument("--non-strict", action="store_true", help="允许非严格历史验真（仅调试用）")
    args = ap.parse_args(argv)

    try:
        info = build_pages_site(
            history_path=args.history.resolve(),
            out_dir=args.out_dir.resolve(),
            coverage_path=args.coverage_json.resolve() if args.coverage_json else None,
            dynamic_profile_path=args.dynamic_profile_json.resolve() if args.dynamic_profile_json else None,
            audience=args.audience,
            prefer_compare=not args.no_prefer_compare,
            snapshot_selector=args.snapshot,
            title=args.title,
            strict_verify=not args.non_strict,
            append_preview_json=args.append_preview_json,
            preview_label=args.preview_label,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 构建 GitHub Pages 静态榜单站点失败: {exc}", file=sys.stderr)
        return 1

    print(
        f"[ OK ] GitHub Pages 静态榜单构建完成: {info['index_html']} "
        f"({int(info['index_size_bytes']) / 1024:.1f} KB, snapshots={info['snapshot_count']}, "
        f"latest={info['latest_snapshot_id']}, chain_valid={info['chain_valid']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
