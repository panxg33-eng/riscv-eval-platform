# `docker/` — 固化工具链与安全隔离沙箱镜像

本目录维护 RISC-V 自动化评测平台的 Docker 沙箱镜像定义与构建脚本，用于在运行外部提交处理器与测试程序时提供**可复现工具链 + 强断网只读隔离 + 硬资源配额**的受控执行环境。

## 文件清单

| 文件 | 作用 |
| :--- | :--- |
| [`Dockerfile.eval`](Dockerfile.eval) | 基于 `ubuntu:24.04` 固化 `riscv64-unknown-elf-gcc`、`binutils`、`verilator`、`g++`、`srecord`、`python3`（含 `pyyaml`/`jsonschema`）与可选 `ghdl`，默认非特权用户 `evaluser` 与内置 `/usr/local/bin/eval-env-info` 自检工具 |
| [`build_image.sh`](build_image.sh) | 一键构建并验证 `riscv-eval-sandbox:latest` 镜像（支持 `INSTALL_GHDL=1` 与 `APT_MIRROR` 切换） |

## 沙箱隔离与资源配额模型（`--sandbox docker`）

由 [`platform/sandbox.py`](../platform/sandbox.py) 与 [`platform/runner.py`](../platform/runner.py) 统一施加以下内核级安全约束：

| 防护维度 | Docker 运行时参数 | 默认值 | 超限后的拦截机制 |
| :--- | :--- | :--- | :--- |
| **断网隔离** | `--network=none` | 强制开启（不可关闭） | 禁止一切外网访问、DNS 泄漏与数据回传 |
| **只读根与代码仓** | `--read-only` + `-v <repo>:/workspace:ro` | 强制开启 | 阻断篡改仓库源码、平台脚本与系统目录（`EROFS`） |
| **最小权限** | `--cap-drop=ALL` + `--security-opt=no-new-privileges:true` + 非 root UID/GID | 强制开启 | 防止提权与特权系统调用 |
| **CPU 配额** | `--cpus=<N>` | `2.0` | 防止单任务饿死宿主机 CPU |
| **内存硬上限** | `--memory=<M> --memory-swap=<M>` | `1g`（禁用 Swap 绕过） | 超限时由内核直接 OOMKill（`State.OOMKilled=true`，归类 `[SANDBOX_OOM]`） |
| **进程数上限** | `--pids-limit=<N>` | `128` | 阻断 Fork 炸弹（归类 `[SANDBOX_PIDS]`） |
| **单文件大小上限** | `--ulimit fsize=<B>:<B>` | `128m` | 阻断无限日志 / 失控 `.vcd` 波形写爆磁盘（`SIGXFSZ`/`EFBIG`，归类 `[SANDBOX_FSIZE]`） |
| **可写盘总上限** | `--tmpfs /tmp:size=64m` + `--tmpfs /scratch:size=256m` | `/tmp 64m`, `/scratch 256m` | 即使创建大量小文件也无法突破总字节预算（`ENOSPC`，归类 `[SANDBOX_DISK]`），宿主机零磁盘污染 |

## 快速开始

```bash
# 1. 构建沙箱镜像（如需支持 VHDL 核综合转换，附加 INSTALL_GHDL=1）
bash docker/build_image.sh

# 2. 运行沙箱安全故障注入自检（断网 / OOM 超内存 / 超文件大小与超盘 / 只读与 PID 限制）
python3 platform/sandbox.py selftest

# 3. 在容器内编译被测核仿真器，消除跨发行版 glibc ABI 差异
python3 platform/sandbox.py build-sim --core picorv32

# 4. 在 Docker 断网限额沙箱内执行公开 6 项冒烟评测
python3 platform/runner.py --core picorv32 --suite-file smoke --sandbox docker -j 2
```
