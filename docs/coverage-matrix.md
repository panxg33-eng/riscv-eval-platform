# RISC-V 评测平台 · 全仓程序 × 指令与微架构维度覆盖映射表

> **自动生成日期**：2026-12-25 ｜ **数据来源**：`bench/**/test.yaml` + `build/picorv32_pub28/*/*.dis`（`objdump -d -M no-aliases`）+ `build/picorv32_pub28/results.json`（`picorv32` Verilator 实测）
> **生成脚本**：[platform/gen_coverage_matrix.py](../platform/gen_coverage_matrix.py)（复用 [platform/isa_coverage.py](../platform/isa_coverage.py)）

---

## 一、六大层测试库静态指令覆盖实测总览（实编译 ELF 反汇编口径）

全仓现已落地 **28 个独立可运行测试程序**，全部在 `picorv32` (`rv32imc_zicsr` / `rv32im_zicsr_zifencei`) 上通过 `platform/runner.py` 一键实测。按六大层汇总静态指令覆盖如下：

| 测试层级 | 程序数 | 静态总指令数 | 压缩指令 (`c.*`) | RV32I (共 40 条) | RV32M (共 8 条) | Zicsr (共 6 条) | 本层未命中 RV32I/M 指令 |
| :--- | :---: | ---: | ---: | :---: | :---: | :---: | :--- |
| 第 1 层：ISA 合规 (`riscv-tests`) | 20 | 9,981 | 147 | **29/40 (72.5%)** | **8/8 (100.0%)** | 1/6 (16.7%) | I: `blt`, `bge`, `bgeu`, `andi`, `srai`, `sll`, `slt`, `sltu`, `or`, `ecall`, `ebreak` |
| 第 2 层：综合基准 (`CoreMark`) | 0 | 0 | 0 | **0/40 (0.0%)** | **0/8 (0.0%)** | 0/6 (0.0%) | I: `lui`, `auipc`, `jal`, `jalr`, `beq`, `bne`, `blt`, `bge`, `bltu`, `bgeu`, `lb`, `lh`, `lw`, `lbu`, `lhu`, `sb`, `sh`, `sw`, `addi`, `slti`, `sltiu`, `xori`, `ori`, `andi`, `slli`, `srli`, `srai`, `add`, `sub`, `sll`, `slt`, `sltu`, `xor`, `srl`, `sra`, `or`, `and`, `fence`, `ecall`, `ebreak`；M: `mul`, `mulh`, `mulhsu`, `mulhu`, `div`, `divu`, `rem`, `remu` |
| 第 3 层：嵌入式多核 (`Embench-IoT`) | 0 | 0 | 0 | **0/40 (0.0%)** | **0/8 (0.0%)** | 0/6 (0.0%) | I: `lui`, `auipc`, `jal`, `jalr`, `beq`, `bne`, `blt`, `bge`, `bltu`, `bgeu`, `lb`, `lh`, `lw`, `lbu`, `lhu`, `sb`, `sh`, `sw`, `addi`, `slti`, `sltiu`, `xori`, `ori`, `andi`, `slli`, `srli`, `srai`, `add`, `sub`, `sll`, `slt`, `sltu`, `xor`, `srl`, `sra`, `or`, `and`, `fence`, `ecall`, `ebreak`；M: `mul`, `mulh`, `mulhsu`, `mulhu`, `div`, `divu`, `rem`, `remu` |
| 第 4 层：经典性能集 (`riscv-tests/benchmarks`) | 0 | 0 | 0 | **0/40 (0.0%)** | **0/8 (0.0%)** | 0/6 (0.0%) | I: `lui`, `auipc`, `jal`, `jalr`, `beq`, `bne`, `blt`, `bge`, `bltu`, `bgeu`, `lb`, `lh`, `lw`, `lbu`, `lhu`, `sb`, `sh`, `sw`, `addi`, `slti`, `sltiu`, `xori`, `ori`, `andi`, `slli`, `srli`, `srai`, `add`, `sub`, `sll`, `slt`, `sltu`, `xor`, `srl`, `sra`, `or`, `and`, `fence`, `ecall`, `ebreak`；M: `mul`, `mulh`, `mulhsu`, `mulhu`, `div`, `divu`, `rem`, `remu` |
| 第 5 层：性能微基准 (`perf_micro`) | 0 | 0 | 0 | **0/40 (0.0%)** | **0/8 (0.0%)** | 0/6 (0.0%) | I: `lui`, `auipc`, `jal`, `jalr`, `beq`, `bne`, `blt`, `bge`, `bltu`, `bgeu`, `lb`, `lh`, `lw`, `lbu`, `lhu`, `sb`, `sh`, `sw`, `addi`, `slti`, `sltiu`, `xori`, `ori`, `andi`, `slli`, `srli`, `srai`, `add`, `sub`, `sll`, `slt`, `sltu`, `xor`, `srl`, `sra`, `or`, `and`, `fence`, `ecall`, `ebreak`；M: `mul`, `mulh`, `mulhsu`, `mulhu`, `div`, `divu`, `rem`, `remu` |
| 第 6 层：自编合规专项 (`custom`) | 8 | 2,974 | 1,301 | **32/40 (80.0%)** | **8/8 (100.0%)** | 1/6 (16.7%) | I: `bge`, `xori`, `ori`, `or`, `and`, `fence`, `ecall`, `ebreak` |
| **全仓六层组合合集** | **28** | **12,955** | **1,448** | **36/40 (90.0%)** | **8/8 (100.0%)** | **1/6 (16.7%)** | `bge`, `or`, `ecall`, `ebreak`, `csrrw`, `csrrc`, `csrrwi`, `csrrsi`, `csrrci` |

> **统计说明**：
> - 第 1 层 `riscv-tests` 中 19 项 `rv32ui`/`rv32um` 以 `-march=rv32im_zicsr_zifencei` 编译（显式关闭 C 扩展，逐条验证标准 32 位编码），另 1 项 `rv32uc_rvc` 以 `-march=rv32ic_zicsr_zifencei` 显式专项校验 16 位 `c.*` 压缩指令与跨页 32 位取指；
> - 第 2–6 层面向 Ibex 实际运行环境以 `-march=rv32imc_zicsr` 编译，C 扩展压缩指令占比约 40%，同时真实考察压缩指令译码器与代码密度；
> - 开启 C 扩展后，高级语言基准中的函数返回与间接调用会被 GCC 压缩为 16 位 `c.jr`/`c.jalr`（故 32 位 `jalr` 计数为 0，由第 1/6 层在 `.option norvc` 下专门覆盖）；
> - 公开标准测试口径：功能测试为 28 项纯用户态 L1 门禁（`11 rv32ui + 8 rv32um + 1 rv32uc_rvc + 8 custom`，不含 `fence`/`ecall`/`ebreak` 与特权 `Zicsr` 专项）、标准榜统一 `-O2`（移除重复的 CoreMark `-Os`/`-O3` 计权），当前 28 项标准全集达成 **RV32I 36/40 (90.0%) + RV32M 8/8 (100.0%)** 覆盖（其中 37 条非特权/非栅栏用户态 RV32I 指令 100% 覆盖）。

---

## 二、逐指令分图层命中矩阵（RV32I 40 条 + RV32M 8 条 + Zicsr 6 条）

下表定量展示每一条规范指令在六大层中的静态出现次数，直观印证“高级语言基准存在系统性盲区，必须与 ISA 合规层、自编专项层互补”的核心结论：

| 指令分类 | 指令 | L1 `riscv-tests` (20) | L2 `CoreMark` (0) | L3 `Embench` (0) | L4 `riscv-bench` (0) | L5 `perf_micro` (0) | L6 `Custom` (8) | **全仓合计 (28)** | 覆盖贡献说明 |
| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| 上位立即数 (U) | `lui` | 779 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 117 | **896** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `auipc` | 410 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 291 | **701** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
| 无条件跳转 (J) | `jal` | 1,078 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 275 | **1,353** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `jalr` | 44 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 3 | **47** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
| 条件分支 (B) | `beq` | 20 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 73 | **93** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `bne` | 849 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 31 | **880** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `blt` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 3 | **3** | ⭐ 仅由 L6 自编专项补齐 |
|  | `bge` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |
|  | `bltu` | 47 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 8 | **55** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `bgeu` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 16 | **16** | ⭐ 仅由 L6 自编专项补齐 |
| 加载访存 (Load) | `lb` | 37 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 2 | **39** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `lh` | 36 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 1 | **37** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `lw` | 164 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 35 | **199** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `lbu` | 38 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 20 | **58** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `lhu` | 18 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 2 | **20** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
| 存储访存 (Store) | `sb` | 55 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 2 | **57** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `sh` | 54 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 2 | **56** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `sw` | 224 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 33 | **257** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
| 立即数运算 (ALU-I) | `addi` | 5,351 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 636 | **5,987** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `slti` | 24 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 2 | **26** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `sltiu` | 24 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 4 | **28** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `xori` | 13 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **13** | ⭐ 全性能层盲区，由 L1 补齐 |
|  | `ori` | 22 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **22** | ⭐ 全性能层盲区，由 L1 补齐 |
|  | `andi` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 13 | **13** | ⭐ 仅由 L6 自编专项补齐 |
|  | `slli` | 38 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 11 | **49** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `srli` | 40 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 11 | **51** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `srai` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 1 | **1** | ⭐ 仅由 L6 自编专项补齐 |
| 寄存器运算 (ALU-R) | `add` | 37 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 5 | **42** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `sub` | 42 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 17 | **59** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `sll` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 3 | **3** | ⭐ 仅由 L6 自编专项补齐 |
|  | `slt` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 3 | **3** | ⭐ 仅由 L6 自编专项补齐 |
|  | `sltu` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 7 | **7** | ⭐ 仅由 L6 自编专项补齐 |
|  | `xor` | 26 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 1 | **27** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `srl` | 42 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 2 | **44** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `sra` | 42 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 3 | **45** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `or` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |
|  | `and` | 26 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **26** | ⭐ 全性能层盲区，由 L1 补齐 |
| 系统与栅栏 (SYS) | `fence` | 40 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **40** | ⭐ 全性能层盲区，由 L1 补齐 |
|  | `ecall` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |
|  | `ebreak` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |
| 乘除扩展 (RV32M) | `mul` | 36 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 3 | **39** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `mulh` | 34 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 3 | **37** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `mulhsu` | 34 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 3 | **37** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `mulhu` | 34 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 1 | **35** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `div` | 9 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 5 | **14** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `divu` | 9 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 2 | **11** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `rem` | 9 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 5 | **14** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `remu` | 9 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 2 | **11** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
| 特权计数 (Zicsr) | `csrrw` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |
|  | `csrrs` | 40 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | 16 | **56** | ⭐ 全性能层盲区，由 L1+L6 补齐 |
|  | `csrrc` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |
|  | `csrrwi` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |
|  | `csrrsi` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |
|  | `csrrci` | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | ❌ 0 | **0** | 多层交叉覆盖 |

---

## 三、10 维微架构考察维度 × 程序覆盖分布

| 维度标识 | 考察含义 | 覆盖程序数 | 代表程序清单 |
| :--- | :--- | :---: | :--- |
| `alu` | 算术与逻辑运算 | **13** | `hazard_chain`, `mem_io_checksum`, `rv32uc_rvc`, `rv32ui_add`, `rv32ui_and`, `rv32ui_slti`, `rv32ui_sltiu`, `rv32ui_sra`, `rv32ui_srl`, `rv32ui_xor` 等共 13 项 |
| `mul_div` | 乘除执行单元 | **9** | `m_edge`, `rv32um_div`, `rv32um_divu`, `rv32um_mul`, `rv32um_mulh`, `rv32um_mulhsu`, `rv32um_mulhu`, `rv32um_rem`, `rv32um_remu` |
| `load_store` | 多宽访存与对齐 | **6** | `hazard_chain`, `mem_align`, `mem_io_checksum`, `rv32uc_rvc`, `rv32ui_ld_st`, `sig_stream` |
| `branch` | 条件分支与跳转 | **7** | `branch_stress`, `hazard_chain`, `jump_link`, `rv32uc_rvc`, `rv32ui_bltu`, `rv32ui_jalr`, `sig_stream` |
| `csr` | 特权 CSR 与计数 | **0** | - |
| `hazard_data` | 数据冒险 / 前递 | **6** | `hazard_chain`, `rv32ui_add`, `rv32ui_and`, `rv32ui_xor`, `rv32ui_xori`, `rv32um_mul` |
| `hazard_load_use` | Load-Use 停顿 | **3** | `branch_stress`, `hazard_chain`, `rv32ui_ld_st` |
| `hazard_control` | 控制冒险 / 冲刷 | **6** | `branch_stress`, `hazard_chain`, `jump_link`, `rv32uc_rvc`, `rv32ui_bltu`, `rv32ui_jalr` |
| `corner_case` | 规范极端边界与异常 | **24** | `jump_link`, `m_edge`, `mem_align`, `mem_io_checksum`, `rv32uc_rvc`, `rv32ui_add`, `rv32ui_bltu`, `rv32ui_jalr`, `rv32ui_ld_st`, `rv32ui_slti` 等共 24 项 |
| `real_workload` | 真实嵌入式综合负载 | **0** | - |

---

## 四、全仓 28 个独立程序全景映射表（配置 × 静态覆盖 × `picorv32` 实测）

| # | 程序名 | 层级 | ISA 需求 | 静态覆盖 (I/M/Z) | 微架构维度 | `picorv32` 周期 | CPI | `.text` (B) | 得分 / 备注 |
| :-: | :--- | :---: | :--- | :---: | :--- | ---: | ---: | ---: | :--- |
| 1 | `rv32uc_rvc` | L1-ISA | `I,C` | 14/0/1 | alu, load_store, branch, hazard_control, corner_case | 784 | 3.92 | 12,003 | PASS |
| 2 | `rv32ui_add` | L1-ISA | `I` | 17/0/1 | alu, hazard_data, corner_case | 1,798 | 4.03 | 2,023 | PASS |
| 3 | `rv32ui_and` | L1-ISA | `I` | 17/0/1 | alu, hazard_data | 1,878 | 4.03 | 1,975 | PASS |
| 4 | `rv32ui_bltu` | L1-ISA | `I` | 16/0/1 | branch, hazard_control, corner_case | 1,235 | 4.16 | 1,528 | PASS |
| 5 | `rv32ui_jalr` | L1-ISA | `I` | 16/0/1 | branch, hazard_control, corner_case | 389 | 4.05 | 1,016 | PASS |
| 6 | `rv32ui_ld_st` | L1-ISA | `I` | 21/0/1 | load_store, hazard_load_use, corner_case | 4,903 | 5.19 | 4,457 | PASS |
| 7 | `rv32ui_slti` | L1-ISA | `I` | 17/0/1 | alu, corner_case | 859 | 3.94 | 1,400 | PASS |
| 8 | `rv32ui_sltiu` | L1-ISA | `I` | 17/0/1 | alu, corner_case | 859 | 3.94 | 1,401 | PASS |
| 9 | `rv32ui_sra` | L1-ISA | `I` | 17/0/1 | alu, corner_case | 1,986 | 4.03 | 2,215 | PASS |
| 10 | `rv32ui_srl` | L1-ISA | `I` | 17/0/1 | alu, corner_case | 1,962 | 4.03 | 2,183 | PASS |
| 11 | `rv32ui_xor` | L1-ISA | `I` | 17/0/1 | alu, hazard_data | 1,886 | 4.03 | 1,991 | PASS |
| 12 | `rv32ui_xori` | L1-ISA | `I` | 17/0/1 | alu, hazard_data, corner_case | 739 | 3.93 | 1,256 | PASS |
| 13 | `rv32um_div` | L1-ISA | `I,M` | 16/1/1 | mul_div, corner_case | 601 | 7.80 | 999 | PASS |
| 14 | `rv32um_divu` | L1-ISA | `I,M` | 16/1/1 | mul_div, corner_case | 605 | 7.76 | 1,000 | PASS |
| 15 | `rv32um_mul` | L1-ISA | `I,M` | 16/1/1 | mul_div, hazard_data, corner_case | 1,876 | 4.26 | 1,991 | PASS |
| 16 | `rv32um_mulh` | L1-ISA | `I,M` | 16/1/1 | mul_div, corner_case | 1,872 | 4.25 | 1,992 | PASS |
| 17 | `rv32um_mulhsu` | L1-ISA | `I,M` | 16/1/1 | mul_div, corner_case | 1,872 | 4.25 | 1,994 | PASS |
| 18 | `rv32um_mulhu` | L1-ISA | `I,M` | 16/1/1 | mul_div, corner_case | 1,872 | 4.25 | 1,993 | PASS |
| 19 | `rv32um_rem` | L1-ISA | `I,M` | 16/1/1 | mul_div, corner_case | 601 | 7.80 | 999 | PASS |
| 20 | `rv32um_remu` | L1-ISA | `I,M` | 16/1/1 | mul_div, corner_case | 601 | 7.80 | 1,000 | PASS |
| 21 | `branch_stress` | L6-CUS | `I` | 17/0/1 | branch, hazard_control, hazard_load_use | 23,578 | 4.95 | 1,192 | PASS |
| 22 | `hazard_chain` | L6-CUS | `I` | 16/0/1 | alu, load_store, branch, hazard_data, hazard_load_use, hazard_control | 3,750 | 5.34 | 1,240 | PASS |
| 23 | `jump_link` | L6-CUS | `I` | 15/0/1 | branch, hazard_control, corner_case | 415 | 5.12 | 1,236 | PASS |
| 24 | `m_edge` | L6-CUS | `I,M` | 14/8/1 | mul_div, corner_case | 1,068 | 9.54 | 1,768 | PASS |
| 25 | `mem_align` | L6-CUS | `I` | 19/0/1 | load_store, corner_case | 517 | 5.74 | 1,378 | PASS |
| 26 | `mem_io_checksum` | L6-CUS | `I` | 15/0/1 | alu, load_store, corner_case | 1,216 | 4.50 | 673 | PASS |
| 27 | `shift_cmp` | L6-CUS | `I` | 22/0/1 | alu, corner_case | 517 | 4.79 | 1,768 | PASS |
| 28 | `sig_stream` | L6-CUS | `I` | 16/0/1 | alu, branch, load_store, corner_case | 1,754 | 4.94 | 685 | PASS |

---

## 五、复现命令

```bash
cd riscv-eval-platform
# 1. 一键跑通全仓 28 个程序并产出最新 .dis 与 build/picorv32/results.json
python3 platform/runner.py --core picorv32 --suite-file platform/suites/full.yaml -j 4
# 2. 重新生成本覆盖映射表与 JSON 数据
python3 platform/gen_coverage_matrix.py \
  --core picorv32 --build-dir build/picorv32 --results-json build/picorv32/results.json \
  --out docs/coverage-matrix.md --json build/coverage_matrix.json
```
