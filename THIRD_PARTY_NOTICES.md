# Third-Party Notices & License Boundaries

本项目（`riscv-eval-platform`）的**原创平台代码、构建脚本、自编专项测试、处理器统一适配底座与文档**采用根目录 [LICENSE](LICENSE)（**MIT License**）开源。

仓库内部分 `bench/` 子目录包含未经修改的第三方开源指令合规测试代码（用于保证离线开箱即用与确定性复现），各子目录严格保留其原始版权与许可证文本，**遵循各自原有开源协议**，与平台 MIT 代码保持目录与构建边界隔离。

---

## 一、仓库内各目录许可证边界总表

| 目录 / 模块 | 归属与上游来源 | 锁定版本 / Commit | 适用许可证 | 许可证原文路径 | 边界说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `platform/`、`flow/`、`scripts/`、`docs/`、`docker/`、`bench/common/`、`bench/custom/`、`cores/common/`、`cores/*/adapter/`、`cores/*/sw/` | 本项目原创 | — | **MIT** | [LICENSE](LICENSE) | 平台调度器、沙箱与队列、报告器、复现器、硬件 ISA 探针、自编合规专项及统一 AXI4 适配底座 |
| `bench/riscv_tests/` | [riscv-software-src/riscv-tests](https://github.com/riscv-software-src/riscv-tests)（精选 20 项 `.S` 用例及 `test_macros.h`） | `5cb0e0f`（上游未改 `.S`） | **BSD-3-Clause** | [bench/riscv_tests/LICENSE](bench/riscv_tests/LICENSE) | `env/{link.ld,riscv_test.h}` 为本项目适配层，其余 `.S` 与宏保留原版权 |

> **外部隔离性能基准集许可证声明**：平台在隔离评测环境中挂载的性能基准测试集如包含第三方开源基准（如 `Embench-IoT` GPL-3.0-or-later、`riscv-tests/benchmarks` BSD-3-Clause、`EEMBC CoreMark` Apache-2.0 + 商标使用条款），均作为独立交叉编译的裸机测试程序运行于目标仿真器中，保留各自原始许可证文本，与本仓库 MIT 调度代码无静态或动态链接关系。

---

## 二、CoreMark® 商标与非官方仿真成绩声明

1. `CoreMark®` 为 Embedded Microprocessor Benchmark Consortium（EEMBC）注册商标，受上游 **CoreMark® Acceptable Use Agreement** 约束。
2. EEMBC 官方可申报成绩要求在真实硬件时钟下连续运行至少 **10 秒**。面向 RTL 周期级仿真（Verilator）场景，若采用缩短迭代参数计算 `CoreMark/MHz`，平台会自动标注 `benchmark_tier: shortened_sim`。
3. 本平台报告与排行榜中展示的相关仿真估算指标仅用于同平台跨处理器微架构的横向工程对比，不代表经 EEMBC 认证的官方发布分数。

---

## 三、外部被测开源处理器核（未入库，独立锁定拉取）

为防止主仓库膨胀与多许可证混杂，外部开源处理器 RTL 源码**不拷入本仓库**，通过 `core.yaml` 锁定 40 位完整 Git Commit SHA 按需拉取至仓外独立目录，其许可证由各上游项目独立约束：

| 处理器核 | 上游仓库 | 锁定 Commit SHA | 许可证 | 默认外部克隆路径 | 当前定位 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **YosysHQ PicoRV32** | https://github.com/YosysHQ/picorv32 | `ef203c2b0a3fb793280f5114941416c425c5b461` | **ISC** | `../_picorv32_local` (`PICORV32_DIR`) | 内置统一 AXI4 冒烟与对比基线核 (`cores/picorv32/`) |
| **SpinalHDL VexRiscv-YQ** | https://github.com/Quanlucky/vexriscv-yq-rtl | `84bb05b84a2020981227c5341d1c6f220e4cfa04` | **MIT** | `../_vexriscv_yq_local` (`VEXRISCV_YQ_DIR`) | VexRiscv RV32IMC 声明式双口 AXI4适配。生成源版本 `baf7dc82f855eddaf5b0a20a6802c526f127e38a` |
| **SpinalHDL VexRiscv-YQ-Cache** | https://github.com/Quanlucky/vexriscv-yq-rtl | `c061b713745287306509950df57291c87fa01ffd` | **MIT** | `../_vexriscv_yq_cache_local` (`VEXRISCV_YQ_CACHE_DIR`) | VexRiscv RV32IMC 4KB 2-way I$ + 4KB 2-way WT D$ 声明式双口 Full AXI4 适配 (`cores/vexriscv_yq_cache/`)，生成源版本 `baf7dc82f855eddaf5b0a20a6802c526f127e38a` |
| **lowRISC Ibex** | https://github.com/lowRISC/ibex | `743aa1ac58a274d569e91814fc1b53e54ff804dd` | **Apache-2.0** | `../_ibex_yq_local` (`IBEX_YQ_DIR`) | Ibex RV32IMC declarative dual AXI4 adapter (`cores/ibex_yq/`) |
| **lowRISC Ibex-YQ-ICache** | https://github.com/Quanlucky/ibex | `48ba62e2ab1a4a3d0e41b565d6110d36bbebec6b` | **Apache-2.0** | `../_ibex_yq_icache_local` (`IBEX_YQ_ICACHE_DIR`) | Ibex RV32IMC 4KB 2-way I-Cache declarative dual AXI4 adapter (`cores/ibex_yq_icache/`, based on `lowRISC/ibex@743aa1ac` with single-line reset-enable for `ICache=1`) |
| **OpenHW CV32E40P-YQ** | https://github.com/Quanlucky/cv32e40p | `f0cf9cee0b72e6b6c4f165b918d78ad359868f85` | **Apache-2.0 WITH SHL-2.1** | `../_cv32e40p_yq_local` (`CV32E40P_YQ_DIR`) | OpenHW CV32E40P 4-stage RV32IMC declarative dual AXI4 adapter (`cores/cv32e40p_yq/`, based on `openhwfoundation/cv32e40p@b353438f` with 4-line logically-equivalent Verilator 5.020 `BLKANDNBLK` syntax fix in `cv32e40p_cs_registers.sv`) |
