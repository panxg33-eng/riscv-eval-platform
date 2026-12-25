# `flow/` — 统一交叉编译、RTL 仿真与脱敏 EDA 流程入口

## 目录结构
```text
flow/
├── run_picorv32.sh     # PicoRV32 AXI4 基线核交叉编译与 Verilator 仿真入口（新核参照此模板编写 run_<core>.sh）
└── eda_template/       # 脱敏综合/物理实现脚本环境变量占位模板（严禁存放真实 PDK）
```

所有 `run_<core>.sh` 脚本统一支持多类测试目录自动识别（兼容外部挂载的隔离性能测试目录）、自适应 `-march`、反汇编导出（`-M no-aliases`）、`WAVE=1` 波形采集、`PC_HIST=1` 退休 PC 采样以及 `MEM_LATENCY` / `MEM_STALL_SEED` 总线反压透传，供 [`platform/runner.py`](../platform/runner.py) 与 [`platform/repro.py`](../platform/repro.py) 统一调度。

## 涉密工艺文件隔离红线
- 本仓库仅允许保存**纯环境变量占位符的脱敏流程模板**（如 `$PDK_ROOT`、`$STDCELL_LIB`）。
- 任何受 NDA 约束的真实工艺库文件（`.lib`、`.db`、`.gds`、`.lef`、`.spef`、`.sdf` 等）严禁进入本仓库。
