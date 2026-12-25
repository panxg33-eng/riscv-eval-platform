---
name: "接入新 RISC-V 处理器核 (New Core Onboarding)"
about: "申请将一款开源或自研 RISC-V 处理器接入 cores/ 统一 AXI4 仿真底座参与评测打榜"
title: "[Core] 接入处理器："
labels: ["cores"]
---

> 提交前请先查阅 [`docs/core-onboarding.md`](../../docs/core-onboarding.md) 中的统一 SRAM/MMIO 契约、`core.yaml` 模板与准入自检命令。

## 1. 处理器基本信息
- **处理器标识 (`name`)**：<!-- 全小写字母/数字/下划线，如 cv32e40p -->
- **展示名称 (`display_name`)**：
- **上游公开仓库 HTTPS URL**：
- **锁定 40 位完整 Commit SHA**：<!-- 严禁填分支名或短哈希，亦禁止将整份 RTL 源码拷入主仓 -->
- **开源协议（License）**：
- **硬件真实 ISA 扩展**：（如 `[I, M, C, Zicsr, Zifencei, Zicntr]`，平台硬件探针会实测核验）
- **硬件真实特权模式 (`priv_modes`)**：（如 `[M]`、`[M, U]` 或 `[]`）
- **片上 Cache 结构 (`microarch.cache`)**：（如 `无 Cache` 或 `4KB I$ + 4KB WT D$`）

## 2. 总线接口与适配说明
- **RTL 语言与顶层模块名**：（Verilog / SystemVerilog / VHDL / Chisel）
- **对接平台总线拓扑**：（单口 `m_axi_*` / 哈佛双口 `i_axi_* + d_axi_*`，协议 `axi4` 或 `axi4_lite`）
- **复位入口配置方式**：（如何将首条取指 PC 配至 `0x0010_0080`）
- **仿真后端**：`Verilator`（或 `GHDL -> Verilator`）
- **退休指令计数来源 (`instret_source`)**：`minstret` / `rdinstr` / `none`（周期计时全平台固定为外置 `mmio_timer`）

## 3. 提交前准入自查清单
- [ ] 确认**未**将处理器整份 RTL 源码拷入本仓，未触碰 `platform/`、`cores/common/`、`bench/` 等受保护目录，并已在 `THIRD_PARTY_NOTICES.md` 登记上游 Commit 与许可证
- [ ] 已通过 `scripts/check_sensitive_files.py`、`scripts/check_pr_policy.py` 与 `platform/validate_schema.py` 校验
- [ ] 已基于 `cores/common/axi4_soc_base.hpp`（或 `axi4_template/`）完成适配层，未篡改平台 `TIMER_MTIME` 计时读取与标准榜 `-O2` 编译参数
- [ ] 已在本地通过 `platform/isa_probe.py` 硬件探针、公开 28 项 L1 功能合规全集与随机总线反压冒烟测试（`--suite-file smoke --mem-stall-seed 42`）
