# `cores/common/axi4_template/` — 平台统一 AXI4 对接规范与免写 C++ 模板

本目录提供面向开源及自研参评 RISC-V 处理器核的统一 **Full AXI4（向下兼容 AXI4-Lite 单拍子集）** 对接模板与免写 C++ Verilator 驱动，共享仿真底座实现位于 [`../axi4_soc_base.hpp`](../axi4_soc_base.hpp)。

## 1. 统一平台总线规格

| 参数项 | 平台标准 | 说明 |
| :--- | :--- | :--- |
| **总线协议** | **AMBA AXI4**（32-bit Addr / 32-bit Data / 4-bit ID） | 天然向下兼容 AXI4-Lite 单拍子集 |
| **支持拓扑** | 单口统一总线（`m_axi_*`）或哈佛双口（`i_axi_*` + `d_axi_*`） | 读写通道独立并发；双口 I/D 独立并发 |
| **支持突发模式** | `FIXED (2'b00)` / `INCR (2'b01)` / `WRAP (2'b10)` | 支持 1~256 拍突发及 2/4/8/16 拍 Cacheline WRAP 回绕 |
| **AW/W 顺序** | 完全解耦 | 同时兼容 AW 先于 W、AW+W 同拍、W 先于 AW |
| **地址空间契约** | `0x0010_0000` (1 MB SRAM，复位入口 `0x0010_0080`)<br>`0x0002_0000` (UART) · `0x0002_0008` (HALT)<br>`0x0003_0000` / `0x0003_0004` (`TIMER_MTIME/H`) | 越界访问返回 `DECERR (2'b11)` 并中止仿真报错；主机侧自动采样核验计时读取 |
| **时序与反压** | 同步上升沿寄存输出（零组合环路） | 支持 `--mem-latency <N>` 与 `--mem-stall-seed <seed>`（仅作用于 SRAM，MMIO 零额外等待） |
| **内置协议检查** | 自动启用 | 拦截非法 `WRAP` 长度、保留 `burst=2'b11`、`WLAST`/`AWLEN` 失配与 `A3.2.1` 反压期间撤销 `VALID` |

## 2. AXI4-Lite 极简核接死速查表

若被测核仅实现 AXI4-Lite（单拍读写，无突发与 ID），在顶层包装中按以下常量接死即可直连平台 Full AXI4 底座：

| 端口 | 固定值 | 含义 |
| :--- | :---: | :--- |
| `*_awid` / `*_arid` | `4'd0` | 单一事务 ID |
| `*_awlen` / `*_arlen` | `8'd0` | 突发长度 = `0 + 1 = 1` 拍 |
| `*_awsize` / `*_arsize` | `3'd2` | 每拍 4 字节（32-bit 总线） |
| `*_awburst` / `*_arburst` | `2'b01` | `INCR` 模式 |
| `*_wlast` | `1'b1` | 单拍即尾拍 |
| `*_bid` / `*_rid` / `*_rlast` | 悬空忽略 | 无需接入核内部 |

## 3. 免写 C++ / 零脚本一键接入示例（纯声明式 `rtl_files.f`）

为收窄防作弊信任基（TCB），所有新参评核 PR **无需也不允许**编写自定义 `adapter/build_sim.sh`、`sim_main.cpp` 或 `flow/run_<core>.sh`，只需提交纯声明式文件清单并交由平台受控入口 [`../build_axi4_sim.sh`](../build_axi4_sim.sh) 与 [`../../../flow/run_axi4_core.sh`](../../../flow/run_axi4_core.sh) 构建运行：

1. 根据核的总线拓扑复制 [`core_axi4_single_top.sv`](core_axi4_single_top.sv) 或 [`core_axi4_dual_top.sv`](core_axi4_dual_top.sv) 为 `cores/<core>/adapter/<core>_soc.sv`（参考范例 [`cores/picorv32/adapter/picorv32_soc.v`](../../picorv32/adapter/picorv32_soc.v)）；
2. 新建声明式清单 `cores/<core>/adapter/rtl_files.f`（仅允许 `rtl:`、`adapter:`、`incdir:rtl:`、`incdir:adapter:`、`define:`，支持 `.v`/`.vh`/`.sv`/`.svh` 硬件源码）：

```text
incdir:rtl:rtl/include
define:ENABLE_MUL=1
rtl:rtl/my_core_pkg.sv
rtl:rtl/my_core_top.sv
adapter:my_core_soc.sv
```

3. 在 `cores/<core>/core.yaml` 的 `sim` 段固定填写 `run_script: flow/run_axi4_core.sh`、`bus_topology: single`（或 `dual`）、`top_module: <core>_soc` 与 `rtl_filelist: cores/<core>/adapter/rtl_files.f`，然后通过平台统一受控脚本构建 Verilator 仿真器（自动链接 `sim_main_single.cpp` 或 `sim_main_dual.cpp`）：

```bash
bash cores/common/build_axi4_sim.sh --core my_core
# 或在 Docker 沙箱镜像内构建（推荐，与 CI 环境 glibc/Verilator 完全一致）：
python3 platform/sandbox.py build-sim --core my_core
```

编出的可执行文件自动具备全套平台 CLI 能力（`--bin` / `--log` / `-c` / `--vcd` / `--pc-hist` / `--load-data` / `--dump-mem` / `--mem-latency` / `--mem-stall-seed` / `--mem-stall-max`）。

## 4. 可选：接入零侵入动态指令画像观测口

若希望参评核支持 `platform/dynamic_profile.py` 的轻量级运行时动态指令分类统计（仅数 KB PC 直方图，零大体积 trace 落盘），可在 `<core>_soc.sv` 顶层额外引出以下两个只读观测信号（`axi4_soc_base.hpp` 通过 C++17 `HasRetireTrace<DutT>` 自动识别；未声明时零报错兼容）：

| 可选端口 | 位宽 | 含义 |
| :--- | :---: | :--- |
| `retire_valid` | `1` | 该拍有指令退休（拉高 1 拍） |
| `retire_pc` | `32` | 本拍退休指令的字节 PC |

接入范例见 [`cores/picorv32/adapter/picorv32_soc.v`](../../picorv32/adapter/picorv32_soc.v) 末尾。
