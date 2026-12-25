# `platform/` — 自动化评测引擎、硬件探针、沙箱隔离、报告与复现

## 目录结构与模块说明
```text
platform/
├── schemas/                  # test/core/suite/provenance/history_snapshot.schema.json 声明式校验规范
├── probes/isa_probe/         # 零依赖裸机硬件 ISA/特权级探针固件源码
├── suites/                   # 7 组公开声明式测试组合（L1 冒烟 / 三类 ISA 功能合规门禁 / 扩展挂载模板）
├── validate_schema.py        # test.yaml / core.yaml / suites/*.yaml 与日志统一校验器
├── isa_probe.py              # 硬件 ISA 自动探针（TRAP_SAFE / ISOLATED 双模式）与防虚报门禁
├── provenance.py             # 外部锁定上游 Commit (open_upstream_pinned) 可信溯源、只读源码快照归档与验真引擎
├── history.py                # 不可变防篡改哈希链历史账本 (history/leaderboard_history.jsonl)、趋势聚合与双版本回归 Diff
├── isa_coverage.py           # 反汇编静态指令覆盖率与盲区统计脚本
├── gen_coverage_matrix.py    # 测试程序 × 指令集 / 微架构考察维度静态覆盖矩阵生成器
├── dynamic_profile.py        # 运行时动态指令执行画像引擎（pc_hist × .dis 与指令轨迹双源解析及隐藏项赛道级脱敏）
├── runner.py                 # 多核并行调度、三类 ISA 标准分榜、主机侧计时防篡改核验、--extra-bench-dir 隔离评测、--sandbox docker 限额与报告入口
├── sandbox.py                # Docker 断网只读沙箱执行引擎（CPU/内存/进程数/文件大小/磁盘硬配额、build-sim 与 6 项故障注入自检）
├── queue_worker.py           # 基于 SQLite WAL 的本地持久化任务队列与多资源原子槽位并发调度器（支持外部许可证池扩展接口）
├── report.py                 # 零外部 CDN 离线交互式 HTML 报告生成器（默认 contestant 极简参赛视角；--audience maintainer 维护者分析视角）
└── repro.py                  # 失败用例一键波形复现打包、--replay 重放与隐藏用例防泄密脱敏诊断工具
```

## 内置公开声明式测试组合（`platform/suites/`）

公开主仓内置 **28 项纯用户态 L1 功能合规测试**（`11 rv32ui + 8 rv32um + 1 rv32uc_rvc + 8 custom`，零 `Zicsr` 依赖，统一外置 MMIO `TIMER_MTIME` `0x0003_0000` 计时）；私有隐藏性能基准集通过 `--extra-bench-dir <private_perf_dir>` 在受控隔离环境中动态挂载。

| 组合文件 | 短名 | 定位 (`category`) | 公开用例数 | 用途说明 |
| :--- | :---: | :---: | ---: | :--- |
| `platform/suites/smoke.yaml` | `smoke` | `smoke` | **6** | `2 isa + 4 custom` 纯 L1 公开快速冒烟，用于日常秒级回归与反压准入检查 |
| `platform/suites/func.yaml` | `func` | `functional` | **28** | 全部公开 L1 核心功能集（纯 RV32I 核自动跑 18 项，RV32IM 跑 27 项，RV32IMC 全跑 28 项） |
| `platform/suites/func_rv32i.yaml` | `func_rv32i` | `functional` | **18** | **RV32I 标准榜功能门禁**：`11 rv32ui + 7 纯 I custom` |
| `platform/suites/func_rv32im.yaml` | `func_rv32im` | `functional` | **27** | **RV32IM 标准榜功能门禁**：`11 rv32ui + 8 rv32um + 8 custom` |
| `platform/suites/func_rv32imc.yaml` | `func_rv32imc` | `functional` | **28** | **RV32IMC 标准榜功能门禁**：全部 28 项 L1（含 `rv32uc_rvc` 压缩指令单测） |
| `platform/suites/rv32i.yaml` | `rv32i` | `compatibility` | **18** | **RV32I 标准榜模板**：公开运行 18 项纯 I 功能，支持叠加外部隐藏性能集 |
| `platform/suites/full.yaml` | `full` | `full` | **28** | **标准榜全量模板**：公开运行 28 项 L1 功能，叠加 `--extra-bench-dir` 自动合成完整双维打榜 |

## 常用命令示例

```bash
# 1. 校验全部公开 core.yaml、suite 组合与 test.yaml
python3 platform/validate_schema.py cores/*/core.yaml platform/suites/*.yaml bench/*/*/test.yaml

# 2. 列出指定组合命中的测试清单
python3 platform/runner.py --suite-file full --list-tests

# 3. 单核公开冒烟评测并产出可信溯源证明 + 只读源码快照
python3 platform/runner.py --core picorv32 --verify-isa --suite-file smoke --provenance --provenance-strict --snapshot-dir build/picorv32/snapshots -j 4
python3 platform/provenance.py verify build/picorv32/provenance.json --check-workspace --check-artifacts --require-snapshot

# 4. 多核对比评测（可挂载外部私有隐藏性能集目录）
python3 platform/runner.py --compare picorv32,<target_core> --suite-file full --verify-isa --provenance -j 4

# 5. 开启严格功能门禁（L1 功能组出现失败即中止后续性能测试）或仅重跑失败项
python3 platform/runner.py --core picorv32 --gate-func -j 4
python3 platform/runner.py --rerun-failed build/picorv32/results.json -j 4

# 6. 失败用例一键带波形复现打包
python3 platform/repro.py --from build/picorv32/results.json --wave

# 7. 不可变历史账本记录、哈希链验真与 GitHub Pages 静态榜单站点生成
python3 platform/runner.py --core picorv32 --suite-file smoke --record-history --history-label picorv32-axi4-baseline -j 4
python3 platform/history.py verify --strict
python3 scripts/build_pages_site.py --out-dir build/pages_site

# 8. Docker 断网只读沙箱自检与容器隔离评测
python3 platform/sandbox.py selftest
python3 platform/sandbox.py build-sim --core picorv32
python3 platform/runner.py --core picorv32 --suite-file smoke --sandbox docker --sandbox-memory 512m -j 2

# 9. 本地持久化排队与多资源槽位调度
python3 platform/queue_worker.py init --pool rtl_sim=2 --pool docker_sandbox=1
python3 platform/queue_worker.py submit --core picorv32 --suite-file smoke --sandbox docker --priority 5
python3 platform/queue_worker.py run --max-workers 2 --once

# 10. 运行时动态指令执行画像采集与报告生成
python3 platform/dynamic_profile.py collect --core picorv32 --suite-file full --strict --json build/dynamic_profile.json --markdown docs/dynamic-profile.md
python3 platform/report.py --results-json build/picorv32/results.json -o build/picorv32/report.html
```
