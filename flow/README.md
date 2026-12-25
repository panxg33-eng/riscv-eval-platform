# `flow/` — 统一交叉编译、RTL 仿真与脱敏 EDA 流程入口

## 目录结构
```text
flow/
├── run_axi4_core.sh    # 平台统一受控的 AXI4 参评核交叉编译与 Verilator 仿真入口（新参评核 PR 强制复用）
├── run_picorv32.sh     # 内置 PicoRV32 AXI4 基线核兼容入口
└── eda_template/       # 脱敏综合/物理实现脚本环境变量占位模板（严禁存放真实 PDK）
```

平台受控入口 `flow/run_axi4_core.sh`（以及内置基线兼容入口 `flow/run_picorv32.sh`）统一支持多类测试目录自动识别（兼容外部挂载的隔离性能测试目录）、自适应 `-march`、标准榜锁定 `-O2`、反汇编导出（`-M no-aliases`）、`WAVE=1` 波形采集、`PC_HIST=1` 退休 PC 采样以及 `MEM_LATENCY` / `MEM_STALL_SEED` 总线反压透传，供 [`platform/runner.py`](../platform/runner.py)、[`platform/isa_probe.py`](../platform/isa_probe.py)、[`platform/dynamic_profile.py`](../platform/dynamic_profile.py) 与 [`platform/repro.py`](../platform/repro.py) 统一调度。

## 涉密工艺文件隔离红线
- 本仓库仅允许保存**纯环境变量占位符的脱敏流程模板**（如 `$PDK_ROOT`、`$STDCELL_LIB`）。
- 任何受 NDA 约束的真实工艺库文件（`.lib`、`.db`、`.gds`、`.lef`、`.spef`、`.sdf` 等）严禁进入本仓库。
