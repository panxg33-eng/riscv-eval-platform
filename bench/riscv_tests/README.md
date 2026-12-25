# `bench/riscv_tests/` — ISA 指令合规层（精选 20 用例：11 RV32UI + 8 RV32UM + 1 RV32UC）

本目录收录从官方 `riscv-software-src/riscv-tests`（commit `5cb0e0f`，BSD-3-Clause，见 [LICENSE](LICENSE)）精选的 **20 个**纯用户态 L1 汇编指令合规测试（11 个 `RV32UI` + 8 个 `RV32UM` + 1 个 `RV32UC`），上游 `.S` 测试主体**一字未改**，通过 `env/` 目录（及各核 `cores/*/sw/riscv_test.h`）统一采用外置 MMIO 计时器（`TIMER_MTIME @ 0x0003_0000`）零侵入运行。

## 目录结构

```text
bench/riscv_tests/
├── LICENSE                 # 上游 BSD-3-Clause 协议原文
├── env/
│   ├── link.ld             # 统一 SRAM 链接脚本（RAM=0x100000, 入口=0x100080）
│   ├── riscv_test.h        # 统一适配宏（tohost→UART 汇报、SIM_CTRL 停机、MMIO TIMER_MTIME 采集）
│   └── test_macros.h       # 上游 riscv-tests 标量测试宏原文（未改动）
├── rv32ui_<op>/            # 11 个 RV32I 基础整数指令用例
├── rv32um_<op>/            # 8 个 RV32M 乘除指令用例（全覆盖 RV32M 全部 8 条乘除指令）
└── rv32uc_rvc/             # 1 个 RV32C 压缩指令专项（覆盖 25+ 条 16 位 c.* 指令与跨 4KB 页边界 32 位取指）
```

## 选型原则

1. **补齐高级语言基准的指令盲区**：针对性覆盖纯 C 编译器在常规负载中极少生成的边界指令（如 `slti`、`sltiu`、`srl`、`sra`、`mulh`、`mulhsu`、`div`、`divu`、`rem`、`remu`）。
2. **三类标准分榜精准分层**：`rv32ui_*`（11 项，仅要求 `I`）适用于全部 `RV32I`/`RV32IM`/`RV32IMC` 榜；`rv32um_*`（8 项，要求 `I,M`）适用于 `RV32IM`/`RV32IMC` 榜；`rv32uc_rvc`（1 项，要求 `I,C`）面向 `RV32IMC` 榜显式验真 16 位压缩指令编码及跨 4KB 页边界非对齐 32 位取指。
3. **覆盖全功能大类**：`add`、`and`、`xor`、`xori`、`bltu`、`jalr`、`ld_st`（验证全 5 Load + 3 Store 宽度及访存旁路）+ 全 8 项 `rv32um` + `rv32uc_rvc`。

## 快速运行与校验

```bash
# 编译并仿真单个用例（rv32ui/um 默认 -march=rv32im_zicsr_zifencei 测标准 32 位编码）
bash flow/run_picorv32.sh bench/riscv_tests/rv32ui_add 500000

# 运行 RV32C 压缩指令专项（自动按 -march=rv32ic_zicsr 启用 C 扩展）
python3 platform/runner.py --core picorv32 --filter '^rv32uc_rvc$' --no-html

# 校验 test.yaml 与串口日志判定
python3 platform/validate_schema.py \
  bench/riscv_tests/rv32uc_rvc/test.yaml \
  --log build/picorv32/rv32uc_rvc/run/picorv32_sim.log
```
