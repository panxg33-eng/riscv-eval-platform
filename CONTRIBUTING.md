# 贡献与参赛提交规范 (`CONTRIBUTING.md`)

欢迎向 **`riscv-eval-platform`**（RISC-V 自动化评测与打榜平台）提交新处理器核接入或平台改进 Pull Request！为确保评测环境的**公平性、可复现性与零涉密安全**，所有贡献者在提交前须严格遵守本规范。

---

## 核心准则（5 条铁律）

1. **禁止直接向 `main` 分支推送**：所有变更必须通过新建特性分支（或 Fork 仓库）发起 **Pull Request (PR)**，经 GitHub Actions 全量门禁通过与维护者审核后合入。
2. **禁止拷贝外部处理器整份 RTL 源码入库**：参评核 RTL 源码统一托管于独立上游公开仓库，在 `core.yaml` 中锁定 **40 位完整 Git Commit SHA**，仓内仅提交轻量 `core.yaml`、总线适配包装层 `adapter/` 与构建运行配置。
3. **严禁触碰受保护的平台评测底座与红线文件**：参赛新核 PR 严禁修改 `platform/`、`cores/common/`、`bench/`、`scripts/`、`history/`、`.github/` 等受 `CODEOWNERS` 与策略门禁保护的路径；任何商业 PDK/EDA 文件（`.lib`/`.db`/`.gds`/`.lef`/`.spef`/`.sdf`）与构建波形产物（`build/`、`*.elf`、`*.vcd`）一律禁止入库。
4. **严禁篡改计时契约或编译优化口径**：所有参评核必须使用平台统一外置 `TIMER_MTIME`（`0x0003_0000`）计时且与 C++ 主机底座采样严格一致，标准榜固定 `-O2` 优化，禁止虚报 ISA/特权模式或私填未经认证的物理 `ppa` 数据。
5. **提交前必跑本地准入自检**：详见 [`docs/core-onboarding.md`](docs/core-onboarding.md) 第五节。

---

## 一、分支与 Commit 规范

### 1. 分支命名格式
采用 `<类型>/<模块>-<简短英文描述>`（全小写连字符）：

| 前缀 | 用途 | 示例 |
| :--- | :--- | :--- |
| `feat/` | 接入新参评处理器核或新增平台特性 | `feat/cores-cv32e40p` |
| `fix/` | 修复适配层、脚本或平台缺陷 | `fix/platform-schema-check` |
| `docs/` | 更新技术文档或说明 | `docs/update-onboarding-guide` |
| `ci/` | 维护 GitHub Actions 工作流（仅维护者） | `ci/harden-sandbox-runner` |
| `test/` | 补充单元测试或公开合规用例 | `test/bench-add-shift-case` |

### 2. Commit Message 规范
采用精简 **Conventional Commits** 格式：

```text
<type>(<scope>): <简明中文或英文技术描述>
```

- `<type>`：`feat`、`fix`、`docs`、`test`、`ci`、`refactor`、`chore`
- `<scope>`：`cores`、`bench`、`flow`、`platform`、`docs`、`scripts`、`repo`

---

## 二、不同贡献场景的目录与准入要求

| 贡献场景 | 允许修改目录 | 准入校验要求 |
| :--- | :--- | :--- |
| **接入参评处理器核** | `cores/<core_name>/`（纯声明式 `core.yaml`、`adapter/<core>_soc.sv`、`adapter/rtl_files.f`、`sw/`；禁止自定义 `.sh`/`.cpp` 宿主机脚本）<br>`THIRD_PARTY_NOTICES.md` | 通过 `check_sensitive_files.py`、`check_pr_policy.py`、`validate_schema.py`、`isa_probe.py`、公开 28 项 L1 功能全集及随机总线反压冒烟。详见 [`docs/core-onboarding.md`](docs/core-onboarding.md) |
| **新增公开功能测试**（维护者审核） | `bench/<category>/<test_name>/` | 源码 + 合法 `test.yaml` + 通过变异检验与基线核实测。详见 [`docs/howto-custom-tests.md`](docs/howto-custom-tests.md) |
| **更新脱敏 EDA 模板**（维护者审核） | `flow/eda_template/` | 仅限纯环境变量占位符模板（如 `$PDK_ROOT`），零真实工艺路径或数值 |
| **平台核心维护**（仅平台维护者） | `platform/`、`cores/common/`、`scripts/`、`tests/`、`.github/` | 全部 Python + C++17 单元测试与两阶段自检全绿 |

---

## 三、Pull Request 标准提交流程

```bash
# 1. 基于最新 main 创建特性分支
git checkout main
git pull origin main
git checkout -b feat/cores-your_core

# 2. 完成适配后执行本地静态门禁与 Schema 校验
python3 scripts/check_sensitive_files.py --mode git
python3 scripts/check_pr_policy.py --core your_core
python3 platform/validate_schema.py cores/*/core.yaml platform/suites/*.yaml bench/*/*/test.yaml

# 3. 按精确文件路径暂存并提交（切勿使用 git add . 盲目全量暂存）
git add cores/your_core/ THIRD_PARTY_NOTICES.md
git status -s
git commit -m "feat(cores): onboard your_core declarative AXI4 adapter and core.yaml"

# 4. 推送分支并在 GitHub 创建 Pull Request
git push -u origin feat/cores-your_core
```

---

## 四、问题反馈

- 报告平台 Bug、提议新增公开测试或咨询处理器接入规范，请使用仓库 **Issues** 模板（[`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/)）。
- 涉及全局公平性契约（统一内存地址、标准榜编译参数、Schema 字段约束）的调整须先通过公开 Issue 讨论并由平台维护者评审通过。
