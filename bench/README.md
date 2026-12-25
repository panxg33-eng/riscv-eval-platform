# `bench/` — 公开功能合规测试程序库

## 目录结构（公开 28 项 L1 功能 + 公共裸机运行时）

> **公开/隐藏测试集分离说明**：公开主仓库仅包含 **28 项 L1 功能合规测试**及公共裸机运行时库；性能基准测试集独立存放于受控私有仓库（全量标记 `visibility: hidden`），评测时通过 `runner.py --extra-bench-dir <private_perf_dir>` 动态挂载于独立临时目录运行并在仿真后即刻销毁产物，防止针对性能题过拟合刷分。

```text
bench/
├── common/             # 公共裸机头文件 (bench_ibex.h) 与极简 C 库 (min_libc/)
├── riscv_tests/        # 公开 L1 ISA 指令合规层（20 项：11 rv32ui + 8 rv32um + 1 rv32uc_rvc）与 env/
└── custom/             # 公开 L1 自编微架构与内存校验专项（8 项：m_edge/hazard_chain/branch_stress/mem_align/jump_link/shift_cmp/mem_io_checksum/sig_stream）
```

## 规范要求
- 每个独立测试程序必须配备一份声明式 `test.yaml`（入口与加载地址、ISA 需求、输入数据、结果校验规则、存储模型参数、计时区间与超时阈值）。
- 统一交叉编译生成 `.elf` + `.bin` / `.hex` + `.dis` 产物（公开测试产物输出至 `build/`，禁止提交进 Git；外部挂载的 `visibility: hidden` 测试产物在独立临时目录生成并于仿真后立即销毁）。
