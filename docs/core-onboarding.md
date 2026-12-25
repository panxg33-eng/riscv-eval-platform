# RISC-V 处理器核接入与 PR 评测指南 (`core-onboarding.md`)

本文档说明如何将一款开源或自研 RISC-V 处理器核接入 `riscv-eval-platform`，并通过自动化硬件探针、统一总线契约与 GitHub Actions 评测门禁参与横向打榜。

---

## 一、提交边界与不可变源码溯源机制

为保持公开主仓库轻量、协议清晰并防止评测环境污染，平台采用 **外部上游锁定溯源模式（`open_upstream_pinned`）**：

1. **严禁将整份处理器 RTL 源码直接拷入本仓库**：被测核源码应托管于独立的公开 GitHub 仓库，并在 `cores/<core_name>/core.yaml` 的 `source.upstream` 与 `source.commit` 中**锁定 40 位完整 Git Commit SHA**（禁止填写分支名、浮动 Tag 或短哈希）。
2. **严禁提交编译产物与涉密工艺文件**：任何 `.elf`、`.bin`、`.vcd`、`build/` 目录以及商业 PDK/EDA 文件（`.lib`、`.db`、`.gds`、`.lef`、`.spef`、`.sdf`）均会被安全扫描门禁直接拦截。
3. **构建期确定性指纹与快照溯源**：云端 CI 拉取锁定的 40 位 Commit 源码后，自动计算整棵 RTL 源码树的确定性内容哈希 `rtl_tree_sha256`，并与适配器哈希、仿真器二进制哈希、测试集指纹绑定生成 `provenance.json` 随成绩单归档。

---

## 二、新核接入必备目录结构（平台受控纯声明式 AXI4 接入）

所有新提交参评核统一通过平台受保护的 **Full AXI4 / AXI4-Lite 通用构建与运行入口**（[`cores/common/build_axi4_sim.sh`](../cores/common/build_axi4_sim.sh) + [`flow/run_axi4_core.sh`](../flow/run_axi4_core.sh) + [`cores/common/axi4_template/`](../cores/common/axi4_template/README.md)）接入，**严禁参赛 PR 提交任何宿主机可执行 Shell 或 C/C++ 代码**（内置基线核 [`cores/picorv32/`](../cores/picorv32/) 保留传统范例兼容）：

```text
cores/<core_name>/
├── core.yaml               # 处理器声明文件（sim.run_script 固定填 flow/run_axi4_core.sh）
├── adapter/
│   ├── <core>_soc.sv       # 顶层 RTL 桥接包装（对齐单口 m_axi_* 或双口 i_axi_* + d_axi_* 标准端口）
│   └── rtl_files.f         # 纯声明式 RTL 清单（rtl:/adapter:/incdir:/define:，由平台 build_axi4_sim.sh 解析）
└── sw/                     # 裸机启动与平台标准 MMIO 运行时（必须与平台计时/串口契约严格一致）
    ├── crt0.S              # 复位入口 0x00100080、初始化栈与 .bss、跳转 main
    ├── link.ld             # 统一 SRAM 起始 0x00100000，容量 1 MB
    ├── simple_system_regs.h / simple_system_common.{h,c}
    └── riscv_test.h
```

> **提交路径白名单与防作弊 TCB 约束**：参赛 PR 仅允许新增或修改所属 `cores/<core_name>/` 及 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) 中的许可证声明，严禁新增自定义 `flow/run_<core_name>.sh`、严禁在 `cores/<core_name>/adapter/` 下提交 `.sh`/`.cpp`/`.c`/`.py`/`Makefile` 等宿主机可执行代码，亦严禁修改 `platform/`、`cores/common/`、`bench/`、`scripts/`、`history/` 或 `.github/`。

`cores/<core_name>/adapter/rtl_files.f` 声明式示例：

```text
# 引入上游 RTL 目录（相对上游仓库根）与适配器顶层包装（相对 adapter/）
incdir:rtl:rtl/include
define:ENABLE_MUL=1
rtl:rtl/my_core_pkg.sv
rtl:rtl/my_core_top.sv
adapter:my_core_soc.sv
```

---

## 三、平台统一公平底座契约（所有参评核必须对齐）

为确保多核横向打榜具备**同内存布局、同编译器优化、同计时基准**，所有接入核必须严格遵循以下 6 项内存地址映射（调度器与主机仿真底座在运行时执行双向核验）：

| 外设 / 区域 | 地址 / 大小 | 行为规范 |
| :--- | :--- | :--- |
| **统一 SRAM 起始 (`ram_base`)** | `0x0010_0000` | 1 MB 读写内存，加载裸机 `.bin` 镜像 |
| **统一 SRAM 大小 (`ram_size`)** | `0x0010_0000` (1 MB) | 容纳 `.text`、`.rodata`、`.data`、`.bss` 与栈空间 |
| **程序复位入口 (`entry`)** | `0x0010_0080` | 复位释放后首条指令 PC（`0x0010_0000`~`0x0010_007F` 预留给异常入口） |
| **虚拟串口 (`uart_out`)** | `0x0002_0000` | 写低 8 位字符直接追加输出至串口日志 |
| **仿真停机 (`halt_addr`)** | `0x0002_0008` | 写最低位为 `1` 的非零值触发正常停机并返回退出码 `0` |
| **硬件计时器 (`timer_base`)** | `0x0003_0000` | `0x30000`=`MTIME` 低 32 位、`0x30004`=`MTIMEH` 高 32 位（由平台 C++ 底座每拍自增，**全平台唯一权威周期计时源**，主机底座自动交叉校验上报周期防篡改） |

**Verilator 仿真器标准命令行参数**（复用 [`cores/common/axi4_template/`](../cores/common/axi4_template/README.md) 即可自动获得，无需手写 C++ 解析）：
- `--bin=<prog.bin>`：加载原始二进制镜像至 `0x0010_0000`；
- `--log=<uart.log>`：串口输出文件路径；
- `-c <max_cycles>`：最大仿真周期上限；
- `--vcd=<wave.vcd>`（可选）：当 `WAVE=1` 时导出 VCD 波形供失败诊断；
- `--load-data <file>@<addr>` / `--dump-mem <addr>:<len>:<out_file>`：外部测试向量加载与内存结果区/签名导出；
- `--mem-latency <N>` / `--mem-stall-seed <seed>` / `--mem-stall-max <M>`：统一 AXI4 底座内置的固定访存等待与确定性随机总线反压门禁参数；
- `--pc-hist=<out.txt>`（可选）：顶层暴露只读退休指令观测信号 `retire_valid` / `retire_pc` 时，导出零侵入退休 PC 直方图。

---

## 四、`core.yaml` 标准模板

新建 `cores/<core_name>/core.yaml` 后，请运行 `python3 platform/validate_schema.py cores/<core_name>/core.yaml` 校验：

```yaml
schema_version: 1
name: my_core
display_name: "Example RISC-V Core (RV32IMC)"
description: "简述微架构流水线级数、分支预测、乘除法单元与总线特征。"
role: standard  # standard=正式参评核；ablation=同核扩展消融对照配置
microarch:
  architecture: "3-stage in-order pipeline"
  language: SystemVerilog  # SystemVerilog | Verilog | Chisel | VHDL
  bus_protocol: axi4       # axi4 | axi4_lite
  params:
    ENABLE_MUL: 1
    ENABLE_COMPRESSED: 1
  cache:
    has_cache: false
    icache_kb: 0
    dcache_kb: 0
    policy: none
    label: "无 Cache"      # 如具备缓存可填 `4KB I$ + 4KB WT D$`
source:
  upstream: "https://github.com/org/my_core"
  commit: "0123456789abcdef0123456789abcdef01234567"  # 必填 40 位完整 Git Commit SHA
  license: "Apache-2.0"
  local_env: MY_CORE_DIR                              # 必须以 _DIR 结尾的大写环境变量名
  default_local_dir: "../_my_core_local"              # 必须指向主仓同级 ../_<name>_local 目录
isa:
  xlen: 32
  default_march: rv32imc_zicsr
  mabi: ilp32
  extensions: [I, M, C, Zicsr, Zifencei, Zicntr]
  priv_modes: [M]  # 如实声明硬件实现的特权模式（无特权填 []；平台硬件探针会实测拦截虚报）
memory_map:
  ram_base: 0x00100000
  ram_size: 0x00100000
  entry: 0x00100080
  uart_out: 0x00020000
  halt_addr: 0x00020008
  timer_base: 0x00030000
sim:
  backend: verilator
  run_script: flow/run_axi4_core.sh
  bus_topology: single       # single (单口 m_axi_*) | dual (哈佛双口 i_axi_* + d_axi_*)
  top_module: my_core_soc
  rtl_filelist: cores/my_core/adapter/rtl_files.f
  log_file: my_core_sim.log
  timeout_regex: 'Simulation timeout of \d+ cycles reached'
  cycle_scale: 1
metrics_support:
  cycles_source: mmio_timer
  instret_source: minstret  # minstret | rdinstr | none
provenance:
  submission_mode: open_upstream_pinned
```

---

## 五、本地自检与 GitHub Pull Request 提交流程

在发起 PR 前，请在本地 Linux 环境依次验证以下 4 项准入门禁：

```bash
# 1. 克隆锁定版本的上游 RTL 到同级目录并通过平台统一受控脚本构建 Verilator 仿真器
git clone https://github.com/org/my_core.git ../_my_core_local
git -C ../_my_core_local checkout <40位Commit_SHA>
bash cores/common/build_axi4_sim.sh --core my_core

# 2. 运行安全扫描、PR 策略门禁与 Schema 校验
python3 scripts/check_sensitive_files.py --mode git
python3 scripts/check_pr_policy.py --core my_core
python3 platform/validate_schema.py cores/*/core.yaml platform/suites/*.yaml bench/*/*/test.yaml

# 3. 硬件 ISA 真伪探针核验（确认无扩展或特权级虚报；第三方核推荐启用 --sandbox docker）
python3 platform/isa_probe.py --core my_core --sandbox docker

# 4. 公开 28 项 L1 功能合规全集 + 随机总线反压准入测试
python3 platform/runner.py --core my_core --suite-file platform/suites/full.yaml --verify-isa --sandbox docker -j 4
python3 platform/runner.py --core my_core --suite-file platform/suites/smoke.yaml --sandbox docker --mem-stall-seed 42 --mem-stall-max 3 -j 4
```

若任一公开测试出现失败，可运行 `python3 platform/repro.py --core my_core --wave` 自动打包带 `.vcd` 波形、反汇编与串口日志的独立复现包进行定位；全部通过后推送特性分支 `feat/cores-<core_name>` 并向 `main` 发起 Pull Request。
