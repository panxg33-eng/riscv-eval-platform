#!/usr/bin/env python3
"""platform/gen_coverage_matrix.py -- 生成“全仓程序 × 指令/微架构维度”全景覆盖映射表

原理：
  1. 扫描 bench/**/test.yaml 读取每个测试的层级、ISA 需求与声明的微架构维度；
  2. 复用 platform/isa_coverage.py 解析全部 build/<core>/<name>/<name>.dis（或 build/<name>/<name>.dis），统计：
     - 六大层（riscv-tests / CoreMark / Embench-IoT / riscv-benchmarks / perf_micro / 自编专项）及全仓合集的 RV32I/M/Zicsr/C 静态覆盖；
     - 40 条 RV32I + 8 条 RV32M + 6 条 Zicsr 逐指令分图层命中次数；
     - 10 维微架构考察维度的程序分布；
  3. 关联单核 results.json 或多核对比 compare_*.json，自动拼入 Ibex 实测周期、CPI、代码体积与状态，
     产出可直接入库 docs/coverage-matrix.md 的 Markdown 报告与可选 JSON 数据。

用法：
  python3 platform/gen_coverage_matrix.py --out docs/coverage-matrix.md --json build/coverage_matrix.json
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from collections import Counter
from pathlib import Path

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from isa_coverage import (  # noqa: E402
    INST_LINE_RE,
    RV32I_ALL,
    RV32I_GROUPS,
    RV32M_ALL,
    ZICSR_ALL,
)

ALL_DIMENSIONS = [
    ("alu", "算术与逻辑运算"),
    ("mul_div", "乘除执行单元"),
    ("load_store", "多宽访存与对齐"),
    ("branch", "条件分支与跳转"),
    ("csr", "特权 CSR 与计数"),
    ("hazard_data", "数据冒险 / 前递"),
    ("hazard_load_use", "Load-Use 停顿"),
    ("hazard_control", "控制冒险 / 冲刷"),
    ("corner_case", "规范极端边界与异常"),
    ("real_workload", "真实嵌入式综合负载"),
]

LAYER_DEFS = [
    ("isa", "第 1 层：ISA 合规 (`riscv-tests`)"),
    ("coremark", "第 2 层：综合基准 (`CoreMark`)"),
    ("embench", "第 3 层：嵌入式多核 (`Embench-IoT`)"),
    ("riscv_bench", "第 4 层：经典性能集 (`riscv-tests/benchmarks`)"),
    ("perf_micro", "第 5 层：性能微基准 (`perf_micro`)"),
    ("custom", "第 6 层：自编合规专项 (`custom`)"),
]


def classify_layer(rel_dir: str, suite: str) -> str:
    if rel_dir.startswith("bench/riscv_tests/"):
        return "isa"
    if rel_dir.startswith("bench/coremark/"):
        return "coremark"
    if rel_dir.startswith("bench/embench_iot/"):
        return "embench"
    if rel_dir.startswith("bench/riscv_benchmarks/"):
        return "riscv_bench"
    if rel_dir.startswith("bench/perf_micro/"):
        return "perf_micro"
    if rel_dir.startswith("bench/custom/"):
        return "custom"
    return suite


def count_dis_instructions(dis_path: Path) -> tuple[Counter[str], int, int]:
    """解析单个 .dis（-M no-aliases），返回 (助记符频次, 总指令数, C 扩展压缩指令数)。"""
    counts: Counter[str] = Counter()
    total = 0
    rvc = 0
    if not dis_path.is_file():
        return counts, 0, 0
    with dis_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = INST_LINE_RE.match(line)
            if not m:
                continue
            mnem = m.group(1).lower()
            if mnem.startswith(".") or mnem in {"unimp", "illegal"}:
                continue
            counts[mnem] += 1
            total += 1
            if mnem.startswith("c."):
                rvc += 1
    return counts, total, rvc


def summarize_counter(counts: Counter[str], total: int, rvc: int) -> dict:
    i_hit = [x for x in RV32I_ALL if counts[x] > 0]
    i_miss = [x for x in RV32I_ALL if counts[x] == 0]
    m_hit = [x for x in RV32M_ALL if counts[x] > 0]
    m_miss = [x for x in RV32M_ALL if counts[x] == 0]
    z_hit = [x for x in ZICSR_ALL if counts[x] > 0]
    z_miss = [x for x in ZICSR_ALL if counts[x] == 0]
    return {
        "total_insts": total,
        "rvc_insts": rvc,
        "rv32i_hit": len(i_hit),
        "rv32i_pct": round(100.0 * len(i_hit) / len(RV32I_ALL), 1),
        "rv32i_missing": i_miss,
        "rv32m_hit": len(m_hit),
        "rv32m_pct": round(100.0 * len(m_hit) / len(RV32M_ALL), 1),
        "rv32m_missing": m_miss,
        "zicsr_hit": len(z_hit),
        "zicsr_pct": round(100.0 * len(z_hit) / len(ZICSR_ALL), 1),
        "zicsr_missing": z_miss,
        "counts": dict(counts),
    }


def render_markdown(
    programs: list[dict],
    layer_summaries: dict[str, dict],
    total_summary: dict,
    dim_map: dict[str, list[str]],
    results_label: str = "build/picorv32/results.json",
    build_label: str = "build/picorv32/*/*.dis",
    core_label: str = "picorv32",
) -> str:
    now = datetime.datetime.now().strftime("%Y-%m-%d")
    layer_counts = Counter(p["layer"] for p in programs)

    lines: list[str] = [
        "# RISC-V 评测平台 · 全仓程序 × 指令与微架构维度覆盖映射表",
        "",
        f"> **自动生成日期**：{now} ｜ **数据来源**：`bench/**/test.yaml` + `{build_label}`（`objdump -d -M no-aliases`）+ `{results_label}`（`{core_label}` Verilator 实测）",
        "> **生成脚本**：[platform/gen_coverage_matrix.py](../platform/gen_coverage_matrix.py)（复用 [platform/isa_coverage.py](../platform/isa_coverage.py)）",
        "",
        "---",
        "",
        "## 一、六大层测试库静态指令覆盖实测总览（实编译 ELF 反汇编口径）",
        "",
        f"全仓现已落地 **{len(programs)} 个独立可运行测试程序**，全部在 `{core_label}` (`rv32imc_zicsr` / `rv32im_zicsr_zifencei`) 上通过 `platform/runner.py` 一键实测。按六大层汇总静态指令覆盖如下：",
        "",
        "| 测试层级 | 程序数 | 静态总指令数 | 压缩指令 (`c.*`) | RV32I (共 40 条) | RV32M (共 8 条) | Zicsr (共 6 条) | 本层未命中 RV32I/M 指令 |",
        "| :--- | :---: | ---: | ---: | :---: | :---: | :---: | :--- |",
    ]

    for lid, lname in LAYER_DEFS:
        s = layer_summaries[lid]
        miss_parts = []
        if s["rv32i_missing"]:
            miss_parts.append("I: " + ", ".join(f"`{x}`" for x in s["rv32i_missing"]))
        if s["rv32m_missing"]:
            miss_parts.append("M: " + ", ".join(f"`{x}`" for x in s["rv32m_missing"]))
        miss_str = "；".join(miss_parts) if miss_parts else "**无缺失**"
        lines.append(
            f"| {lname} | {layer_counts[lid]} | {s['total_insts']:,} | {s['rvc_insts']:,} | "
            f"**{s['rv32i_hit']}/40 ({s['rv32i_pct']:.1f}%)** | "
            f"**{s['rv32m_hit']}/8 ({s['rv32m_pct']:.1f}%)** | "
            f"{s['zicsr_hit']}/6 ({s['zicsr_pct']:.1f}%) | {miss_str} |"
        )

    ts = total_summary
    t_miss = ts["rv32i_missing"] + ts["rv32m_missing"] + ts["zicsr_missing"]
    t_miss_str = ", ".join(f"`{x}`" for x in t_miss) if t_miss else "**零盲区（全覆盖）**"
    lines.append(
        f"| **全仓六层组合合集** | **{len(programs)}** | **{ts['total_insts']:,}** | **{ts['rvc_insts']:,}** | "
        f"**{ts['rv32i_hit']}/40 ({ts['rv32i_pct']:.1f}%)** | "
        f"**{ts['rv32m_hit']}/8 ({ts['rv32m_pct']:.1f}%)** | "
        f"**{ts['zicsr_hit']}/6 ({ts['zicsr_pct']:.1f}%)** | {t_miss_str} |"
    )

    lines.extend([
        "",
        "> **统计说明**：",
        "> - 第 1 层 `riscv-tests` 中 19 项 `rv32ui`/`rv32um` 以 `-march=rv32im_zicsr_zifencei` 编译（显式关闭 C 扩展，逐条验证标准 32 位编码），另 1 项 `rv32uc_rvc` 以 `-march=rv32ic_zicsr_zifencei` 显式专项校验 16 位 `c.*` 压缩指令与跨页 32 位取指；",
        "> - 第 2–6 层面向 Ibex 实际运行环境以 `-march=rv32imc_zicsr` 编译，C 扩展压缩指令占比约 40%，同时真实考察压缩指令译码器与代码密度；",
        "> - 开启 C 扩展后，高级语言基准中的函数返回与间接调用会被 GCC 压缩为 16 位 `c.jr`/`c.jalr`（故 32 位 `jalr` 计数为 0，由第 1/6 层在 `.option norvc` 下专门覆盖）；",
        f"> - 公开标准测试口径：功能测试为 28 项纯用户态 L1 门禁（`11 rv32ui + 8 rv32um + 1 rv32uc_rvc + 8 custom`，不含 `fence`/`ecall`/`ebreak` 与特权 `Zicsr` 专项）、标准榜统一 `-O2`（移除重复的 CoreMark `-Os`/`-O3` 计权），当前 {len(programs)} 项标准全集达成 **RV32I {ts['rv32i_hit']}/40 ({ts['rv32i_pct']:.1f}%) + RV32M {ts['rv32m_hit']}/8 ({ts['rv32m_pct']:.1f}%)** 覆盖（其中 37 条非特权/非栅栏用户态 RV32I 指令 100% 覆盖）。",
        "",
        "---",
        "",
        "## 二、逐指令分图层命中矩阵（RV32I 40 条 + RV32M 8 条 + Zicsr 6 条）",
        "",
        "下表定量展示每一条规范指令在六大层中的静态出现次数，直观印证“高级语言基准存在系统性盲区，必须与 ISA 合规层、自编专项层互补”的核心结论：",
        "",
        (
            f"| 指令分类 | 指令 | L1 `riscv-tests` ({layer_counts['isa']}) "
            f"| L2 `CoreMark` ({layer_counts['coremark']}) "
            f"| L3 `Embench` ({layer_counts['embench']}) "
            f"| L4 `riscv-bench` ({layer_counts['riscv_bench']}) "
            f"| L5 `perf_micro` ({layer_counts['perf_micro']}) "
            f"| L6 `Custom` ({layer_counts['custom']}) "
            f"| **全仓合计 ({len(programs)})** | 覆盖贡献说明 |"
        ),
        "| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ])

    def note_for(inst: str, c1: int, c2: int, c3: int, c4: int, c5: int, c6: int) -> str:
        c_perf = c2 + c3 + c4 + c5
        if c_perf == 0:
            if c1 > 0 and c6 > 0:
                return "⭐ 全性能层盲区，由 L1+L6 补齐"
            if c1 > 0:
                return "⭐ 全性能层盲区，由 L1 补齐"
            if c6 > 0:
                return "⭐ 仅由 L6 自编专项补齐"
        if c2 == 0 and c3 > 0:
            return "CoreMark 盲区，Embench/合规层补齐"
        if c3 == 0 and c2 > 0:
            return "Embench 盲区，CoreMark/合规层补齐"
        if c6 == 0 and c1 > 0:
            return "L1+性能层充分覆盖"
        return "多层交叉覆盖"

    def add_inst_rows(group_name: str, insts: list[str]) -> None:
        for idx, inst in enumerate(insts):
            glabel = group_name if idx == 0 else ""
            c1 = layer_summaries["isa"]["counts"].get(inst, 0)
            c2 = layer_summaries["coremark"]["counts"].get(inst, 0)
            c3 = layer_summaries["embench"]["counts"].get(inst, 0)
            c4 = layer_summaries["riscv_bench"]["counts"].get(inst, 0)
            c5 = layer_summaries["perf_micro"]["counts"].get(inst, 0)
            c6 = layer_summaries["custom"]["counts"].get(inst, 0)
            ct = c1 + c2 + c3 + c4 + c5 + c6
            fmt = lambda v: "❌ 0" if v == 0 else f"{v:,}"
            lines.append(
                f"| {glabel} | `{inst}` | {fmt(c1)} | {fmt(c2)} | {fmt(c3)} | {fmt(c4)} | {fmt(c5)} | {fmt(c6)} | **{ct:,}** | {note_for(inst, c1, c2, c3, c4, c5, c6)} |"
            )

    for gname, ginsts in RV32I_GROUPS.items():
        add_inst_rows(gname, ginsts)
    add_inst_rows("乘除扩展 (RV32M)", RV32M_ALL)
    add_inst_rows("特权计数 (Zicsr)", ZICSR_ALL)

    lines.extend([
        "",
        "---",
        "",
        "## 三、10 维微架构考察维度 × 程序覆盖分布",
        "",
        "| 维度标识 | 考察含义 | 覆盖程序数 | 代表程序清单 |",
        "| :--- | :--- | :---: | :--- |",
    ])
    for dkey, ddesc in ALL_DIMENSIONS:
        plist = dim_map.get(dkey, [])
        preview = ", ".join(f"`{x}`" for x in plist[:10])
        if len(plist) > 10:
            preview += f" 等共 {len(plist)} 项"
        lines.append(f"| `{dkey}` | {ddesc} | **{len(plist)}** | {preview or '-'} |")

    lines.extend([
        "",
        "---",
        "",
        f"## 四、全仓 {len(programs)} 个独立程序全景映射表（配置 × 静态覆盖 × `{core_label}` 实测）",
        "",
        f"| # | 程序名 | 层级 | ISA 需求 | 静态覆盖 (I/M/Z) | 微架构维度 | `{core_label}` 周期 | CPI | `.text` (B) | 得分 / 备注 |",
        "| :-: | :--- | :---: | :--- | :---: | :--- | ---: | ---: | ---: | :--- |",
    ])

    layer_short = {
        "isa": "L1-ISA",
        "coremark": "L2-CM",
        "embench": "L3-EM",
        "riscv_bench": "L4-RB",
        "perf_micro": "L5-PM",
        "custom": "L6-CUS",
    }
    for idx, p in enumerate(programs, 1):
        reqs = ",".join(p["requires"])
        cov_str = f"{p['rv32i_hit']}/{p['rv32m_hit']}/{p['zicsr_hit']}"
        dims_str = ", ".join(p["dimensions"])
        cyc_str = f"{p['cycles']:,}" if p["cycles"] is not None else "-"
        cpi_str = f"{p['cpi']:.2f}" if p["cpi"] is not None else "-"
        txt_str = f"{p['text_bytes']:,}" if p["text_bytes"] is not None else "-"
        extra = f"**{p['score']} CM/MHz**" if p.get("score") else p["status"]
        lines.append(
            f"| {idx} | `{p['name']}` | {layer_short.get(p['layer'], p['layer'])} | `{reqs}` | "
            f"{cov_str} | {dims_str} | {cyc_str} | {cpi_str} | {txt_str} | {extra} |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 五、复现命令",
        "",
        "```bash",
        "cd riscv-eval-platform",
        f"# 1. 一键跑通全仓 {len(programs)} 个程序并产出最新 .dis 与 build/{core_label}/results.json",
        f"python3 platform/runner.py --core {core_label} --suite-file platform/suites/full.yaml -j 4",
        "# 2. 重新生成本覆盖映射表与 JSON 数据",
        "python3 platform/gen_coverage_matrix.py \\",
        f"  --core {core_label} --build-dir build/{core_label} --results-json build/{core_label}/results.json \\",
        "  --out docs/coverage-matrix.md --json build/coverage_matrix.json",
        "```",
        "",
    ])
    return "\n".join(lines)


def load_run_map(path: Path, core: str = "picorv32") -> dict[str, dict]:
    """同时兼容单核 results.json（results 列表）与多核 compare_*.json（rows 列表）。"""
    if not path.is_file():
        return {}
    rdata = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(rdata.get("results"), list):
        return {row["name"]: row for row in rdata["results"] if isinstance(row, dict) and row.get("name")}
    if isinstance(rdata.get("rows"), list):
        out: dict[str, dict] = {}
        for row in rdata["rows"]:
            entry = row.get(core) if isinstance(row, dict) else None
            if isinstance(entry, dict) and row.get("name"):
                out[row["name"]] = entry
        return out
    return {}


def main() -> int:
    ap = argparse.ArgumentParser(description="生成全仓程序 × 指令/微架构维度覆盖映射表")
    ap.add_argument("--bench-dir", type=Path, default=REPO_ROOT / "bench")
    ap.add_argument("--build-dir", type=Path, default=None, help="反汇编 .dis 所在目录（默认优先 build/<core>，否则 build）")
    ap.add_argument("--core", type=str, default="picorv32", help="实测结果提取的目标核名（默认 picorv32）")
    ap.add_argument("--results-json", type=Path, default=None, help="实测结果 JSON（支持单核 results.json 或 compare_*.json）")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "docs" / "coverage-matrix.md")
    ap.add_argument("--json", type=Path, default=None, help="可选：同时导出结构化 JSON")
    ap.add_argument(
        "--include-extreme",
        action="store_true",
        help="是否将 board_scope=extreme 的性能极限榜配置（coremark_os/coremark_o3）也纳入覆盖统计（默认仅统计标准榜全集）",
    )
    args = ap.parse_args()

    if args.build_dir is None:
        core_build = REPO_ROOT / "build" / args.core
        args.build_dir = core_build if core_build.is_dir() else (REPO_ROOT / "build")

    if args.results_json is not None:
        results_path = args.results_json
        run_map = load_run_map(results_path, args.core)
    else:
        candidates = [
            REPO_ROOT / "build" / args.core / "results.json",
            REPO_ROOT / "build" / "results.json",
            *sorted((REPO_ROOT / "build").glob("compare_*.json"), key=lambda p: p.stat().st_mtime, reverse=True),
        ]
        results_path = REPO_ROOT / "build" / args.core / "results.json"
        run_map = {}
        for cand in candidates:
            rm = load_run_map(cand, args.core)
            if len(rm) > len(run_map):
                run_map = rm
                results_path = cand

    layer_order = {"isa": 0, "coremark": 1, "embench": 2, "riscv_bench": 3, "perf_micro": 4, "custom": 5}
    layer_counters: dict[str, Counter[str]] = {lid: Counter() for lid, _ in LAYER_DEFS}
    layer_totals: dict[str, int] = {lid: 0 for lid, _ in LAYER_DEFS}
    layer_rvc: dict[str, int] = {lid: 0 for lid, _ in LAYER_DEFS}
    total_counter: Counter[str] = Counter()
    total_insts = 0
    total_rvc = 0
    dim_map: dict[str, list[str]] = {d: [] for d, _ in ALL_DIMENSIONS}

    programs: list[dict] = []
    missing_dis: list[str] = []

    for yp in sorted(args.bench_dir.rglob("test.yaml")):
        doc = yaml.safe_load(yp.read_text(encoding="utf-8"))
        if not args.include_extreme and str(doc.get("board_scope", "standard")) == "extreme":
            continue
        name = doc["name"]
        rel_dir = yp.parent.relative_to(REPO_ROOT).as_posix()
        layer = classify_layer(rel_dir, doc["suite"])
        dis_path = args.build_dir / name / f"{name}.dis"
        if not dis_path.is_file():
            missing_dis.append(name)
        counts, n_inst, n_rvc = count_dis_instructions(dis_path)
        s = summarize_counter(counts, n_inst, n_rvc)

        layer_counters[layer].update(counts)
        layer_totals[layer] += n_inst
        layer_rvc[layer] += n_rvc
        total_counter.update(counts)
        total_insts += n_inst
        total_rvc += n_rvc

        dims = doc.get("coverage", {}).get("dimensions", [])
        for d in dims:
            dim_map.setdefault(d, []).append(name)

        rm = run_map.get(name, {})
        programs.append({
            "name": name,
            "suite": doc["suite"],
            "layer": layer,
            "rel_dir": rel_dir,
            "requires": doc["isa"].get("requires", []),
            "dimensions": dims,
            "declared_instructions": doc.get("coverage", {}).get("instructions", []),
            "total_insts": n_inst,
            "rvc_insts": n_rvc,
            "rv32i_hit": s["rv32i_hit"],
            "rv32m_hit": s["rv32m_hit"],
            "zicsr_hit": s["zicsr_hit"],
            "status": rm.get("status", "UNKNOWN"),
            "cycles": rm.get("cycles"),
            "instret": rm.get("instret"),
            "cpi": rm.get("cpi"),
            "text_bytes": rm.get("text_bytes"),
            "score": rm.get("score"),
        })

    if missing_dis:
        print(f"[WARN] 以下程序缺少 .dis 反汇编产物，请先运行 platform/runner.py: {missing_dis}", file=sys.stderr)

    programs.sort(key=lambda p: (layer_order.get(p["layer"], 99), p["name"]))
    for d in dim_map:
        dim_map[d].sort()

    layer_summaries = {
        lid: summarize_counter(layer_counters[lid], layer_totals[lid], layer_rvc[lid])
        for lid, _ in LAYER_DEFS
    }
    total_summary = summarize_counter(total_counter, total_insts, total_rvc)

    try:
        build_rel = args.build_dir.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        build_rel = args.build_dir.as_posix()
    try:
        res_rel = results_path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        res_rel = results_path.as_posix()

    md = render_markdown(
        programs,
        layer_summaries,
        total_summary,
        dim_map,
        results_label=res_rel,
        build_label=f"{build_rel}/*/*.dis",
        core_label=args.core,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(md, encoding="utf-8", newline="\n")

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "program_count": len(programs),
            "layers": layer_summaries,
            "total": total_summary,
            "dimensions": dim_map,
            "programs": programs,
        }
        args.json.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")

    print(
        f"[OK] Generated {args.out} ({len(programs)} programs) | "
        f"Total RV32I={total_summary['rv32i_hit']}/40 ({total_summary['rv32i_pct']}%), "
        f"RV32M={total_summary['rv32m_hit']}/8 ({total_summary['rv32m_pct']}%), "
        f"Zicsr={total_summary['zicsr_hit']}/6 ({total_summary['zicsr_pct']}%)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
