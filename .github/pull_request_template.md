## 1. 改动类型
- [ ] `feat`：新功能 / 新核接入 / 新测试程序
- [ ] `fix`：Bug 修复
- [ ] `docs`：文档或调研报告更新
- [ ] `ci` / `chore`：工作流、脚本或工程配置维护

## 2. 改动说明
<!-- 简述本次 PR 改了什么、为什么这么改；如有关联 Issue 请写 Closes #<编号> -->

## 3. 复现命令与本地实测结果
```bash
# 贴出评审人可直接复制验证的命令
```

```text
# 贴出关键通过日志 / ISA 探针结果 / 仿真输出
```

## 4. 合入前必查项（安全红线 & 工程规范）
- [ ] 已在本地运行 `python3 scripts/check_sensitive_files.py --mode git` 且输出 `[PASS]`
- [ ] 已在本地运行 `python3 platform/validate_schema.py cores/*/core.yaml platform/suites/*.yaml bench/*/*/test.yaml` 且全部通过
- [ ] 确认本次变更**不包含**任何涉密工艺库 / EDA 文件（`.lib` / `.db` / `.gds` / `.lef` / `.spef` / `.sdf`）
- [ ] 确认未提交构建与仿真产物（`build/`、`*.elf`、`*.vcd`、`*.fst`、`*.vvp`、`*.log`）
- [ ] 若涉及第三方/自研新核，确认**未拷贝整份第三方开源 RTL 入库**，采用纯声明式 `adapter/rtl_files.f` + `sim.run_script: flow/run_axi4_core.sh`（未提交自定义 `sw/` 软件目录、`.sh`/`.cpp` 宿主机脚本或 `$c()`/`DPI-C`/`$system()` 原语），已在 `core.yaml`（含真实 ISA/特权模式、`microarch.cache` 与标准 6 项 `memory_map`）和 `THIRD_PARTY_NOTICES.md` 锁定上游 40 位 Commit SHA，且通过 `scripts/check_pr_policy.py`、`platform/isa_probe.py`、公开 28 项 L1 功能库（`platform/suites/full.yaml`）与随机总线反压冒烟（`--mem-stall-seed 42`）
- [ ] 若涉及 `bench/coremark/src/`、`bench/embench_iot/`、`bench/riscv_tests/`、`bench/riscv_benchmarks/`，确认未改动官方上游核心源码
- [ ] 已对照 `CONTRIBUTING.md` 检查分支命名、Commit 规范，且未直接向 `main` 推送
