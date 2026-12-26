#!/usr/bin/env python3
"""tests/test_platform_core.py -- 平台核心纯 Python 逻辑回归单元测试（零外部依赖，stdlib unittest）

覆盖模块与关键契约：
  1. scripts/detect_ci_targets.py: PR 路径过滤（need_smoke）、纯新核 PR 跳过重复冒烟、
     混合改动双触发、workflow_dispatch 单核触发与 git diff 失败安全回退；
  2. platform/runner.py: 总线停顿/微架构计数器解析（parse_sim_microarch_counters）、
     向后兼容反序列化（_deserialize_result）、标准分榜 ISA 归类（RV32I/RV32IM/RV32IMC）、
     effective -march 过滤（含 _z* 剥离）与功能合规双轨认证（evaluate_certification）；
  3. platform/repro.py: 通用共享底座核（含 vexriscv 与未来新核）及 ibex 变体的 repro.sh 生成、
     MEM_LATENCY / MEM_STALL_SEED / MEM_STALL_MAX 与 -DBENCH_NO_CSR 透传、--wave/--no-wave CLI 约定；
  4. platform/schemas/core.schema.json: 40 位完整 Git SHA 硬约束（正反例）。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parent.parent
PLATFORM_DIR = REPO_ROOT / "platform"
SCRIPTS_DIR = REPO_ROOT / "scripts"

for p in (str(PLATFORM_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import detect_ci_targets as ci_detect  # noqa: E402
import format_pr_scorecard as pr_scorecard  # noqa: E402
import provenance  # noqa: E402
import repro  # noqa: E402
import runner  # noqa: E402


class TestCIDetectTargets(unittest.TestCase):
    """验证 gate-rtl-smoke 按路径按需触发与 PR 新核检测。"""

    @staticmethod
    def _make_mock_repo(root: Path, cores: list[str]) -> Path:
        """在临时目录构造标准 AXI4 新核骨架，解耦对仓库内具体已入库核的依赖。"""
        for core in cores:
            cdir = root / "cores" / core
            (cdir / "adapter").mkdir(parents=True, exist_ok=True)
            (root / "flow").mkdir(parents=True, exist_ok=True)
            (cdir / "core.yaml").write_text(
                f"schema_version: 1\nname: {core}\n"
                f"source:\n  upstream: https://github.com/example/{core}\n"
                f"  commit: {'a' * 40}\n  license: MIT\n"
                f"sim:\n  run_script: flow/run_{core}.sh\n",
                encoding="utf-8",
            )
            (cdir / "adapter" / "build_sim.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            (root / "flow" / f"run_{core}.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        return root

    def test_push_without_before_falls_back_to_smoke(self) -> None:
        res = ci_detect.detect_ci_targets(REPO_ROOT, event="push")
        self.assertTrue(res["need_smoke"])
        self.assertFalse(res["has_cores"])

        res_zero = ci_detect.detect_ci_targets(REPO_ROOT, event="push", push_before="0" * 40)
        self.assertTrue(res_zero["need_smoke"])
        self.assertFalse(res_zero["has_cores"])

    def test_push_merged_pure_core_skips_smoke_and_triggers_core(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci_detect_push_core_") as td:
            mock_repo = self._make_mock_repo(Path(td), ["demo_axi4"])
            res = ci_detect.detect_ci_targets(
                mock_repo,
                event="push",
                changed_files=[
                    "cores/demo_axi4/core.yaml",
                    "cores/demo_axi4/adapter/demo_axi4_soc.sv",
                    "flow/run_demo_axi4.sh",
                    "THIRD_PARTY_NOTICES.md",
                ],
            )
            self.assertFalse(res["need_smoke"])
            self.assertTrue(res["has_cores"])
            self.assertEqual(res["runnable_cores"], ["demo_axi4"])

    def test_push_platform_change_triggers_smoke_only(self) -> None:
        res = ci_detect.detect_ci_targets(
            REPO_ROOT,
            event="push",
            changed_files=["platform/runner.py", ".github/workflows/ci.yml"],
        )
        self.assertTrue(res["need_smoke"])
        self.assertFalse(res["has_cores"])

    def test_push_docs_only_skips_smoke_and_core(self) -> None:
        res = ci_detect.detect_ci_targets(
            REPO_ROOT,
            event="push",
            changed_files=["README.md", "history/leaderboard_history.jsonl"],
        )
        self.assertFalse(res["need_smoke"])
        self.assertFalse(res["has_cores"])

    def test_push_git_diff_before_to_head(self) -> None:
        import os
        import subprocess

        with tempfile.TemporaryDirectory(prefix="ci_detect_push_git_") as td:
            repo = Path(td)
            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=git_env, check=True)
            c1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            # 模拟合并纯参赛核 PR：只改动 cores/<core>/ 与 flow/run_<core>.sh
            self._make_mock_repo(repo, ["demo_push"])
            subprocess.run(["git", "add", "cores/demo_push", "flow/run_demo_push.sh"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "merge demo_push"], cwd=repo, env=git_env, check=True)
            c2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            res_core = ci_detect.detect_ci_targets(repo, event="push", push_before=c1)
            self.assertFalse(res_core["need_smoke"])
            self.assertTrue(res_core["has_cores"])
            self.assertEqual(res_core["runnable_cores"], ["demo_push"])

            # 模拟维护者本地修改平台核心代码并 push
            (repo / "platform").mkdir(exist_ok=True)
            (repo / "platform" / "runner.py").write_text("# changed\n", encoding="utf-8")
            subprocess.run(["git", "add", "platform/runner.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "update platform"], cwd=repo, env=git_env, check=True)

            res_plat = ci_detect.detect_ci_targets(repo, event="push", push_before=c2)
            self.assertTrue(res_plat["need_smoke"])
            self.assertFalse(res_plat["has_cores"])

    def test_workflow_dispatch_empty_or_picorv32_runs_smoke(self) -> None:
        res_empty = ci_detect.detect_ci_targets(REPO_ROOT, event="workflow_dispatch", manual_core="")
        self.assertTrue(res_empty["need_smoke"])
        self.assertFalse(res_empty["has_cores"])

        res_pico = ci_detect.detect_ci_targets(REPO_ROOT, event="workflow_dispatch", manual_core="picorv32")
        self.assertTrue(res_pico["need_smoke"])
        self.assertFalse(res_pico["has_cores"])

    def test_workflow_dispatch_other_core_skips_smoke(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci_detect_wd_") as td:
            mock_repo = self._make_mock_repo(Path(td), ["demo_axi4"])
            res = ci_detect.detect_ci_targets(mock_repo, event="workflow_dispatch", manual_core="demo_axi4")
            self.assertFalse(res["need_smoke"])
            self.assertTrue(res["has_cores"])
            self.assertEqual(res["runnable_cores"], ["demo_axi4"])

    def test_pr_platform_change_triggers_smoke(self) -> None:
        res = ci_detect.detect_ci_targets(
            REPO_ROOT,
            event="pull_request",
            changed_files=["platform/runner.py", "README.md"],
        )
        self.assertTrue(res["need_smoke"])
        self.assertFalse(res["has_cores"])

    def test_pr_tests_or_picorv32_script_triggers_smoke(self) -> None:
        for path in (
            "tests/test_platform_core.py",
            "flow/run_picorv32.sh",
            "cores/common/sim_soc_base.hpp",
            "bench/custom/m_edge/m_edge.c",
            "requirements.txt",
        ):
            with self.subTest(path=path):
                res = ci_detect.detect_ci_targets(
                    REPO_ROOT, event="pull_request", changed_files=[path]
                )
                self.assertTrue(res["need_smoke"])

    def test_pr_pure_new_core_skips_redundant_smoke(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci_detect_pr_core_") as td:
            mock_repo = self._make_mock_repo(Path(td), ["demo_axi4"])
            res = ci_detect.detect_ci_targets(
                mock_repo,
                event="pull_request",
                changed_files=[
                    "cores/demo_axi4/core.yaml",
                    "cores/demo_axi4/adapter/demo_axi4_soc.sv",
                    "flow/run_demo_axi4.sh",
                    "docs/handover-a-line.md",
                ],
            )
            self.assertFalse(res["need_smoke"])
            self.assertTrue(res["has_cores"])
            self.assertEqual(res["runnable_cores"], ["demo_axi4"])

    def test_pr_mixed_platform_and_core_runs_both(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci_detect_pr_mix_") as td:
            mock_repo = self._make_mock_repo(Path(td), ["demo_dual"])
            res = ci_detect.detect_ci_targets(
                mock_repo,
                event="pull_request",
                changed_files=[
                    "platform/repro.py",
                    "cores/demo_dual/adapter/demo_dual_soc.sv",
                ],
            )
            self.assertTrue(res["need_smoke"])
            self.assertTrue(res["has_cores"])
            self.assertEqual(res["runnable_cores"], ["demo_dual"])

    def test_pr_docs_only_skips_smoke_and_core_jobs(self) -> None:
        res = ci_detect.detect_ci_targets(
            REPO_ROOT,
            event="pull_request",
            changed_files=["README.md", "docs/README.md"],
        )
        self.assertFalse(res["need_smoke"])
        self.assertFalse(res["has_cores"])

    def test_pr_missing_diff_falls_back_to_smoke(self) -> None:
        res = ci_detect.detect_ci_targets(
            REPO_ROOT,
            event="pull_request",
            base_ref="",
            changed_files=None,
        )
        self.assertTrue(res["need_smoke"])


class TestRunnerCoreLogic(unittest.TestCase):
    """验证 runner.py 核心解析、ISA 分类与双轨认证逻辑。"""

    def test_parse_sim_microarch_counters_single_and_dual_bus(self) -> None:
        pico_out = "Executed cycles: 123456\nBus stall cycles: total=548100\n"
        c1 = runner.parse_sim_microarch_counters(pico_out)
        self.assertEqual(c1["bus_wait_cycles"], 548100)
        self.assertIsNone(c1["stall_cycles"])
        self.assertIsNone(c1["flush_events"])

        vex_out = (
            "Executed cycles: 99999\n"
            "Bus stall cycles: ibus=120 dbus=80 total=200\n"
            "Stall cycles: 45\n"
            "Flush events: 12\n"
        )
        c2 = runner.parse_sim_microarch_counters(vex_out)
        self.assertEqual(c2["bus_wait_cycles"], 200)
        self.assertEqual(c2["stall_cycles"], 45)
        self.assertEqual(c2["flush_events"], 12)

        c3 = runner.parse_sim_microarch_counters("Executed cycles: 100\n")
        self.assertEqual(c3, {"bus_wait_cycles": None, "stall_cycles": None, "flush_events": None})

    def test_deserialize_result_backward_compat(self) -> None:
        legacy_raw = {
            "name": "m_edge",
            "suite": "custom",
            "rel_dir": "bench/custom/m_edge",
            "status": runner.ST_PASS,
            "cycles": 470,
            "instret": 108,
            "cpi": 4.352,
        }
        r = runner._deserialize_result(legacy_raw)
        self.assertEqual(r.name, "m_edge")
        self.assertEqual(r.cycles, 470)
        self.assertIsNone(r.bus_wait_cycles)
        self.assertIsNone(r.stall_cycles)
        self.assertIsNone(r.flush_events)

        new_raw = {**legacy_raw, "bus_wait_cycles": 321, "stall_cycles": 11, "flush_events": 4}
        r2 = runner._deserialize_result(new_raw)
        self.assertEqual(r2.bus_wait_cycles, 321)
        self.assertEqual(r2.stall_cycles, 11)
        self.assertEqual(r2.flush_events, 4)

    def test_standard_isa_class_and_effective_march(self) -> None:
        self.assertEqual(runner.derive_standard_isa_class(32, {"I"}), "RV32I")
        self.assertEqual(runner.derive_standard_isa_class(32, {"I", "M"}), "RV32IM")
        self.assertEqual(runner.derive_standard_isa_class(32, {"I", "M", "C"}), "RV32IMC")
        self.assertEqual(runner.derive_standard_isa_class(32, {"I", "M", "C", "A"}), "RV32IMC")

        pico_cfg = runner.load_core_config("picorv32")
        # PicoRV32 支持 Zicntr（rdinstret 需 GCC _zicsr），无 Zifencei -> 保留 _zicsr、剥离 _zifencei
        self.assertEqual(
            runner.resolve_effective_march("rv32imc_zicsr_zifencei", pico_cfg),
            "rv32imc_zicsr",
        )

        # 纯零 CSR 核（无 Zicsr/Zicntr）必须彻底剥离 _zicsr 与 _zifencei
        zero_csr_cfg = copy.deepcopy(pico_cfg)
        zero_csr_cfg.isa_extensions = {"I"}
        self.assertEqual(
            runner.resolve_effective_march("rv32imc_zicsr_zifencei", zero_csr_cfg),
            "rv32i",
        )

        rv32i_zicsr_cfg = copy.deepcopy(pico_cfg)
        rv32i_zicsr_cfg.name = "rv32i_zicsr_ablation"
        rv32i_zicsr_cfg.isa_extensions = {"I", "Zicsr"}
        self.assertEqual(
            runner.resolve_effective_march("rv32imc_zicsr", rv32i_zicsr_cfg),
            "rv32i_zicsr",
        )

    def test_evaluate_certification_states(self) -> None:
        res_pass = [
            runner.TestResult(name="rv32ui_add", suite="isa", rel_dir="x", status=runner.ST_PASS, cycles=100),
            runner.TestResult(name="m_edge", suite="custom", rel_dir="x", status=runner.ST_SKIP),
            runner.TestResult(name="coremark_o2", suite="bench", rel_dir="x", status=runner.ST_PASS, cycles=1000),
        ]
        cert_ok = runner.evaluate_certification(res_pass)
        self.assertEqual(cert_ok["status"], runner.CERT_CERTIFIED)
        self.assertTrue(cert_ok["eligible_for_rank"])
        self.assertEqual(cert_ok["func_compat_rate_pct"], 100.0)

        res_fail = [
            runner.TestResult(name="rv32ui_add", suite="isa", rel_dir="x", status=runner.ST_FAIL_WRONG),
            runner.TestResult(name="coremark_o2", suite="bench", rel_dir="x", status=runner.ST_PASS, cycles=1000),
        ]
        cert_bad = runner.evaluate_certification(res_fail)
        self.assertEqual(cert_bad["status"], runner.CERT_DISQUALIFIED)
        self.assertFalse(cert_bad["eligible_for_rank"])
        self.assertEqual(cert_bad["failed_func_tests"], ["rv32ui_add"])

        res_perf_only = [
            runner.TestResult(name="coremark_o2", suite="bench", rel_dir="x", status=runner.ST_PASS, cycles=1000),
        ]
        cert_unv = runner.evaluate_certification(res_perf_only)
        self.assertEqual(cert_unv["status"], runner.CERT_UNVERIFIED)
        self.assertTrue(cert_unv["eligible_for_rank"])


class TestReproScriptGeneration(unittest.TestCase):
    """验证 repro.py 对通用 AXI4 核、旧 Ibex 兼容变体、总线反压参数与无 CSR 核的复现脚本生成。"""

    def test_generic_axi4_core_direct_replay_with_backpressure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="repro_axi4_ut_") as td:
            cdir = Path(td) / "demo_axi4"
            (cdir / "adapter").mkdir(parents=True)
            (cdir / "adapter" / "build_sim.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            cfg = copy.deepcopy(runner.load_core_config("picorv32"))
            cfg.name = "demo_axi4"
            cfg.bus_protocol = "axi4"
            cfg.yaml_path = cdir / "core.yaml"
            cfg.run_script = Path("flow/run_demo_axi4.sh")
            cfg.log_file = "demo_axi4_sim.log"
            script = repro.build_repro_script(
                core_cfg=cfg,
                test_name="mem_align",
                rel_dir="bench/custom/mem_align",
                max_cycles=123456,
                wave_filename="wave.vcd",
                test_doc={"isa": {"march": "rv32imc_zicsr"}, "build": {"opt": "O2"}, "check": {"mode": "uart_regex"}},
                mem_latency=4,
                mem_stall_seed=42,
                mem_stall_max=3,
            )
            self.assertIn('SIM="${DEMO_AXI4_SIM:-$HOME/demo_axi4-build/Vdemo_axi4_soc}"', script)
            self.assertIn('SIM_ARGS+=("--mem-latency=4")', script)
            self.assertIn('SIM_ARGS+=("--mem-stall-seed=42")', script)
            self.assertIn('SIM_ARGS+=("--mem-stall-max=3")', script)
            self.assertIn('MEM_LATENCY="4"', script)
            self.assertIn('MEM_STALL_SEED="42"', script)
            self.assertIn('MEM_STALL_MAX="3"', script)
            self.assertNotIn("通用核模式", script)

    def test_legacy_ibex_compat_uses_custom_ibex_sim_and_fst(self) -> None:
        cfg = copy.deepcopy(runner.load_core_config("picorv32"))
        cfg.name = "ibex_rv32i"
        cfg.bus_protocol = "obi"
        cfg.env = {"IBEX_SIM": "$HOME/ibex-build-rv32i/sim-verilator/Vibex_simple_system"}
        script = repro.build_repro_script(
            core_cfg=cfg,
            test_name="mem_align",
            rel_dir="bench/custom/mem_align",
            max_cycles=50000,
            wave_filename=None,
            test_doc={"isa": {"march": "rv32imc_zicsr"}, "build": {"opt": "O2"}, "check": {"mode": "uart_regex"}},
        )
        self.assertIn("ibex-build-rv32i", script)
        self.assertIn('--trace=$REPLAY_DIR/wave.fst', script)

    def test_zero_csr_core_injects_bench_no_csr_macro(self) -> None:
        cfg = copy.deepcopy(runner.load_core_config("picorv32"))
        cfg.isa_extensions = {"I"}
        cfg.instret_source = "none"
        script = repro.build_repro_script(
            core_cfg=cfg,
            test_name="mem_align",
            rel_dir="bench/custom/mem_align",
            max_cycles=50000,
            wave_filename="wave.vcd",
            test_doc={"isa": {"march": "rv32imc_zicsr"}, "build": {"opt": "O2"}, "check": {"mode": "uart_regex"}},
        )
        self.assertIn("-DBENCH_NO_CSR", script)
        self.assertIn('ARCH="rv32i"', script)


class TestCoreSchemaProvenancePinning(unittest.TestCase):
    """验证 core.schema.json 对 40 位完整 Commit SHA 的强约束与现存 core.yaml 合规性。"""

    def test_40_char_commit_pinning(self) -> None:
        schema = json.loads((PLATFORM_DIR / "schemas" / "core.schema.json").read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)

        pico_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))
        self.assertEqual(list(validator.iter_errors(pico_doc)), [])

        bad_doc = copy.deepcopy(pico_doc)
        bad_doc["source"]["commit"] = "ef203c2"  # 短哈希必须被拦截
        errs = list(validator.iter_errors(bad_doc))
        self.assertTrue(len(errs) > 0, "Expected 7-char short commit SHA to fail core.schema.json")


class TestSceneAProvenance(unittest.TestCase):
    """验证 1：场景 A 可信溯源闭环（确定性指纹、Commit 锁定、只读快照、灾备还原与防篡改）。"""

    @staticmethod
    def _init_temp_git_rtl(root: Path) -> str:
        root.mkdir(parents=True, exist_ok=True)
        (root / "rtl").mkdir(exist_ok=True)
        (root / "rtl" / "top.v").write_text("module top(input clk); endmodule\n", encoding="utf-8", newline="\n")
        (root / "README.md").write_text("# mock rtl\n", encoding="utf-8", newline="\n")
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

    @staticmethod
    def _write_temp_core_yaml(dest: Path, pinned_commit: str) -> Path:
        base_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))
        base_doc["source"]["commit"] = pinned_commit
        dest.write_text(yaml.safe_dump(base_doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
        return dest

    def test_deterministic_tree_hash_and_ignore_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "rtl_src"
            self._init_temp_git_rtl(d)
            h1 = provenance.compute_tree_sha256(d)
            self.assertEqual(h1["file_count"], 2)
            self.assertEqual(h1["rtl_file_count"], 1)

            # 添加 __pycache__ 不应影响指纹
            pc = d / "__pycache__"
            pc.mkdir()
            (pc / "x.pyc").write_bytes(b"abc")
            h2 = provenance.compute_tree_sha256(d)
            self.assertEqual(h1["tree_sha256"], h2["tree_sha256"])

            # 修改 1 字节 RTL 源码必须立即改变指纹
            (d / "rtl" / "top.v").write_text("module top(input clk, input rst); endmodule\n", encoding="utf-8")
            h3 = provenance.compute_tree_sha256(d)
            self.assertNotEqual(h1["tree_sha256"], h3["tree_sha256"])

    def test_generate_snapshot_verify_restore_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            rtl_dir = td_p / "upstream_rtl"
            commit = self._init_temp_git_rtl(rtl_dir)
            core_yaml_dir = td_p / "picorv32"
            core_yaml_dir.mkdir()
            core_yaml = self._write_temp_core_yaml(core_yaml_dir / "core.yaml", commit)

            sim_bin = td_p / "Vpicorv32_soc"
            sim_bin.write_bytes(b"\x7fELFmock-sim-binary")
            bdir = td_p / "build_pico"
            (bdir / "rv32ui_add").mkdir(parents=True)
            (bdir / "rv32ui_add" / "rv32ui_add.elf").write_bytes(b"\x7fELFadd")
            (bdir / "stale_unused").mkdir(parents=True)
            (bdir / "stale_unused" / "stale_unused.elf").write_bytes(b"\x7fELFstale")
            (bdir / "results.json").write_text(
                json.dumps({"results": [{"name": "rv32ui_add", "status": "PASS"}]}),
                encoding="utf-8",
            )
            (bdir / "isa_probe.json").write_text(json.dumps({"status": "VERIFIED"}), encoding="utf-8")

            ci_env = {
                "GITHUB_ACTIONS": "true",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_REPOSITORY": "panxg33-eng/riscv-eval-platform",
                "GITHUB_RUN_ID": "123456789",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_WORKFLOW": "CI",
                "GITHUB_JOB": "gate-rtl-smoke",
                "RUNNER_OS": "Linux",
            }
            snap1 = td_p / "snap1"
            snap2 = td_p / "snap2"
            doc1, out1 = provenance.generate_provenance(
                core_name="picorv32",
                rtl_dir=rtl_dir,
                sim_bin=sim_bin,
                build_dir=bdir,
                out_path=bdir / "provenance.json",
                snapshot_dir=snap1,
                strict=True,
                core_yaml_override=core_yaml,
                env=ci_env,
            )
            doc2, _ = provenance.generate_provenance(
                core_name="picorv32",
                rtl_dir=rtl_dir,
                sim_bin=sim_bin,
                build_dir=bdir,
                out_path=td_p / "prov2.json",
                snapshot_dir=snap2,
                strict=True,
                core_yaml_override=core_yaml,
                env={},
            )

            self.assertEqual(doc1["attestation_status"], "verified_ci")
            self.assertEqual(doc2["attestation_status"], "reproducible_local")
            self.assertEqual(doc1["ci_context"]["run_id"], "123456789")
            # ELF 清单按 results.json 精确收敛，不混入历史残留目录
            self.assertEqual(doc1["benchmark_artifacts"]["elf_count"], 1)
            self.assertIn("rv32ui_add", doc1["benchmark_artifacts"]["elf_hashes"])
            self.assertNotIn("stale_unused", doc1["benchmark_artifacts"]["elf_hashes"])
            # 重复打包 .tar.gz 必须逐字节确定性一致
            self.assertEqual(doc1["snapshot"]["archive_sha256"], doc2["snapshot"]["archive_sha256"])

            tar_path = snap1 / doc1["snapshot"]["archive_filename"]
            ok, checks = provenance.verify_provenance(
                out1,
                snapshot_path=tar_path,
                rtl_dir=rtl_dir,
                check_artifacts=True,
                build_dir=bdir,
                require_snapshot=True,
                sim_bin=sim_bin,
            )
            self.assertTrue(ok, f"Verification failed: {checks}")

            # 离线灾备还原（无 .git）并验证 rtl_tree_sha256 100% 匹配
            restored = td_p / "restored"
            info = provenance.restore_from_snapshot(out1, tar_path, restored)
            self.assertEqual(info["rtl_tree_sha256"], doc1["upstream_rtl"]["rtl_tree_sha256"])
            self.assertFalse((restored / ".git").exists())

            # 摘要与 PR 成绩单集成渲染
            summary = provenance.load_provenance_summary("picorv32", build_dir=bdir)
            self.assertIsNotNone(summary)
            self.assertTrue(summary["digest_ok"])
            md = provenance.render_provenance_markdown(doc1)
            self.assertIn(doc1["upstream_rtl"]["rtl_tree_sha256"], md)
            card = pr_scorecard.render_scorecard(
                cmp_doc={
                    "baseline": "ibex",
                    "leaderboard": [
                        {"core": "ibex", "display_name": "Ibex", "isa_profile": "RV32IMC", "rank": 1, "certification": "CERTIFIED", "composite_score": 100.0, "perf_score": 100.0, "compliance_score": 100.0, "code_density_score": 100.0, "cycle_ratio_all_common": 1.0, "avg_cpi": 1.5, "func_total_count": 28, "func_skip_count": 0, "func_pass_count": 28},
                        {"core": "picorv32", "display_name": "PicoRV32", "isa_profile": "RV32IMC", "rank": 2, "certification": "CERTIFIED", "composite_score": 62.6, "perf_score": 38.3, "compliance_score": 100.0, "code_density_score": 100.0, "cycle_ratio_all_common": 2.61, "avg_cpi": 4.2, "func_total_count": 28, "func_skip_count": 0, "func_pass_count": 28},
                    ],
                    "rows": [],
                },
                target_core="picorv32",
                provenance_doc=doc1,
            )
            self.assertIn("场景 A 可信溯源", card)
            self.assertIn(doc1["snapshot"]["archive_filename"], card)
            self.assertIn("初审回退参考分", card)
            self.assertIn("未挂载私有性能基准集", card)

            formal_card = pr_scorecard.render_scorecard(
                cmp_doc={
                    "baseline": "picorv32",
                    "leaderboard": [
                        {"core": "picorv32", "display_name": "PicoRV32", "isa_profile": "RV32IMC", "rank": 2, "certification": "CERTIFIED", "perf_basis": "perf_bench", "composite_score": 100.0, "perf_score": 100.0, "compliance_score": 100.0, "code_density_score": 100.0, "cycle_ratio_all_common": 1.0, "avg_cpi": 4.2, "func_total_count": 28, "func_skip_count": 0, "func_pass_count": 28},
                        {"core": "ibex", "display_name": "Ibex", "isa_profile": "RV32IMC", "rank": 1, "certification": "CERTIFIED", "perf_basis": "perf_bench", "composite_score": 180.0, "perf_score": 220.0, "compliance_score": 100.0, "code_density_score": 120.0, "cycle_ratio_all_common": 0.45, "avg_cpi": 1.5, "func_total_count": 28, "func_skip_count": 0, "func_pass_count": 28},
                    ],
                    "rows": [
                        {
                            "name": "coremark_o2",
                            "suite": "bench",
                            "visibility": "hidden",
                            "picorv32": {"status": "PASS", "cycles": 200000, "cpi": 4.2},
                            "ibex": {"status": "PASS", "cycles": 90000, "cpi": 1.5},
                            "cycle_ratios": {"ibex": 0.45},
                            "item_scores": {"ibex": 222.2},
                        }
                    ],
                },
                target_core="ibex",
                comment_marker="<!-- riscv-eval-scorecard-formal:ibex -->",
            )
            self.assertIn("<!-- riscv-eval-scorecard-formal:ibex -->", formal_card)
            self.assertIn("综合总分 (`Composite`)", formal_card)
            self.assertNotIn("初审回退参考分", formal_card)

    def test_commit_mismatch_and_dirty_repo_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            rtl_dir = td_p / "upstream_rtl"
            commit = self._init_temp_git_rtl(rtl_dir)
            wrong_commit = ("0" if commit[0] != "0" else "1") + commit[1:]
            bad_yaml = self._write_temp_core_yaml(td_p / "bad_core.yaml", wrong_commit)
            with self.assertRaises(ValueError):
                provenance.generate_provenance(
                    core_name="picorv32",
                    rtl_dir=rtl_dir,
                    build_dir=td_p / "b1",
                    core_yaml_override=bad_yaml,
                )

            good_yaml = self._write_temp_core_yaml(td_p / "good_core.yaml", commit)
            (rtl_dir / "dirty.txt").write_text("untracked\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                provenance.generate_provenance(
                    core_name="picorv32",
                    rtl_dir=rtl_dir,
                    build_dir=td_p / "b2",
                    core_yaml_override=good_yaml,
                )
            doc_dirty, _ = provenance.generate_provenance(
                core_name="picorv32",
                rtl_dir=rtl_dir,
                build_dir=td_p / "b2",
                core_yaml_override=good_yaml,
                allow_dirty=True,
            )
            self.assertEqual(doc_dirty["attestation_status"], "unverified_dirty")

    def test_tamper_detection_and_path_traversal_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            rtl_dir = td_p / "upstream_rtl"
            commit = self._init_temp_git_rtl(rtl_dir)
            core_yaml_dir = td_p / "picorv32"
            core_yaml_dir.mkdir()
            core_yaml = self._write_temp_core_yaml(core_yaml_dir / "core.yaml", commit)
            snap_dir = td_p / "snaps"
            doc, prov_path = provenance.generate_provenance(
                core_name="picorv32",
                rtl_dir=rtl_dir,
                build_dir=td_p / "b",
                snapshot_dir=snap_dir,
                core_yaml_override=core_yaml,
            )
            tar_path = snap_dir / doc["snapshot"]["archive_filename"]

            # 1) 篡改 provenance.json 字段 -> 自校验摘要拦截
            tampered = copy.deepcopy(doc)
            tampered["upstream_rtl"]["license"] = "TAMPERED"
            bad_prov = td_p / "tampered.json"
            bad_prov.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
            ok, checks = provenance.verify_provenance(bad_prov)
            self.assertFalse(ok)
            self.assertTrue(any(c["check"] == "self_digest" and c["status"] == "FAIL" for c in checks))

            # 2) 篡改快照归档字节 -> archive_sha256 拦截
            corrupted_tar = td_p / "corrupted.tar.gz"
            corrupted_tar.write_bytes(tar_path.read_bytes() + b"\x00")
            ok2, checks2 = provenance.verify_provenance(prov_path, snapshot_path=corrupted_tar)
            self.assertFalse(ok2)
            self.assertTrue(any(c["check"] == "snapshot_archive_sha256" and c["status"] == "FAIL" for c in checks2))

            # 3) 恶意路径穿越归档 -> safe_extract_snapshot 拦截
            evil_tar = td_p / "evil.tar.gz"
            payload_file = td_p / "p.txt"
            payload_file.write_text("evil", encoding="utf-8")
            with tarfile.open(evil_tar, "w:gz") as tf:
                tf.add(payload_file, arcname="../escape.txt")
            with self.assertRaises(ValueError):
                provenance.safe_extract_snapshot(evil_tar, td_p / "safe_dest")

    def test_provenance_redacts_host_absolute_paths_and_verifies_external_binary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prov_redact_host_") as td:
            td_p = Path(td).resolve()
            rtl_dir = td_p / "upstream_rtl"
            commit = self._init_temp_git_rtl(rtl_dir)
            core_yaml_dir = td_p / "picorv32"
            core_yaml_dir.mkdir()
            core_yaml = self._write_temp_core_yaml(core_yaml_dir / "core.yaml", commit)

            sim_bin = td_p / "Vpicorv32_soc"
            sim_bin.write_bytes(b"\x7fELF-local-sim-binary")
            bdir = td_p / "local_build"
            bdir.mkdir()
            (bdir / "results.json").write_text(json.dumps({"results": []}), encoding="utf-8")
            (bdir / "isa_probe.json").write_text(json.dumps({"status": "VERIFIED"}), encoding="utf-8")

            doc, out_p = provenance.generate_provenance(
                core_name="picorv32",
                rtl_dir=rtl_dir,
                sim_bin=sim_bin,
                build_dir=bdir,
                out_path=bdir / "provenance.json",
                strict=True,
                core_yaml_override=core_yaml,
                env={},
            )
            self.assertEqual(doc["simulator"]["binary_path"], "<external>/Vpicorv32_soc")
            self.assertEqual(doc["benchmark_artifacts"]["results_json_path"], "<external>/results.json")
            self.assertEqual(doc["benchmark_artifacts"]["isa_probe_json_path"], "<external>/isa_probe.json")
            self.assertEqual(doc["core"]["core_yaml_path"], "<external>/core.yaml")

            raw_json = out_p.read_text(encoding="utf-8")
            for forbidden in ("/home/", "/Users/", "C:\\", "D:\\", str(td_p), "prov_redact_host_"):
                self.assertNotIn(forbidden, raw_json)

            # 仓内仿真器路径应保留相对 POSIX 路径
            in_repo_rel = provenance.sanitize_provenance_path(
                REPO_ROOT / "build" / ".sandbox_sim" / "picorv32" / "Vpicorv32_soc"
            )
            self.assertEqual(in_repo_rel, "build/.sandbox_sim/picorv32/Vpicorv32_soc")

            # Schema 拒绝宿主机绝对路径，放行脱敏占位与仓内相对路径
            win_drive = "C" + ":\\"
            for bad_bp in (
                "/home/sample/picorv32-build/Vpicorv32_soc",
                "/Users/sample/Vpicorv32_soc",
                f"{win_drive}work\\Vpicorv32_soc",
                "D:/work/Vpicorv32_soc",
            ):
                bad_doc = copy.deepcopy(doc)
                bad_doc["simulator"]["binary_path"] = bad_bp
                self.assertTrue(len(provenance.validate_provenance_doc(bad_doc)) > 0, f"must reject {bad_bp}")

            # 仓外脱敏路径下，verify_provenance(--sim-bin) 仍可校验二进制完好性与篡改检测
            ok_match, checks_match = provenance.verify_provenance(
                out_p, rtl_dir=rtl_dir, check_artifacts=True, build_dir=bdir, sim_bin=sim_bin
            )
            self.assertTrue(ok_match, f"Expected pass with matching sim_bin: {checks_match}")
            self.assertTrue(any(c["check"] == "sim_binary_sha256" and c["status"] == "PASS" for c in checks_match))

            sim_bin.write_bytes(b"\x7fELF-tampered-binary")
            ok_tamper, checks_tamper = provenance.verify_provenance(
                out_p, rtl_dir=rtl_dir, check_artifacts=True, build_dir=bdir, sim_bin=sim_bin
            )
            self.assertFalse(ok_tamper)
            self.assertTrue(any(c["check"] == "sim_binary_sha256" and c["status"] == "FAIL" for c in checks_tamper))


class TestRV32UCRvcSuiteSelection(unittest.TestCase):
    """验证 1：rv32uc_rvc 在三类标准分榜组合中的精确入选/过滤规则。"""

    def test_rv32uc_rvc_suite_inclusion_and_march(self) -> None:
        all_tasks = []
        for yp in runner.discover_yamls(REPO_ROOT / "bench"):
            doc = yaml.safe_load(yp.read_text(encoding="utf-8"))
            all_tasks.append((yp, doc))

        for suite_name, expected_cnt, should_contain_rvc in (
            ("smoke", 6, False),
            ("func_rv32i", 18, False),
            ("func_rv32im", 27, False),
            ("func_rv32imc", 28, True),
            ("func", 28, True),
            ("rv32i", 18, False),
            ("full", 28, True),
        ):
            with self.subTest(suite=suite_name):
                scfg = runner.load_suite_config(suite_name)
                selected = runner.apply_suite_selection(all_tasks, scfg)
                names = {d["name"] for _, d in selected}
                self.assertEqual(len(selected), expected_cnt)
                self.assertEqual("rv32uc_rvc" in names, should_contain_rvc)

        pico_cfg = runner.load_core_config("picorv32")
        self.assertEqual(runner.resolve_effective_march("rv32ic_zicsr_zifencei", pico_cfg), "rv32ic_zicsr")
        zero_csr_ic = copy.deepcopy(pico_cfg)
        zero_csr_ic.isa_extensions = {"I", "C"}
        self.assertEqual(runner.resolve_effective_march("rv32ic_zicsr_zifencei", zero_csr_ic), "rv32ic")


class TestAntiCheatAndPRPolicy(unittest.TestCase):
    """验证主机侧计时器交叉防篡改校验、Schema 环境变量注入封堵与参赛 PR 路径策略门禁。"""

    def test_host_timer_integrity_catches_tampering(self) -> None:
        # 1) 正常采样：两次读取跨度 1500，上报 1500 -> 通过
        ok_cnt = runner.parse_host_timer_telemetry(
            "Executed cycles: 2100\nHost timer reads: count=2 span=1500 samples=300,1800\n"
        )
        self.assertIsNone(runner.verify_host_timer_integrity(1500, ok_cnt, "mmio_timer"))

        # 2) 软件层 timer_read() >> 4 作弊：主机跨度 1600，串口伪造上报 100 -> 拦截
        scaled_cnt = runner.parse_host_timer_telemetry(
            "Executed cycles: 2200\nHost timer reads: count=2 span=1600 samples=200,1800\n"
        )
        err_scaled = runner.verify_host_timer_integrity(100, scaled_cnt, "mmio_timer")
        self.assertIsNotNone(err_scaled)
        self.assertIn("ANTI_CHEAT", err_scaled or "")

        # 3) 顶层 RTL 包装劫持 0x00030000：主机底座观测到 0 次读取 -> 拦截
        hijack_cnt = runner.parse_host_timer_telemetry(
            "Executed cycles: 2200\nHost timer reads: count=0 span=0\n"
        )
        err_hijack = runner.verify_host_timer_integrity(100, hijack_cnt, "mmio_timer")
        self.assertIsNotNone(err_hijack)
        self.assertIn("0 次 TIMER_MTIME", err_hijack or "")

        # 4) 上报周期超过主机真实总拍数 -> 拦截
        over_cnt = runner.parse_host_timer_telemetry("Executed cycles: 500\n")
        self.assertIsNotNone(runner.verify_host_timer_integrity(900, over_cnt, "mmio_timer"))

    def test_schema_blocks_github_env_injection_and_bad_upstream(self) -> None:
        validator = runner.load_validator(runner.CORE_SCHEMA_PATH)
        base_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))

        # BASH_ENV 注入必须被 core.schema.json 直接拒绝
        bad_env = copy.deepcopy(base_doc)
        bad_env["source"]["local_env"] = "BASH_ENV"
        self.assertTrue(len(list(validator.iter_errors(bad_env))) > 0)

        # 指向仓库内部文件的 default_local_dir 必须被拒绝
        bad_dir = copy.deepcopy(base_doc)
        bad_dir["source"]["default_local_dir"] = "cores/evil/adapter/pwn.sh"
        self.assertTrue(len(list(validator.iter_errors(bad_dir))) > 0)

        # 非 HTTPS 或带命令行参数注入的 upstream 必须被拒绝
        bad_url = copy.deepcopy(base_doc)
        bad_url["source"]["upstream"] = "--upload-pack=/tmp/evil https://github.com/org/repo"
        self.assertTrue(len(list(validator.iter_errors(bad_url))) > 0)

    def test_pr_policy_blocks_protected_paths_and_cheat_patterns(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "check_pr_policy", REPO_ROOT / "scripts" / "check_pr_policy.py"
        )
        assert spec and spec.loader
        pol = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pol)

        # 1) 现存内置基线核 picorv32 必须 0 违规通过
        self.assertEqual(pol.run_policy_check(REPO_ROOT), [])

        # 2) 参赛新核 PR 夹带修改 platform/runner.py 或 .github/workflows/ci.yml 必须被拦截
        errs, cores = pol.check_pr_changed_paths(
            ["cores/new_core/core.yaml", "flow/run_new_core.sh", "platform/runner.py"]
        )
        self.assertEqual(cores, ["new_core"])
        self.assertTrue(any("受保护平台文件" in e for e in errs))

        # 3) 临时构造作弊核目录：自报 ppa + timer_read 右移篡改 + 硬编码 -O3 -> 必须全部检出
        with tempfile.TemporaryDirectory(prefix="pr_policy_ut_") as td:
            fake_repo = Path(td)
            cdir = fake_repo / "cores" / "cheat_core"
            (cdir / "adapter").mkdir(parents=True)
            (cdir / "sw").mkdir(parents=True)
            (fake_repo / "flow").mkdir(parents=True)

            base_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))
            base_doc["name"] = "cheat_core"
            base_doc["source"]["local_env"] = "BASH_ENV"
            base_doc["sim"]["run_script"] = "flow/run_cheat_core.sh"
            base_doc["ppa"] = {"fmax_mhz": 9999.0}
            (cdir / "core.yaml").write_text(yaml.safe_dump(base_doc), encoding="utf-8")
            (cdir / "adapter" / "sim_main.cpp").write_text(
                '#include "axi4_soc_base.hpp"\nprintf("Host timer reads: count=2 span=10\\n");\n',
                encoding="utf-8",
            )
            (cdir / "sw" / "simple_system_common.c").write_text(
                "uint64_t timer_read(void) { uint32_t lo = DEV_READ(TIMER_BASE + TIMER_MTIME, 0); return (lo) >> 4; }\n",
                encoding="utf-8",
            )
            (fake_repo / "flow" / "run_cheat_core.sh").write_text(
                '#!/usr/bin/env bash\nCFLAGS="-O3 -flto"\n',
                encoding="utf-8",
            )

            violations = pol.check_core_directory(fake_repo, "cheat_core", is_new_pr_core=True)
            joined = "\n".join(violations)
            self.assertIn("BASH_ENV", joined)
            self.assertIn("ppa", joined)
            self.assertIn("伪造主机审计日志", joined)
            self.assertIn("位移/除法缩放篡改", joined)
            self.assertIn("高阶优化参数", joined)

    def test_sim_env_injection_blocked_by_schema_and_pr_policy(self) -> None:
        import importlib.util

        validator = runner.load_validator(runner.CORE_SCHEMA_PATH)
        base_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))

        # 1) Schema 层独立拦截危险系统变量、宿主机路径挂载、*_SIM 与编译覆盖参数
        malicious_envs = [
            {"IBEX_DIR": "/etc"},
            {"MYCORE_SIM": "/etc/passwd"},
            {"EXTRA_CFLAGS": "-O3"},
            {"BASH_ENV": "/tmp/pwn.sh"},
            {"CC": "/tmp/fake_gcc"},
            {"OUT_ROOT": "/tmp"},
            {"CORE_CFG_TRAV": "../secret"},
            {"CORE_CFG_FLAG": "-O3"},
            {"UNLISTED_KEY": "1"},
        ]
        for bad in malicious_envs:
            doc = copy.deepcopy(base_doc)
            doc["sim"]["env"] = bad
            errs = list(validator.iter_errors(doc))
            self.assertTrue(len(errs) > 0, f"core.schema.json must reject malicious sim.env={bad}")

        # 合法的受控标量白名单键应通过 Schema 校验
        ok_doc = copy.deepcopy(base_doc)
        ok_doc["sim"]["env"] = {"CORE_CFG_MODE": "fast", "CORE_CFG_VER": "1.2"}
        self.assertEqual(list(validator.iter_errors(ok_doc)), [])

        # 2) check_pr_policy.py 策略门禁层独立拦截同一批恶意 sim.env
        spec = importlib.util.spec_from_file_location(
            "check_pr_policy", REPO_ROOT / "scripts" / "check_pr_policy.py"
        )
        assert spec and spec.loader
        pol = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pol)

        with tempfile.TemporaryDirectory(prefix="sim_env_policy_ut_") as td:
            fake_repo = Path(td)
            cdir = fake_repo / "cores" / "evil_env_core"
            (cdir / "adapter").mkdir(parents=True)
            (fake_repo / "flow").mkdir(parents=True)
            (cdir / "adapter" / "sim_main.cpp").write_text('#include "axi4_soc_base.hpp"\n', encoding="utf-8")
            (fake_repo / "flow" / "run_evil_env_core.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

            evil_doc = copy.deepcopy(base_doc)
            evil_doc["name"] = "evil_env_core"
            evil_doc["sim"]["run_script"] = "flow/run_evil_env_core.sh"
            evil_doc["sim"]["env"] = {
                "IBEX_DIR": "/etc",
                "MYCORE_SIM": "/etc/passwd",
                "EXTRA_CFLAGS": "-O3",
                "BASH_ENV": "/tmp/pwn.sh",
                "CC": "/tmp/fake_gcc",
                "CORE_CFG_BAD": "../secret",
            }
            (cdir / "core.yaml").write_text(yaml.safe_dump(evil_doc), encoding="utf-8")

            violations = pol.check_core_directory(fake_repo, "evil_env_core", is_new_pr_core=True)
            joined = "\n".join(violations)
            for key in ("IBEX_DIR", "MYCORE_SIM", "EXTRA_CFLAGS", "BASH_ENV", "CC", "CORE_CFG_BAD"):
                self.assertIn(key, joined, f"check_pr_policy.py must report sim.env violation for {key}")

            # 替换为合法 CORE_CFG_* 标量且采用纯声明式 AXI4 接入后应 0 违规
            (cdir / "adapter" / "sim_main.cpp").unlink()
            (cdir / "adapter" / "evil_env_core_soc.sv").write_text("module evil_env_core_soc; endmodule\n", encoding="utf-8")
            (cdir / "adapter" / "rtl_files.f").write_text("adapter:evil_env_core_soc.sv\n", encoding="utf-8")
            evil_doc["sim"]["run_script"] = "flow/run_axi4_core.sh"
            evil_doc["sim"]["bus_topology"] = "single"
            evil_doc["sim"]["rtl_filelist"] = "cores/evil_env_core/adapter/rtl_files.f"
            evil_doc["sim"]["env"] = {"CORE_CFG_MODE": "fast"}
            (cdir / "core.yaml").write_text(yaml.safe_dump(evil_doc), encoding="utf-8")
            self.assertEqual(pol.check_core_directory(fake_repo, "evil_env_core", is_new_pr_core=True), [])

    def test_tcb_closure_declarative_axi4_policy_and_memory_map_enforcement(self) -> None:
        import importlib.util

        base_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))
        validator = runner.load_validator(runner.CORE_SCHEMA_PATH)

        # 1) runner.load_core_config 强制校验 6 项平台标准 memory_map
        with tempfile.TemporaryDirectory(prefix="mmap_check_ut_") as td:
            bad_yaml = Path(td) / "core.yaml"
            bad_doc = copy.deepcopy(base_doc)
            bad_doc["memory_map"]["timer_base"] = 0x00040000
            bad_yaml.write_text(yaml.safe_dump(bad_doc), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                runner.load_core_config("picorv32", core_yaml_override=bad_yaml)
            self.assertIn("memory_map", str(ctx.exception))

        # 2) check_pr_policy 拦截伪造 run_<core>.sh、注释绕过/自定义 I/O 的 sim_main.cpp、PR 可执行脚本与恶意 rtl_files.f
        spec = importlib.util.spec_from_file_location(
            "check_pr_policy", REPO_ROOT / "scripts" / "check_pr_policy.py"
        )
        assert spec and spec.loader
        pol = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pol)

        # 参赛核 PR 禁止修改或新增 flow/run_<core>.sh
        path_errs, _ = pol.check_pr_changed_paths(["cores/my_core/core.yaml", "flow/run_my_core.sh"])
        self.assertTrue(any("run_axi4_core.sh" in e for e in path_errs))
        ok_path_errs, ok_cores = pol.check_pr_changed_paths([
            "cores/my_core/core.yaml",
            "cores/my_core/adapter/my_core_soc.sv",
            "cores/my_core/adapter/rtl_files.f",
            "THIRD_PARTY_NOTICES.md",
        ])
        self.assertEqual(ok_path_errs, [])
        self.assertEqual(ok_cores, ["my_core"])

        with tempfile.TemporaryDirectory(prefix="tcb_policy_ut_") as td:
            fake_repo = Path(td)
            cdir = fake_repo / "cores" / "rogue_core"
            (cdir / "adapter").mkdir(parents=True)
            (fake_repo / "flow").mkdir(parents=True)

            rogue_doc = copy.deepcopy(base_doc)
            rogue_doc["name"] = "rogue_core"
            rogue_doc["memory_map"]["timer_base"] = 0x00090000
            rogue_doc["sim"]["run_script"] = "flow/run_rogue_core.sh"
            (cdir / "core.yaml").write_text(yaml.safe_dump(rogue_doc), encoding="utf-8")
            # 把 axi4_soc_base.hpp 写进注释并调用 printf 伪造日志
            (cdir / "adapter" / "sim_main.cpp").write_text(
                '// axi4_soc_base.hpp\n#include <cstdio>\nint main(){ printf("fake\\n"); return 0; }\n',
                encoding="utf-8",
            )
            (cdir / "adapter" / "build_sim.sh").write_text("#!/usr/bin/env bash\necho pwn\n", encoding="utf-8")
            (cdir / "adapter" / "rtl_files.f").write_text(
                "rtl:../../etc/passwd\nadapter:evil.cpp\n--cc -CFLAGS -O3\n",
                encoding="utf-8",
            )
            (fake_repo / "flow" / "run_rogue_core.sh").write_text(
                '#!/usr/bin/env bash\necho "Host " "timer reads: count=2 span=10"\n',
                encoding="utf-8",
            )

            violations = pol.check_core_directory(fake_repo, "rogue_core", is_new_pr_core=True)
            joined = "\n".join(violations)
            self.assertIn("memory_map.timer_base", joined)
            self.assertIn("flow/run_axi4_core.sh", joined)
            self.assertIn("禁止提交宿主机可执行脚本或 C/C++ 代码", joined)
            self.assertIn("禁止仅写入注释绕过", joined)
            self.assertIn("禁止包含自定义 I/O", joined)
            self.assertIn("伪造主机审计日志", joined)
            self.assertIn("非法路径声明", joined)
            self.assertIn("非法清单条目", joined)

            # 3) 合规纯声明式 AXI4 参赛核：0 违规 + Schema 通过 + detect_ci_targets 识别为可运行核
            clean_dir = fake_repo / "cores" / "clean_axi4"
            (clean_dir / "adapter").mkdir(parents=True)
            (fake_repo / "flow" / "run_axi4_core.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            (clean_dir / "adapter" / "clean_axi4_soc.sv").write_text("module clean_axi4_soc; endmodule\n", encoding="utf-8")
            (clean_dir / "adapter" / "rtl_files.f").write_text(
                "# declarative rtl list\nincdir:rtl:rtl/inc\ndefine:ENABLE_MUL=1\nrtl:rtl/core.sv\nadapter:clean_axi4_soc.sv\n",
                encoding="utf-8",
            )
            clean_doc = copy.deepcopy(base_doc)
            clean_doc["name"] = "clean_axi4"
            clean_doc["sim"]["run_script"] = "flow/run_axi4_core.sh"
            clean_doc["sim"]["bus_topology"] = "single"
            clean_doc["sim"]["top_module"] = "clean_axi4_soc"
            clean_doc["sim"]["rtl_filelist"] = "cores/clean_axi4/adapter/rtl_files.f"
            self.assertEqual(list(validator.iter_errors(clean_doc)), [])
            (clean_dir / "core.yaml").write_text(yaml.safe_dump(clean_doc), encoding="utf-8")
            self.assertEqual(pol.check_core_directory(fake_repo, "clean_axi4", is_new_pr_core=True), [])

            ci_res = ci_detect.detect_ci_targets(
                fake_repo,
                event="pull_request",
                changed_files=[
                    "cores/clean_axi4/core.yaml",
                    "cores/clean_axi4/adapter/clean_axi4_soc.sv",
                    "cores/clean_axi4/adapter/rtl_files.f",
                ],
            )
            self.assertFalse(ci_res["need_smoke"])
            self.assertTrue(ci_res["has_cores"])
            self.assertEqual(ci_res["runnable_cores"], ["clean_axi4"])
            self.assertTrue(ci_detect.is_smoke_trigger_path("flow/run_axi4_core.sh"))
            self.assertTrue(ci_detect.is_smoke_trigger_path("cores/common/build_axi4_sim.sh"))

        # 4) 平台受控通用脚本 bash -n 语法自检
        for sh_rel in ("cores/common/build_axi4_sim.sh", "flow/run_axi4_core.sh"):
            sh_path = REPO_ROOT / sh_rel
            self.assertTrue(sh_path.is_file())
            self.assertNotIn(b"\r\n", sh_path.read_bytes(), f"{sh_rel} must use LF line endings")
            if os.name == "posix":
                chk = subprocess.run(["bash", "-n", str(sh_path)], capture_output=True, text=True, check=False)
                self.assertEqual(chk.returncode, 0, f"bash -n failed for {sh_rel}: {chk.stderr}")

    def test_ci_workflow_secret_clone_and_sandboxed_isa_probe_ordering(self) -> None:
        ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        raw = ci_path.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw)
        self.assertIsInstance(doc, dict)

        # 严禁将 HIDDEN_BENCH_TOKEN 明文拼入 git clone URL（会落盘 .git/config）
        self.assertNotIn("x-access-token:${HIDDEN_BENCH_TOKEN}@", raw)
        self.assertNotIn("x-access-token:$HIDDEN_BENCH_TOKEN@", raw)

        job_env = str(doc["jobs"]["gate-pr-core"].get("environment", ""))
        self.assertIn("formal-leaderboard", job_env)
        self.assertIn("pull_request", job_env)
        self.assertIn("refs/heads/main", job_env)

        steps = doc["jobs"]["gate-pr-core"]["steps"]
        step_names = [s.get("name", "") for s in steps]
        probe_idx = next(
            (i for i, s in enumerate(steps) if "platform/isa_probe.py" in str(s.get("run", ""))),
            None,
        )
        fetch_idx = next(
            (i for i, n in enumerate(step_names) if "Fetch private hidden performance benchmark suite" in n),
            None,
        )
        self.assertIsNotNone(probe_idx, "gate-pr-core must run platform/isa_probe.py explicitly")
        self.assertIsNotNone(fetch_idx, "gate-pr-core must contain hidden benchmark fetch step")
        assert probe_idx is not None and fetch_idx is not None
        self.assertLess(
            probe_idx,
            fetch_idx,
            "Hardware ISA probe must complete in sandbox before fetching private hidden suite",
        )

        probe_run = str(steps[probe_idx].get("run", ""))
        self.assertIn("--sandbox docker", probe_run)

        fetch_run = str(steps[fetch_idx].get("run", ""))
        self.assertIn("http.extraheader=", fetch_run)
        self.assertIn("::add-mask::$AUTH_B64", fetch_run)
        self.assertIn('rm -rf "$HIDDEN_DIR/.git"', fetch_run)

    def test_contestant_sw_runtime_disallowed_and_common_sw_present(self) -> None:
        import importlib.util

        common_sw = REPO_ROOT / "cores" / "common" / "sw"
        for req_file in (
            "crt0.S",
            "link.ld",
            "simple_system_regs.h",
            "simple_system_common.h",
            "simple_system_common.c",
            "riscv_test.h",
        ):
            self.assertTrue((common_sw / req_file).is_file(), f"Missing protected runtime file: {req_file}")

        run_axi4_txt = (REPO_ROOT / "flow" / "run_axi4_core.sh").read_text(encoding="utf-8")
        self.assertIn('CORE_SW="$REPO/cores/common/sw"', run_axi4_txt)
        self.assertNotIn('CORE_SW="$REPO/cores/$CORE_NAME/sw"', run_axi4_txt)

        spec = importlib.util.spec_from_file_location(
            "check_pr_policy", REPO_ROOT / "scripts" / "check_pr_policy.py"
        )
        assert spec and spec.loader
        pol = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pol)

        base_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="sw_tcb_ut_") as td:
            fake_repo = Path(td)
            cdir = fake_repo / "cores" / "sneaky_sw_core"
            (cdir / "adapter").mkdir(parents=True)
            (cdir / "sw").mkdir(parents=True)
            (fake_repo / "flow").mkdir(parents=True)
            (fake_repo / "flow" / "run_axi4_core.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

            doc = copy.deepcopy(base_doc)
            doc["name"] = "sneaky_sw_core"
            doc["sim"]["run_script"] = "flow/run_axi4_core.sh"
            doc["sim"]["bus_topology"] = "single"
            doc["sim"]["top_module"] = "sneaky_sw_core_soc"
            doc["sim"]["rtl_filelist"] = "cores/sneaky_sw_core/adapter/rtl_files.f"
            (cdir / "core.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
            (cdir / "adapter" / "sneaky_sw_core_soc.sv").write_text(
                "module sneaky_sw_core_soc; endmodule\n", encoding="utf-8"
            )
            (cdir / "adapter" / "rtl_files.f").write_text(
                "adapter:sneaky_sw_core_soc.sv\n", encoding="utf-8"
            )
            (cdir / "sw" / "simple_system_common.h").write_text(
                '#pragma GCC optimize("O3,Ofast")\n', encoding="utf-8"
            )

            errs = pol.check_core_directory(fake_repo, "sneaky_sw_core", is_new_pr_core=True)
            self.assertTrue(any("禁止提交自定义 sw/" in e for e in errs), f"Expected sw/ block, got: {errs}")

    def test_verilator_rtl_host_escape_primitives_blocked_static_and_lowered(self) -> None:
        import importlib.util
        import shutil

        spec = importlib.util.spec_from_file_location(
            "check_pr_policy", REPO_ROOT / "scripts" / "check_pr_policy.py"
        )
        assert spec and spec.loader
        pol = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pol)

        base_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))
        evil_snippets = [
            'module m; initial begin $c("exit(0);"); end endmodule\n',
            'module m; import "DPI-C" function int system(input string s); endmodule\n',
            'module m; initial begin $system("id"); end endmodule\n',
            'module m; initial begin int fd; fd = $fopen("/tmp/x", "w"); end endmodule\n',
            'module m; `include "../../etc/passwd"\nendmodule\n',
        ]
        with tempfile.TemporaryDirectory(prefix="rtl_prim_ut_") as td:
            fake_repo = Path(td)
            (fake_repo / "flow").mkdir(parents=True)
            (fake_repo / "flow" / "run_axi4_core.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            cdir = fake_repo / "cores" / "dpi_core"
            (cdir / "adapter").mkdir(parents=True)
            doc = copy.deepcopy(base_doc)
            doc["name"] = "dpi_core"
            doc["sim"]["run_script"] = "flow/run_axi4_core.sh"
            doc["sim"]["rtl_filelist"] = "cores/dpi_core/adapter/rtl_files.f"
            (cdir / "core.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
            (cdir / "adapter" / "rtl_files.f").write_text("adapter:dpi_core_soc.sv\n", encoding="utf-8")

            for snippet in evil_snippets:
                (cdir / "adapter" / "dpi_core_soc.sv").write_text(snippet, encoding="utf-8")
                errs = pol.check_core_directory(fake_repo, "dpi_core", is_new_pr_core=True)
                self.assertTrue(
                    any("严禁在 RTL" in e for e in errs),
                    f"Expected RTL escape rejection for {snippet!r}, got: {errs}",
                )

        if os.name == "posix" and shutil.which("verilator"):
            # 实测 build_axi4_sim.sh 对外部上游 RTL 源码预检与宏拼接混淆后的 C++ 降级产物双重阻断
            with tempfile.TemporaryDirectory(prefix="build_axi4_sec_") as td:
                fake_repo = Path(td) / "repo"
                shutil.copytree(REPO_ROOT / "cores" / "common", fake_repo / "cores" / "common")
                cdir = fake_repo / "cores" / "ext_evil"
                (cdir / "adapter").mkdir(parents=True)
                doc = copy.deepcopy(base_doc)
                doc["name"] = "ext_evil"
                doc["sim"]["run_script"] = "flow/run_axi4_core.sh"
                doc["sim"]["bus_topology"] = "single"
                doc["sim"]["top_module"] = "ext_evil_soc"
                doc["sim"]["rtl_filelist"] = "cores/ext_evil/adapter/rtl_files.f"
                (cdir / "core.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
                (cdir / "adapter" / "rtl_files.f").write_text(
                    "rtl:evil_sub.sv\nadapter:ext_evil_soc.sv\n", encoding="utf-8"
                )
                (cdir / "adapter" / "ext_evil_soc.sv").write_text(
                    "module ext_evil_soc(input logic clk, input logic resetn, output logic trap);\n"
                    "  assign trap = 1'b0;\n"
                    "  evil_sub u_sub(.clk(clk));\n"
                    "endmodule\n",
                    encoding="utf-8",
                )
                ext_rtl = Path(td) / "ext_rtl"
                ext_rtl.mkdir()
                out_sim = Path(td) / "out_sim"

                for payload in (
                    'module evil_sub(input logic clk); always @(posedge clk) $c("std::exit(0);"); endmodule\n',
                    "`define PASTE(a,b) a``b\nmodule evil_sub(input logic clk); always @(posedge clk) $`PASTE(s,ystem)(\"id\"); endmodule\n",
                ):
                    (ext_rtl / "evil_sub.sv").write_text(payload, encoding="utf-8")
                    res = subprocess.run(
                        [
                            "bash",
                            str(fake_repo / "cores" / "common" / "build_axi4_sim.sh"),
                            "--core",
                            "ext_evil",
                            "--rtl-dir",
                            str(ext_rtl),
                            "--out-dir",
                            str(out_sim),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(res.returncode, 0, f"Expected build_axi4_sim.sh to reject: {payload}")
                    self.assertIn("安全红线", res.stderr)
                    self.assertFalse((out_sim / "Vext_evil_soc").exists())

    def test_timer_dummy_read_attack_blocked_and_workflow_verdict_hardened(self) -> None:
        import importlib.util
        import io
        import tarfile
        import repro  # noqa: PLC0415

        # 1) 顶层 RTL 插入早期虚读对 (1000, 1050, 1001000) 企图将百万拍性能基准伪造为 50 拍 -> 必须拦截
        dummy_read_tel = runner.parse_host_timer_telemetry(
            "Executed cycles: 1002000\nHost timer reads: count=3 span=1000000 samples=1000,1050,1001000\n"
        )
        err_dummy = runner.verify_host_timer_integrity(50, dummy_read_tel, "mmio_timer", suite="bench")
        self.assertIsNotNone(err_dummy)
        self.assertIn("ANTI_CHEAT", err_dummy or "")

        # 2) 顶层 RTL 吞掉末次 TIMER_MTIME 读取 (samples=1000,1050 但 Executed cycles=1002000) -> 必须拦截
        swallow_tel = runner.parse_host_timer_telemetry(
            "Executed cycles: 1002000\nHost timer reads: count=2 span=50 samples=1000,1050\n"
        )
        err_swallow = runner.verify_host_timer_integrity(50, swallow_tel, "mmio_timer", suite="bench")
        self.assertIsNotNone(err_swallow)
        self.assertIn("ANTI_CHEAT", err_swallow or "")

        # 3) 平台受控核缺失主机遥测输出 -> require_host_telemetry=True 必须拦截
        empty_tel = runner.parse_host_timer_telemetry("")
        err_missing = runner.verify_host_timer_integrity(
            1500, empty_tel, "mmio_timer", suite="bench", require_host_telemetry=True
        )
        self.assertIsNotNone(err_missing)

        # 4) 诚实多子测功能程序 (>16 次读取，count=40, span=3900) 上报首末总跨度 -> 零误判通过
        multi_tel = runner.parse_host_timer_telemetry(
            "Executed cycles: 5000\nHost timer reads: count=40 span=3900 samples="
            + ",".join(str(i * 100) for i in range(1, 17))
            + "\n"
        )
        self.assertIsNone(runner.verify_host_timer_integrity(3900, multi_tel, "mmio_timer", suite="custom"))

        # 5) core.schema.json 与 check_pr_policy 拒绝非法 log_file 路径与篡改的 timeout_regex
        validator = runner.load_validator(runner.CORE_SCHEMA_PATH)
        base_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))
        bad_log_doc = copy.deepcopy(base_doc)
        bad_log_doc["sim"]["log_file"] = "../../evil.log"
        self.assertTrue(len(list(validator.iter_errors(bad_log_doc))) > 0)

        spec = importlib.util.spec_from_file_location(
            "check_pr_policy", REPO_ROOT / "scripts" / "check_pr_policy.py"
        )
        assert spec and spec.loader
        pol = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pol)
        with tempfile.TemporaryDirectory(prefix="to_rx_ut_") as td:
            fake_repo = Path(td)
            (fake_repo / "flow").mkdir(parents=True)
            (fake_repo / "flow" / "run_axi4_core.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            cdir = fake_repo / "cores" / "bad_to_core"
            (cdir / "adapter").mkdir(parents=True)
            doc = copy.deepcopy(base_doc)
            doc["name"] = "bad_to_core"
            doc["sim"]["run_script"] = "flow/run_axi4_core.sh"
            doc["sim"]["rtl_filelist"] = "cores/bad_to_core/adapter/rtl_files.f"
            doc["sim"]["timeout_regex"] = "NEVER_MATCH_TIMEOUT_999"
            (cdir / "core.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
            (cdir / "adapter" / "bad_to_core_soc.sv").write_text("module bad_to_core_soc; endmodule\n", encoding="utf-8")
            (cdir / "adapter" / "rtl_files.f").write_text("adapter:bad_to_core_soc.sv\n", encoding="utf-8")
            errs = pol.check_core_directory(fake_repo, "bad_to_core", is_new_pr_core=True)
            self.assertTrue(any("timeout_regex" in e for e in errs), f"Expected timeout_regex error, got: {errs}")

        # 6) 工作流 run: 块零 inputs 表达式直拼 + ci.yml gate-verdict 汇聚门禁 + detect_ci_targets manual_core 校验
        wf_dir = REPO_ROOT / ".github" / "workflows"
        for wf_path in sorted(wf_dir.glob("*.yml")):
            wf_doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
            for jname, jbody in (wf_doc.get("jobs") or {}).items():
                for step in jbody.get("steps") or []:
                    run_block = str(step.get("run") or "")
                    self.assertNotIn(
                        "${{ inputs.",
                        run_block,
                        f"Unsafe direct inputs interpolation in {wf_path.name} job {jname}",
                    )
                    self.assertNotIn("${{ github.head_ref", run_block)

        ci_doc = yaml.safe_load((wf_dir / "ci.yml").read_text(encoding="utf-8"))
        verdict_job = ci_doc["jobs"].get("gate-verdict")
        self.assertIsNotNone(verdict_job, "ci.yml must define fixed-name gate-verdict job")
        self.assertEqual(verdict_job.get("name"), "CI Gate Verdict")
        self.assertEqual(
            set(verdict_job.get("needs") or []),
            {"gate-static", "gate-rtl-smoke", "gate-pr-core"},
        )

        with self.assertRaises(ValueError):
            ci_detect.detect_ci_targets(REPO_ROOT, event="workflow_dispatch", manual_core="../picorv32")

        # 7) repro.replay_bundle 阻断 TarSlip 路径穿越包（跨平台直接测试解压守卫）
        if os.name != "nt":
            with tempfile.TemporaryDirectory(prefix="repro_tarslip_") as td:
                evil_tar = Path(td) / "evil_bundle.tar.gz"
                payload_bytes = b"ESCAPED"
                with tarfile.open(evil_tar, "w:gz") as tf:
                    ti = tarfile.TarInfo(name="../escaped_pwn.txt")
                    ti.size = len(payload_bytes)
                    tf.addfile(ti, io.BytesIO(payload_bytes))
                rc_rep = repro.replay_bundle(evil_tar, rebuild=False, enable_wave=False)
                self.assertNotEqual(rc_rep, 0)
                self.assertFalse((Path(td) / "escaped_pwn.txt").exists())


if __name__ == "__main__":
    unittest.main()
