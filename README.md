# RISC-V 自动化评测与打榜平台 (`riscv-eval-platform`)

[![CI](https://github.com/panxg33-eng/riscv-eval-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/panxg33-eng/riscv-eval-platform/actions/workflows/ci.yml)

面向开源与自研 RISC-V 处理器的**标准化、可复现、防作弊程序级自动化功能合规验收与横向性能打榜基础设施**。

> [!IMPORTANT]
> ### 参赛核接入速查（提交 PR 前必读）
>
> **1. 提交流程（严禁直接推送 `main`）**
> - Fork 本仓库并基于最新 `main` 创建特性分支（命名如 `feat/cores-<核名>`）→ 按规范添加参评核适配文件 → 发起 **Pull Request (PR)**；
> - 提交 PR 后，GitHub Actions 自动执行 **敏感文件与 PR 路径边界校验、硬件 ISA 真伪探针、公开 28 项 L1 功能合规门禁、随机总线反压准入测试、40 位上游 Commit 溯源快照验真**，并在受控隔离环境中完成私有隐藏性能集打榜，自动向 PR 输出双维成绩单与离线可视化报告；
> - **三类 ISA 标准分榜**：根据硬件实测支持的指令集自动归入 **`RV32I` 榜（18 项 L1 功能）** / **`RV32IM` 榜（27 项 L1 功能）** / **`RV32IMC` 榜（28 项 L1 功能，含 `rv32uc_rvc` 压缩指令专项）**，标准榜统一采用 **`-O2` 编译**与**统一外置 MMIO 计时（`0x0003_0000`，主机 C++ 底座交叉防篡改校验）**；**性能极限榜**独立支持多编译优化探索。
>
> **2. 接入新处理器核提交清单**（统一通过平台受控的 **AXI4 零脚本声明式入口** [`cores/common/build_axi4_sim.sh`](cores/common/build_axi4_sim.sh) + [`flow/run_axi4_core.sh`](flow/run_axi4_core.sh) + [`cores/common/axi4_template/`](cores/common/axi4_template/README.md) 接入；内置基线范例 [`cores/picorv32/`](cores/picorv32/)）
> - `cores/<核名>/core.yaml`：声明上游公开仓库 HTTPS 地址（`source.upstream`）、40 位完整 Commit SHA（`source.commit`）、总线协议（`axi4` / `axi4_lite`）、`sim.run_script: flow/run_axi4_core.sh`、真实支持的 ISA 扩展与特权模式及片上缓存结构；
> - `cores/<核名>/adapter/`：仅提交对齐单口 `m_axi_*` 或哈佛双口 `i_axi_* + d_axi_*` 的纯 RTL 顶层包装（`<核名>_soc.sv`）与声明式文件清单 `rtl_files.f`（禁止提交自定义 `.sh`/`.cpp` 宿主机可执行代码）；
> - `cores/<核名>/sw/`：遵循平台统一内存映射与 MMIO 计时契约的裸机启动与运行时文件（严禁篡改计时读取）。
>
> **3. 三条安全与公平红线（触发即被 CI 自动拦截）**
> - ❌ **禁止**将第三方或自研核整份 RTL 源码直接拷入本仓库（统一通过 `core.yaml` 锁定外部仓库 40 位 Commit 按需拉取）；
> - ❌ **禁止**触碰平台公共评测代码（`platform/`、`cores/common/`、`bench/`、`scripts/`、`history/`、`.github/`）或提交任何编译/波形产物（`build/`、`*.elf`、`*.vcd`）；
> - ❌ **严禁**提交任何晶圆厂涉密工艺库或商业 EDA 文件（`.lib` / `.db` / `.gds` / `.lef` / `.spef` / `.sdf`）。
>
> **完整指南**：提交规范见 [`CONTRIBUTING.md`](CONTRIBUTING.md) ｜ 新核接入契约见 [`docs/core-onboarding.md`](docs/core-onboarding.md) ｜ 底座说明见 [`cores/README.md`](cores/README.md)

---

## 核心架构与特性

```text
bench/    (公开 28 项 L1 功能合规测试集: riscv-tests 20 + Custom 8 + min_libc；私有隐藏性能基准集独立隔离挂载)
   │
   ▼
flow/     (统一 GCC 交叉编译 [标准榜锁定 -O2] & Verilator 仿真调度，支持总线反压、波形导出与退休 PC 采样)
   │
   ▼
cores/    (统一 Full AXI4 Slave 仿真底座 & 免写 C++ 模板 + 默认 AXI4 基线核 picorv32)
   │
   ▼
platform/ (硬件 ISA 探针 · 6 态并行调度 · 主机计时防篡改核验 · Docker 断网沙箱 · 场景 A 溯源快照 · 哈希链历史榜单 · 零 CDN 交互报告)
```

- **公开功能集（28 项）+ 私有隐藏性能集严格盲测物理分离**：公开主仓 `bench/` 提供 **28 项纯用户态 L1 功能合规测试**（11 `rv32ui` + 8 `rv32um` + 1 `rv32uc_rvc` + 8 `custom`，零 `Zicsr` 依赖）；性能评测基准集置于独立私有隐藏仓库（全量 `visibility: hidden`），评测时通过 `--extra-bench-dir` 动态隔离挂载并在运行后即刻销毁临时产物，对外公开产物（`results.json` / `compare_*.json` / `report.html` / PR 成绩单 / 历史账本 / 动态画像）统一隐藏真实题名（匿名化为 `hidden_perf_XX` / `hidden_func_XX` 或赛道聚合）并脱敏失败细节，彻底防止针对测试集过拟合刷分。
- **全平台统一 MMIO 计时与主机侧防篡改核验**：周期计数 `CYCLES` 统一采集自平台 C++ 底座外置 64 位硬件计时器 `TIMER_MTIME`（`0x0003_0000`），底座同步记录真实仿真总拍数与每次 MMIO 计时器采样时间戳，由调度器自动交叉核验串口上报周期，精准拦截软件或顶层胶水伪造低周期行为。
- **统一 Full AXI4 仿真底座与免写 C++ 模板**：内置 [`cores/common/axi4_soc_base.hpp`](cores/common/axi4_soc_base.hpp)（支持 `FIXED`/`INCR`/`WRAP` 突发、AW/W 通道解耦、协议自检、固定访存等待与确定性随机反压，向下兼容 AXI4-Lite）及单/双口模板 [`cores/common/axi4_template/`](cores/common/axi4_template/README.md)。
- **硬件 ISA 真伪探针**：[`platform/isa_probe.py`](platform/isa_probe.py) 支持 `TRAP_SAFE` / `ISOLATED` 双模式硬件实测，核验 `I/M/C/Zicsr/Zifencei/Zicntr/A/B/F` 与 `M/S/U` 特权模式，拦截 `core.yaml` 虚报。
- **Docker 断网只读沙箱与资源配额**：[`docker/Dockerfile.eval`](docker/Dockerfile.eval) 与 [`platform/sandbox.py`](platform/sandbox.py) 提供 `--network=none`、`--read-only`、`--cap-drop=ALL`、CPU/内存/进程数/单文件体积硬限制，并配合 [`platform/queue_worker.py`](platform/queue_worker.py) 支持本地持久化多槽位并发调度。
- **不可变哈希链榜单与零 CDN 可视化报告**：[`platform/history.py`](platform/history.py) 维护防篡改 SHA-256 哈希链历史账本并自动构建 GitHub Pages 静态排行榜；[`platform/report.py`](platform/report.py) 默认生成参赛者极简离线 HTML 报告，[`platform/repro.py`](platform/repro.py) 支持公开失败用例一键带波形打包复现（隐藏用例自动输出脱敏诊断包）。

---

## 目录索引

| 目录 / 文件 | 核心职责 |
| :--- | :--- |
| [`cores/`](cores/README.md) | 统一 Full AXI4 C++17 仿真底座、单/双口接入模板及内置基线核 `picorv32` |
| [`bench/`](bench/README.md) | 公开 28 项 L1 功能合规测试库（20 `riscv_tests` + 8 `custom`）及公共裸机 `min_libc` |
| [`flow/`](flow/README.md) | 交叉编译与 Verilator 仿真运行脚本及脱敏 EDA 环境变量占位模板 |
| [`docker/`](docker/README.md) | 固化开源工具链与非特权 `evaluser` 安全隔离沙箱镜像 |
| [`platform/`](platform/README.md) | 评测调度、沙箱执行、任务队列、动态画像、硬件探针、溯源快照、历史账本、报告与复现引擎 |
| [`docs/`](docs/README.md) | 新核接入指南、公开测试覆盖矩阵、动态指令画像与自编测试规范 |
| [`scripts/`](scripts/check_sensitive_files.py) | 敏感文件扫描、参赛 PR 策略校验、GitHub Pages 静态站点构建与本地全链路自检脚本 |
| `.github/` | `CODEOWNERS`、Issue/PR 模板及 GitHub Actions 自动化评测与榜单发布工作流 |

---

## 环境依赖

| 工具 | 推荐版本 | 用途 |
| :--- | :--- | :--- |
| **Python** | 3.10+（依赖见 [`requirements.txt`](requirements.txt)） | 调度器、硬件探针、溯源与历史账本、可视化报告及安全校验 |
| **Git** | 2.30+ | 仓库管理与上游锁定 Commit 源码拉取 |
| **RISC-V GCC 工具链** | `riscv64-unknown-elf-gcc` 13.x / 14.x（含 `objdump`/`objcopy`/`size`） | 裸机交叉编译（RV32I/IM/IMC）与反汇编导出 |
| **Verilator** | 5.x | 高速 C++ RTL 仿真器构建（需配套支持 C++17 的 `g++`） |
| **Docker**（推荐） | 24.0+ | 运行 `--sandbox docker` 断网限额容器评测 |
| **GHDL / GTKWave**（可选） | GHDL 4.x/5.x · GTKWave 3.3+ | VHDL 核综合转换与 `.vcd` 波形调试查看 |

---

## 快速开始

在 Linux（或 WSL2 Ubuntu）环境下进入仓库根目录并安装 Python 依赖 `pip install -r requirements.txt`：

### 1. 安全扫描、PR 策略与 Schema 校验

```bash
python3 scripts/check_sensitive_files.py --mode git
python3 scripts/check_pr_policy.py
python3 platform/validate_schema.py cores/*/core.yaml platform/suites/*.yaml bench/*/*/test.yaml
```

### 2. 构建默认基线核仿真器与硬件 ISA 探针

```bash
# 克隆锁定版本的 PicoRV32 上游源码至同级目录并构建 Verilator 仿真器
git clone https://github.com/YosysHQ/picorv32.git ../_picorv32_local
git -C ../_picorv32_local checkout ef203c2b0a3fb793280f5114941416c425c5b461
bash cores/picorv32/adapter/build_sim.sh

# 硬件实测核验 ISA 扩展与特权模式声明
python3 platform/isa_probe.py --core picorv32
```

### 3. 运行公开功能合规评测与生成离线报告

```bash
# 运行公开 28 项 L1 功能合规全集并生成溯源快照与离线 HTML 报告
python3 platform/runner.py --core picorv32 --suite-file platform/suites/full.yaml --verify-isa --provenance -j 4

# 确定性随机总线反压准入冒烟测试
python3 platform/runner.py --core picorv32 --suite-file platform/suites/smoke.yaml --mem-stall-seed 42 --mem-stall-max 3 -j 4

# 若持有平台私有隐藏性能集，通过 --extra-bench-dir 挂载运行完整双维打榜
python3 platform/runner.py --compare picorv32,<target_core> --suite-file platform/suites/full.yaml --extra-bench-dir <hidden_bench_dir> --verify-isa -j 4
```

### 4. Docker 断网限额沙箱与本地排队调度

```bash
# 构建沙箱镜像并运行 6 项安全隔离故障注入自检
bash docker/build_image.sh
python3 platform/sandbox.py selftest

# 在容器内编译同源仿真器并以断网/只读/硬配额沙箱模式执行评测
python3 platform/sandbox.py build-sim --core picorv32
python3 platform/runner.py --core picorv32 --suite-file smoke --sandbox docker --sandbox-memory 512m -j 2

# 使用持久化资源槽位队列提交评测任务
python3 platform/queue_worker.py init --pool rtl_sim=2 --pool docker_sandbox=1
python3 platform/queue_worker.py submit --core picorv32 --suite-file smoke --sandbox docker --priority 5
python3 platform/queue_worker.py run --max-workers 2 --once
```

### 5. 失败用例波形复现、覆盖分析与动态指令画像

```bash
# 自动为失败用例打包带 .vcd 波形的独立复现归档（第三方参赛核推荐追加 --sandbox docker；--sandbox none 仅限本地已审计核）
python3 platform/repro.py --wave --sandbox docker

# 刷新公开测试集静态覆盖矩阵与运行时动态指令执行画像（第三方核同样支持 --sandbox docker）
python3 platform/gen_coverage_matrix.py --build-dir build/picorv32 --results-json build/picorv32/results.json --out docs/coverage-matrix.md
python3 platform/dynamic_profile.py collect --core picorv32 --suite-file full --sandbox docker --strict --json build/dynamic_profile.json --markdown docs/dynamic-profile.md
```

---

## 安全红线声明

> **严禁提交任何涉密工艺库、商业 EDA 产物与大体积编译仿真文件！**
>
> 1. 凡涉及晶圆厂 NDA 保护的 PDK、标准单元库（`.lib` / `.db` / `.lef`）、版图（`.gds` / `.oas`）、寄生参数与时序反标文件（`.spef` / `.sdf`），**严禁进入本仓库的任意分支或提交**。
> 2. 交叉编译与仿真生成的临时产物（`build/`、`*.elf`、`*.bin`、`*.vcd`、`*.fst`）严禁入库。
> 3. 仓库通过 [`.gitignore`](.gitignore)、[`scripts/check_sensitive_files.py`](scripts/check_sensitive_files.py) 与 [`scripts/check_pr_policy.py`](scripts/check_pr_policy.py) 执行本地与云端 CI 双重强制拦截。

---

## 开源协议

本项目原创平台代码与统一适配底座基于 [MIT License](LICENSE) 开源；`bench/` 下收录的第三方测试代码（如 `riscv-tests` BSD-3-Clause）及外部锁定引用的开源处理器核均遵循其各自原有开源许可证，完整许可证边界声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
