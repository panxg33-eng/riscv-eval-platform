# `cores/` — 被测 RISC-V 处理器与统一 AXI4 仿真适配层

## 目录结构与隔离约定

每个接入平台的参评处理器核（或同核扩展消融变体）独占一个子目录。为保持仓库纯净并避免多许可证混杂，外部处理器 RTL 源码统一不拷入本仓库（采用 `open_upstream_pinned` 模式锁定 **40 位完整 Git Commit SHA**，按需克隆至仓外同级目录如 `../_picorv32_local`），仓内仅保留声明式 `core.yaml`、统一 AXI4 适配层 `adapter/` 与轻量裸机启动层 `sw/`。

```text
cores/
├── common/             # 平台共享 C++17 统一仿真底座（受保护只读目录）：
│   ├── sim_soc_base.hpp    # 1 MB SRAM + MMIO 硬件计时器主机采样核验 + 访存延迟/随机反压/退休 PC 采样原语
│   ├── axi4_soc_base.hpp   # 平台统一 Full AXI4 Slave 底座（INCR/WRAP/FIXED 突发、AW/W 解耦、协议自检、单/双口模板驱动）
│   └── axi4_template/      # 标准 AXI4 顶层包装模板（single/dual）与免写 C++ 通用驱动
└── picorv32/           # [平台内置标准冒烟与对比基线核 · AXI4] YosysHQ picorv32_axi (RV32IMC)
    ├── core.yaml
    ├── adapter/
    └── sw/
```

## 构建默认 AXI4 基线仿真器

仿真器二进制默认输出至用户主目录 `$HOME/picorv32-build/`（可通过 `PICORV32_BUILD_DIR` 覆盖）：

```bash
bash cores/picorv32/adapter/build_sim.sh    # -> ~/picorv32-build/Vpicorv32_soc
```

## 接入新参评核必备文件

1. `cores/<core_name>/core.yaml`（须通过 `platform/schemas/core.schema.json` 校验）：声明处理器标识、微架构与总线协议（`axi4` 或 `axi4_lite`）、上游公开 HTTPS 仓库与 40 位 `source.commit`、真实硬件支持的 ISA 扩展与特权级（由 `platform/isa_probe.py` 实测防虚报）、统一 `memory_map` 与外置 `mmio_timer` 计时源；
2. `cores/<core_name>/adapter/`：将处理器顶层桥接为平台标准 **单口 AXI4 (`m_axi_*`)** 或 **哈佛双口 AXI4 (`i_axi_*` + `d_axi_*`)** 端口（模板见 [`cores/common/axi4_template/`](common/axi4_template/README.md)，范例见 [`cores/picorv32/adapter/`](picorv32/adapter/)），直接复用 [`cores/common/axi4_soc_base.hpp`](common/axi4_soc_base.hpp)；
3. `cores/<core_name>/sw/`：裸机 `crt0.S`、`link.ld` 与遵循平台统一串口/停机/计时器寄存器约定的 `simple_system_common.{h,c}`（无 CSR 的纯 RV32I 核将 `instret_source` 设为 `none` 即可自动注入 `-DBENCH_NO_CSR`）；
4. `flow/run_<core_name>.sh`：对齐 [`flow/run_picorv32.sh`](../flow/run_picorv32.sh) 标准构建参数与环境变量透传的编译仿真入口。

完整接入流程与本地自检门禁请参见 [`docs/core-onboarding.md`](../docs/core-onboarding.md)。
