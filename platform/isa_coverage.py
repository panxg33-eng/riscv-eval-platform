#!/usr/bin/env python3
"""RISC-V 反汇编静态指令覆盖分析脚本 (isa_coverage.py)

原理说明：
  解析 `riscv64-unknown-elf-objdump -d -M no-aliases` 生成的反汇编文件，
  对照 RV32I 标准 40 条基础指令（及 M / Zicsr 扩展），精确统计：
    1. 每条硬件真实指令的静态出现次数
    2. 未命中（0 次出现）的指令盲区清单
    3. 按功能类别（算术/逻辑/移位/分支/访存/跳转/系统）汇总指令占比与覆盖率
    4. 支持单文件详细报告或多文件横向对比（Markdown / JSON）

注意：
  必须使用 `objdump -d -M no-aliases` 导出反汇编，以还原伪指令（如 mv -> addi、
  ret -> jalr、beqz -> beq），避免统计失真。

示例用法：
  python3 platform/isa_coverage.py coremark_rv32i_O2.dump
  python3 platform/isa_coverage.py cm_O0.dump cm_O2.dump --labels "CoreMark-O0" "CoreMark-O2" --markdown
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

# RV32I 标准 40 条基础整数指令（按功能分组）
RV32I_GROUPS: dict[str, list[str]] = {
    "上位立即数 (U)": ["lui", "auipc"],
    "无条件跳转 (J)": ["jal", "jalr"],
    "条件分支 (B)": ["beq", "bne", "blt", "bge", "bltu", "bgeu"],
    "加载访存 (Load)": ["lb", "lh", "lw", "lbu", "lhu"],
    "存储访存 (Store)": ["sb", "sh", "sw"],
    "立即数运算 (ALU-I)": ["addi", "slti", "sltiu", "xori", "ori", "andi", "slli", "srli", "srai"],
    "寄存器运算 (ALU-R)": ["add", "sub", "sll", "slt", "sltu", "xor", "srl", "sra", "or", "and"],
    "系统与栅栏 (SYS)": ["fence", "ecall", "ebreak"],
}

RV32I_ALL: list[str] = [inst for group in RV32I_GROUPS.values() for inst in group]
RV32I_SET: set[str] = set(RV32I_ALL)

# 常用扩展指令清单
RV32M_ALL: list[str] = ["mul", "mulh", "mulhsu", "mulhu", "div", "divu", "rem", "remu"]
ZICSR_ALL: list[str] = ["csrrw", "csrrs", "csrrc", "csrrwi", "csrrsi", "csrrci"]
RV64I_EXTRA: set[str] = {
    "lwu", "ld", "sd", "addiw", "slliw", "srliw", "sraiw",
    "addw", "subw", "sllw", "srlw", "sraw",
}

# 用于提醒是否遗漏 `-M no-aliases` 的常见伪指令
COMMON_PSEUDOS: set[str] = {
    "mv", "li", "la", "ret", "j", "jr", "call", "tail", "nop",
    "beqz", "bnez", "blez", "bgez", "bltz", "bgtz", "bgt", "ble", "bgtu", "bleu",
    "seqz", "snez", "sltz", "sgtz", "neg", "not", "sext.w", "zext.b",
}

# 匹配 objdump -d 指令行，例如：
#   80000000:	00001117          	auipc	sp,0x1
#   14:	00520293          	addi	x5,x4,5
INST_LINE_RE = re.compile(
    r"^\s*[0-9a-fA-F]+:\s+(?:[0-9a-fA-F]{4,8}\s+)+([a-zA-Z][a-zA-Z0-9._]*)\b"
)


def parse_dump(path: Path) -> dict:
    """解析单个 objdump 反汇编文件并统计指令频次。"""
    counts: Counter[str] = Counter()
    total_insts = 0
    pseudo_hits: Counter[str] = Counter()
    compressed_count = 0

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = INST_LINE_RE.match(line)
            if not m:
                continue
            mnem = m.group(1).lower()
            # 跳过非指令的数据伪项（如 .word / .short / unimp）
            if mnem.startswith(".") or mnem in {"unimp", "illegal"}:
                continue
            counts[mnem] += 1
            total_insts += 1
            if mnem in COMMON_PSEUDOS:
                pseudo_hits[mnem] += 1
            if mnem.startswith("c."):
                compressed_count += 1

    rv32i_hit = [i for i in RV32I_ALL if counts[i] > 0]
    rv32i_miss = [i for i in RV32I_ALL if counts[i] == 0]
    rv32m_hit = [i for i in RV32M_ALL if counts[i] > 0]
    zicsr_hit = [i for i in ZICSR_ALL if counts[i] > 0]

    group_stats = {}
    for gname, insts in RV32I_GROUPS.items():
        hit_n = sum(1 for i in insts if counts[i] > 0)
        inst_sum = sum(counts[i] for i in insts)
        group_stats[gname] = {
            "hit": hit_n,
            "total_types": len(insts),
            "coverage_pct": round(100.0 * hit_n / len(insts), 1),
            "count": inst_sum,
            "share_pct": round(100.0 * inst_sum / total_insts, 2) if total_insts else 0.0,
            "missing": [i for i in insts if counts[i] == 0],
        }

    return {
        "file": str(path),
        "total_instructions": total_insts,
        "unique_mnemonics": len(counts),
        "rv32i_hit_count": len(rv32i_hit),
        "rv32i_total": len(RV32I_ALL),
        "rv32i_coverage_pct": round(100.0 * len(rv32i_hit) / len(RV32I_ALL), 1),
        "rv32i_hit": rv32i_hit,
        "rv32i_missing": rv32i_miss,
        "rv32m_hit": rv32m_hit,
        "rv32m_total": len(RV32M_ALL),
        "zicsr_hit": zicsr_hit,
        "rv64i_extra_hit": sorted(i for i in RV64I_EXTRA if counts[i] > 0),
        "compressed_count": compressed_count,
        "pseudo_warning": dict(pseudo_hits),
        "groups": group_stats,
        "counts": dict(counts),
    }


def print_single_report(label: str, data: dict) -> None:
    """打印单个反汇编文件的详细覆盖率报告。"""
    print(f"=== 指令覆盖率报告: {label} ===")
    print(f"源文件       : {data['file']}")
    print(f"静态指令总数 : {data['total_instructions']} 条 (不同助记符 {data['unique_mnemonics']} 种)")
    print(
        f"RV32I 覆盖率 : {data['rv32i_hit_count']}/{data['rv32i_total']} "
        f"({data['rv32i_coverage_pct']}%)"
    )
    if data["rv32m_hit"]:
        print(f"RV32M 覆盖   : {len(data['rv32m_hit'])}/{data['rv32m_total']} -> {', '.join(data['rv32m_hit'])}")
    if data["zicsr_hit"]:
        print(f"Zicsr 覆盖   : {len(data['zicsr_hit'])}/{len(ZICSR_ALL)} -> {', '.join(data['zicsr_hit'])}")
    if data["compressed_count"]:
        print(f"C 扩展压缩指令: {data['compressed_count']} 条 (提示：测 RV32I 纯基础指令建议关闭 C 扩展)")
    if data["pseudo_warning"]:
        top_p = ", ".join(list(data["pseudo_warning"].keys())[:6])
        print(f"[警告] 检测到伪指令 ({top_p}...)，请确认 objdump 已加 `-M no-aliases`！")

    print("\n按功能分类明细 (RV32I 40 条基础指令):")
    print(f"{'指令类别':<22} | {'覆盖':<7} | {'覆盖率':<7} | {'出现次数':<8} | {'占比':<7} | 缺失指令")
    print("-" * 88)
    for gname, g in data["groups"].items():
        miss_str = ", ".join(g["missing"]) if g["missing"] else "无"
        print(
            f"{gname:<20} | {g['hit']:>2}/{g['total_types']:<4} | "
            f"{g['coverage_pct']:>5.1f}% | {g['count']:>8} | {g['share_pct']:>5.1f}% | {miss_str}"
        )

    print(f"\nRV32I 完全未覆盖指令 ({len(data['rv32i_missing'])} 条):")
    print("  " + (", ".join(data["rv32i_missing"]) if data["rv32i_missing"] else "无（100% 覆盖）"))
    print()


def format_markdown_comparison(items: list[tuple[str, dict]]) -> str:
    """生成可直接嵌入技术报告的 Markdown 对比表。"""
    lines: list[str] = []
    lines.append("### 1. 总体覆盖率对比")
    lines.append("")
    lines.append("| 测试样本 | 静态指令总数 | RV32I 覆盖数 (共40条) | RV32I 覆盖率 | M 扩展命中 | 缺失 RV32I 指令数 |")
    lines.append("| :--- | ---: | :---: | ---: | :---: | ---: |")
    for label, d in items:
        m_str = f"{len(d['rv32m_hit'])}/8" if d["rv32m_hit"] else "0/8"
        lines.append(
            f"| **{label}** | {d['total_instructions']} | "
            f"{d['rv32i_hit_count']}/40 | **{d['rv32i_coverage_pct']}%** | "
            f"{m_str} | {len(d['rv32i_missing'])} |"
        )

    lines.append("")
    lines.append("### 2. RV32I 40 条基础指令逐条命中明细")
    lines.append("")
    header = "| 类别 | 指令 | " + " | ".join(label for label, _ in items) + " |"
    sep = "| :--- | :--- | " + " | ".join("---:" for _ in items) + " |"
    lines.append(header)
    lines.append(sep)
    for gname, insts in RV32I_GROUPS.items():
        for idx, inst in enumerate(insts):
            cat = gname if idx == 0 else ""
            cells = []
            for _, d in items:
                cnt = d["counts"].get(inst, 0)
                cells.append(f"{cnt}" if cnt > 0 else "❌ 0")
            lines.append(f"| {cat} | `{inst}` | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="RISC-V 反汇编静态指令覆盖率统计工具")
    parser.add_argument("dumps", nargs="+", type=Path, help="objdump -d -M no-aliases 生成的反汇编文件")
    parser.add_argument("--labels", nargs="*", help="每个样本的显示名称（可选，默认取文件名）")
    parser.add_argument("--markdown", action="store_true", help="输出 Markdown 对比表格")
    parser.add_argument("--json-out", type=Path, help="将统计结果保存为 JSON 文件")
    args = parser.parse_args()

    labels = args.labels if args.labels and len(args.labels) == len(args.dumps) else [p.stem for p in args.dumps]
    results: list[tuple[str, dict]] = []

    for label, dump_path in zip(labels, args.dumps):
        if not dump_path.is_file():
            print(f"[ERROR] 文件不存在: {dump_path}", file=sys.stderr)
            return 1
        data = parse_dump(dump_path)
        results.append((label, data))
        if not args.markdown:
            print_single_report(label, data)

    if args.markdown:
        print(format_markdown_comparison(results))

    if args.json_out:
        payload = {label: data for label, data in results}
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\n[INFO] JSON 结果已写入: {args.json_out}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
