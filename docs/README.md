# `docs/` — 平台技术规范与公开测试分析文档

## 文档索引
- [`core-onboarding.md`](core-onboarding.md)：**RISC-V 处理器核接入与 PR 评测指南**（外部上游 40 位 Commit 锁定机制、统一 AXI4 与 SRAM/MMIO 内存契约、`core.yaml` 模板及准入自检流程）
- [`coverage-matrix.md`](coverage-matrix.md)：**公开 28 项 L1 功能合规测试库静态指令覆盖矩阵**（实编译 ELF 反汇编口径下的 RV32I/M/C 指令与微架构考察维度映射）
- [`dynamic-profile.md`](dynamic-profile.md)：**公开 28 项 L1 功能合规测试集运行时动态指令执行画像**（基于退休 PC 直方图与反汇编关联的运行时指令分类占比）
- [`howto-custom-tests.md`](howto-custom-tests.md)：**自编测试程序编写与校验指南**（内联汇编防折叠规范、统一串口日志协议、`test.yaml` Schema 校验与变异检验）
