#!/usr/bin/env python3
"""tests/test_dynamic_profile.py -- 动态指令执行画像引擎单元测试

覆盖范围：
  1. classify_mnemonic 与 is_rvc_mnemonic 覆盖 RV32I/M/C/Zicsr/A 全部 6 类；
  2. profile_from_pc_hist 精确计算静态 vs 动态占比差异（验证热循环权重拉升）与 RVC 动态占比；
  3. profile_from_ibex_trace 兼容解析 Ibex `trace_core_*.log`；
  4. aggregate_profiles 指令加权占比与程序等权宏平均占比校验；
  5. render_markdown_report 遵守 脱敏约束（不泄漏隐藏单题名称）。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PLATFORM_DIR = REPO_ROOT / "platform"
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

import dynamic_profile as dp  # noqa: E402
import isa_coverage as ic  # noqa: E402
import report  # noqa: E402
import runner  # noqa: E402


class TestDynamicProfileEngine(unittest.TestCase):
    """验证 动态指令执行画像解析、分类、聚合与脱敏输出。"""

    def test_classify_mnemonic_and_rvc(self) -> None:
        self.assertEqual(dp.classify_mnemonic("addi"), "ALU")
        self.assertEqual(dp.classify_mnemonic("c.addi4spn"), "ALU")
        self.assertEqual(dp.classify_mnemonic("lw"), "LSU")
        self.assertEqual(dp.classify_mnemonic("c.swsp"), "LSU")
        self.assertEqual(dp.classify_mnemonic("c.lbu"), "LSU")
        self.assertEqual(dp.classify_mnemonic("c.sh"), "LSU")
        self.assertEqual(dp.classify_mnemonic("amoadd.w"), "LSU")
        self.assertEqual(dp.classify_mnemonic("c.zext.b"), "ALU")
        self.assertEqual(dp.classify_mnemonic("bne"), "Branch")
        self.assertEqual(dp.classify_mnemonic("c.beqz"), "Branch")
        self.assertEqual(dp.classify_mnemonic("mul"), "MulDiv")
        self.assertEqual(dp.classify_mnemonic("c.mul"), "MulDiv")
        self.assertEqual(dp.classify_mnemonic("remu"), "MulDiv")
        self.assertEqual(dp.classify_mnemonic("csrrs"), "System")
        self.assertEqual(dp.classify_mnemonic("fence"), "System")
        self.assertEqual(dp.classify_mnemonic("custom_op_xyz"), "Other")
        self.assertTrue(dp.is_rvc_mnemonic("c.mv"))
        self.assertFalse(dp.is_rvc_mnemonic("addi"))
        # 与 platform/isa_coverage.py 全量 RV32I(40) + RV32M(8) + Zicsr(6) 100% 对齐，绝不落入 Other
        for inst in ic.RV32I_ALL:
            self.assertNotEqual(dp.classify_mnemonic(inst), "Other", f"RV32I {inst} misclassified")
        for inst in ic.RV32M_ALL:
            self.assertEqual(dp.classify_mnemonic(inst), "MulDiv", f"RV32M {inst} misclassified")
        for inst in ic.ZICSR_ALL:
            self.assertEqual(dp.classify_mnemonic(inst), "System", f"Zicsr {inst} misclassified")

    def test_profile_from_pc_hist_static_vs_dynamic_loop_hotspot(self) -> None:
        dis_sample = """
00100080 <_start>:
  100080:	00001117          	auipc	sp,0x1
  100084:	00012503          	lw	a0,0(sp)
  100088:	02b50533          	mul	a0,a0,a1
  10008c:	0505                	c.addi	a0,1
  10008e:	f9fd                	c.bnez	a0,100088
  100090:	00000073          	ecall
  100094:	0000                	c.unimp
"""
        # 循环体 (100088 mul, 10008c c.addi, 10008e c.bnez) 各执行 100 次，其余各 1 次
        hist_sample = """# format=pc_hist_v1 unique_pcs=6 total_retired=303
0x00100080 1
0x00100084 1
0x00100088 100
0x0010008c 100
0x0010008e 100
0x00100090 1
"""
        with tempfile.TemporaryDirectory(prefix="dynprof_ut_") as td:
            dis_p = Path(td) / "demo.dis"
            hist_p = Path(td) / "pc_hist.txt"
            dis_p.write_text(dis_sample, encoding="utf-8")
            hist_p.write_text(hist_sample, encoding="utf-8")

            rep = dp.profile_from_pc_hist(dis_p, hist_p)
            self.assertEqual(rep["total_retired"], 303)
            self.assertEqual(rep["matched_retired"], 303)
            self.assertEqual(rep["unmatched_retired"], 0)
            self.assertFalse(rep["header_total_mismatch"])
            # c.unimp 数据填充被忽略，静态指令数为 6，Other=0
            self.assertEqual(rep["static_total"], 6)
            self.assertEqual(rep["static_categories"]["Other"]["count"], 0)
            # 静态 MulDiv 仅 1/6 (16.67%)，动态拉升至 100/303 (33.0%)
            self.assertAlmostEqual(rep["static_categories"]["MulDiv"]["pct"], 16.67, places=2)
            self.assertAlmostEqual(rep["categories"]["MulDiv"]["pct"], 33.0, places=1)
            # RVC 动态为 200/303 (66.01%)
            self.assertEqual(rep["rvc_count"], 200)
            self.assertAlmostEqual(rep["rvc_pct"], 66.01, places=2)
            # 6 类之和约等于 100%
            pct_sum = sum(rep["categories"][c]["pct"] for c in dp.CATEGORY_ORDER)
            self.assertAlmostEqual(pct_sum, 100.0, delta=0.1)

    def test_profile_from_ibex_trace(self) -> None:
        trace_sample = """Time\tCycle\tPC\tInsn\tDecoded instruction\tRegister and memory contents
100\t10\t00100080\t00001117\tauipc\tx2, 0x1
110\t11\t00100084\t02b50533\tmul\tx10, x10, x11
120\t12\t00100088\t    4108\tc.lw\tx10, 0(x10)
130\t13\t0010008a\tfe051ce3\t-->bne\tx10, x0, -8
140\t14\t00100090\t00000073\t==>ecall\t
"""
        dis_sample = """
  100080:\t00001117\tauipc\tsp,0x1
  100084:\t02b50533\tmul\ta0,a0,a1
  100088:\t4108\tc.lw\ta0,0(a0)
  10008a:\tfe051ce3\tbne\ta0,zero,100082
  100090:\t00000073\tecall
"""
        with tempfile.TemporaryDirectory(prefix="dynprof_ibex_") as td:
            tp = Path(td) / "trace_core_00000000.log"
            dp_dis = Path(td) / "demo.dis"
            tp.write_text(trace_sample, encoding="utf-8")
            dp_dis.write_text(dis_sample, encoding="utf-8")
            rep = dp.profile_from_ibex_trace(tp, dis_path=dp_dis)
            self.assertEqual(rep["source"], "ibex_trace")
            self.assertEqual(rep["matched_retired"], 5)
            self.assertEqual(rep["trap_or_intr_events"], 2)
            self.assertEqual(rep["categories"]["ALU"]["count"], 1)
            self.assertEqual(rep["categories"]["MulDiv"]["count"], 1)
            self.assertEqual(rep["categories"]["LSU"]["count"], 1)
            self.assertEqual(rep["categories"]["Branch"]["count"], 1)
            self.assertEqual(rep["categories"]["System"]["count"], 1)
            self.assertAlmostEqual(rep["rvc_pct"], 20.0, places=2)
            self.assertEqual(rep["static_total"], 5)
            self.assertAlmostEqual(rep["static_rvc_pct"], 20.0, places=2)

        # 同时验证空格分隔（非 Tab）的 -->/==> 也能精准计入 trap_or_intr_events
        space_trace = "100  10  00100080  fe051ce3  -->bne  x10, x0, -8\n110  11  00100084  00000073  ==>ecall\n"
        with tempfile.TemporaryDirectory(prefix="dynprof_ibex_sp_") as td2:
            tp2 = Path(td2) / "trace_core_00000000.log"
            tp2.write_text(space_trace, encoding="utf-8")
            rep2 = dp.profile_from_ibex_trace(tp2)
            self.assertEqual(rep2["matched_retired"], 2)
            self.assertEqual(rep2["trap_or_intr_events"], 2)
            self.assertEqual(rep2["categories"]["Branch"]["count"], 1)
            self.assertEqual(rep2["categories"]["System"]["count"], 1)

    def test_aggregate_and_hidden_redaction_in_markdown(self) -> None:
        p1 = {
            "name": "m_edge",
            "suite": "custom",
            "visibility": "public",
            "matched_retired": 100,
            "total_retired": 100,
            "rvc_count": 50,
            "rvc_pct": 50.0,
            "static_total": 20,
            "categories": {
                "ALU": {"count": 50, "pct": 50.0},
                "LSU": {"count": 20, "pct": 20.0},
                "Branch": {"count": 20, "pct": 20.0},
                "MulDiv": {"count": 10, "pct": 10.0},
                "System": {"count": 0, "pct": 0.0},
                "Other": {"count": 0, "pct": 0.0},
            },
            "static_categories": {
                "ALU": {"count": 10, "pct": 50.0},
                "LSU": {"count": 4, "pct": 20.0},
                "Branch": {"count": 4, "pct": 20.0},
                "MulDiv": {"count": 2, "pct": 10.0},
                "System": {"count": 0, "pct": 0.0},
                "Other": {"count": 0, "pct": 0.0},
            },
        }
        p_hid = dict(p1, name="TOP_SECRET_HIDDEN_BENCH", suite="bench", visibility="hidden")
        tr_pub = dp.aggregate_profiles([p1], group_key="public_l1")
        tr_hid = dp.aggregate_profiles([p_hid], group_key="perf_compute")
        payload = {
            "generated_at": "2026-12-25T00:30:00",
            "core": "picorv32",
            "source_mode": "pc_hist",
            "total_programs": 2,
            "public_count": 1,
            "hidden_count": 1,
            "hidden_names_redacted": True,
            "tracks": [tr_pub, tr_hid],
            "programs": [p1],  # 遵守 隐藏基准仅入赛道聚合，不进公开明细
        }
        md = dp.render_markdown_report(payload)
        self.assertIn("perf_compute", md)
        self.assertIn("m_edge", md)
        self.assertIn("程序等权宏平均占比", md)
        self.assertIn("pc_hist", md)
        self.assertNotIn("TOP_SECRET_HIDDEN_BENCH", md)

        # ibex_trace 模式不得误报 pc_hist；存在未匹配指令时输出告警
        ibex_payload = dict(payload, source_mode="ibex_trace", unmatched_total=12, skipped_count=1, failed_count=0, benchmark_tiers_seen=["shortened_sim"])
        md_ibex = dp.render_markdown_report(ibex_payload)
        self.assertIn("trace_core_*.log", md_ibex)
        self.assertNotIn("基于退休指令 PC 频次直方图", md_ibex)
        self.assertIn("12", md_ibex)
        self.assertIn("shortened_sim", md_ibex)

        # hidden_names_redacted=False 时必须输出 私有调试警告横幅；Other > 0 时自动显示 Other (%) 列
        p_other = dict(
            p1,
            name="other_demo",
            categories=dict(
                p1["categories"],
                ALU={"count": 40, "pct": 40.0},
                Other={"count": 10, "pct": 10.0},
            ),
        )
        tr_other = dp.aggregate_profiles([p_other], group_key="public_l1")
        debug_payload = dict(
            payload,
            hidden_names_redacted=False,
            tracks=[tr_other, tr_hid],
            programs=[p_other, p_hid],
        )
        md_dbg = dp.render_markdown_report(debug_payload)
        self.assertIn("私有调试模式警告", md_dbg)
        self.assertIn("含隐藏调试项", md_dbg)
        self.assertIn("Other (%)", md_dbg)
        self.assertIn("10.00%", md_dbg)

    def test_collect_one_test_rejects_timeout_fail_and_empty_hist(self) -> None:
        """验证 _collect_one_test 拦截退出码为 0 的周期超时、功能失败与空直方图，并对隐藏题脱敏。"""
        core_cfg = runner.load_core_config("picorv32")
        with tempfile.TemporaryDirectory(prefix="dynprof_guard_") as td:
            td_path = Path(td)
            test_dir = td_path / "dummy_case"
            test_dir.mkdir()
            yaml_path = test_dir / "test.yaml"
            out_root = td_path / "out"
            out_root.mkdir()

            base_doc = {
                "name": "dummy_case",
                "suite": "custom",
                "visibility": "public",
                "isa": {"march": "rv32imc_zicsr", "requires": ["I"]},
                "build": {"opt": "O2"},
                "run": {"max_cycles": 1000},
                "check": {"mode": "uart_regex", "pass_regex": r"^RESULT:\s*PASS$", "fail_regex": r"^RESULT:\s*FAIL"},
                "metrics": {},
            }

            def _make_fake_run(sim_stdout: str, uart_log: str, hist_txt: str, dis_txt: str):
                def _fake_run(cmd, cwd=None, env=None, capture_output=True, text=True, timeout=None, check=False):
                    wroot = Path(env["OUT_ROOT"])
                    tname = Path(cmd[2]).name
                    odir = wroot / tname
                    rdir = odir / "run"
                    rdir.mkdir(parents=True, exist_ok=True)
                    (rdir / "sim_stdout.txt").write_text(sim_stdout, encoding="utf-8")
                    (rdir / core_cfg.log_file).write_text(uart_log, encoding="utf-8")
                    (rdir / "pc_hist.txt").write_text(hist_txt, encoding="utf-8")
                    (odir / f"{tname}.dis").write_text(dis_txt, encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return _fake_run

            dis_ok = "  100080:\t00000013\taddi\tx0,x0,0\n"
            hist_ok = "# format=pc_hist_v1 unique_pcs=1 total_retired=5\n0x00100080 5\n"

            # 1) 仿真器周期超时（rc=0 但 sim_stdout 含 Simulation timeout）必须拦截
            with mock.patch.object(dp.subprocess, "run", side_effect=_make_fake_run("Simulation timeout of 1000 cycles reached\n", "", hist_ok, dis_ok)):
                st, info = dp._collect_one_test(yaml_path, base_doc, core_cfg, out_root, 30.0)
                self.assertEqual(st, "failed")
                self.assertIn("timeout", info["reason"].lower())

            # 2) 功能校验 FAIL（rc=0 但 UART 输出 RESULT: FAIL）必须拦截，且隐藏题脱敏不漏名/金丝雀
            hid_doc = dict(base_doc, name="SECRET_CANARY_BENCH", visibility="hidden")
            hid_dir = td_path / "SECRET_CANARY_BENCH"
            hid_dir.mkdir()
            hid_yaml = hid_dir / "test.yaml"
            with mock.patch.object(dp.subprocess, "run", side_effect=_make_fake_run("Executed cycles: 50\n", "RESULT: FAIL CANARY_SECRET_42\n", hist_ok, dis_ok)):
                st, info = dp._collect_one_test(hid_yaml, hid_doc, core_cfg, out_root, 30.0, include_hidden_names=False)
                self.assertEqual(st, "failed")
                self.assertEqual(info["name"], "<hidden>")
                self.assertNotIn("SECRET_CANARY_BENCH", str(info))
                self.assertNotIn("CANARY_SECRET_42", str(info))

            # 3) 空直方图（matched_retired=0）必须拦截
            with mock.patch.object(dp.subprocess, "run", side_effect=_make_fake_run("Executed cycles: 50\n", "RESULT: PASS\n", "# format=pc_hist_v1 unique_pcs=0 total_retired=0\n", dis_ok)):
                st, info = dp._collect_one_test(yaml_path, base_doc, core_cfg, out_root, 30.0)
                self.assertEqual(st, "failed")
                self.assertIn("0 matched retired", info["reason"])

            # 4) 正常 PASS + 有效直方图成功返回 ok
            with mock.patch.object(dp.subprocess, "run", side_effect=_make_fake_run("Executed cycles: 50\n", "RESULT: PASS\n", hist_ok, dis_ok)):
                st, info = dp._collect_one_test(yaml_path, base_doc, core_cfg, out_root, 30.0)
                self.assertEqual(st, "ok")
                self.assertEqual(info["matched_retired"], 5)

    def test_select_tasks_for_collect_suite_isolation(self) -> None:
        pub_tasks = [
            (REPO_ROOT / "bench" / "custom" / "m_edge" / "test.yaml", {"name": "m_edge", "suite": "custom", "isa": {"requires": ["M"]}, "board_scope": "standard"}),
            (REPO_ROOT / "bench" / "isa" / "rv32ui_add" / "test.yaml", {"name": "rv32ui_add", "suite": "isa", "isa": {"requires": []}, "board_scope": "standard"}),
        ]
        with tempfile.TemporaryDirectory(prefix="dynprof_sel_") as td:
            ed = Path(td)
            ext_tasks = [
                (ed / "hid_a" / "test.yaml", {"name": "hid_a", "suite": "bench", "isa": {"requires": []}, "board_scope": "standard"}),
                (ed / "hid_ext" / "test.yaml", {"name": "hid_ext", "suite": "bench", "isa": {"requires": []}, "board_scope": "extreme"}),
            ]
            # 1) include_tests 型组合（仅列公开程序）不隐式拉入外部隐藏性能题
            smoke_cfg = runner.SuiteConfig(
                name="smoke_mock",
                display_name="smoke",
                category="smoke",
                description="",
                yaml_path=REPO_ROOT / "platform" / "suites" / "smoke.yaml",
                include_tests=["m_edge"],
            )
            sel_smoke = dp._select_tasks_for_collect(pub_tasks, ext_tasks, smoke_cfg, [ed], runner)
            self.assertEqual([d["name"] for _, d in sel_smoke], ["m_edge"])

            # 2) full 型组合（include_suites 含 bench）自动叠加标准档隐藏题并排除 extreme
            full_cfg = runner.SuiteConfig(
                name="full_mock",
                display_name="full",
                category="full",
                description="",
                yaml_path=REPO_ROOT / "platform" / "suites" / "full.yaml",
                include_suites=["isa", "custom", "bench"],
            )
            sel_full = dp._select_tasks_for_collect(pub_tasks, ext_tasks, full_cfg, [ed], runner)
            self.assertEqual({d["name"] for _, d in sel_full}, {"m_edge", "rv32ui_add", "hid_a"})

            # 3) 仓外自定义赛道 YAML（suite_from_extra=True）精确选中对应隐藏子集
            ext_suite_cfg = runner.SuiteConfig(
                name="perf_compute_mock",
                display_name="compute",
                category="perf",
                description="",
                yaml_path=ed / "suites" / "perf_compute.yaml",
                include_tests=["hid_a"],
            )
            sel_track = dp._select_tasks_for_collect(pub_tasks, ext_tasks, ext_suite_cfg, [ed], runner)
            self.assertEqual([d["name"] for _, d in sel_track], ["hid_a"])

    def test_analyze_cli_strict_unmatched_and_missing_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dynprof_cli_") as td:
            dis_p = Path(td) / "demo.dis"
            hist_p = Path(td) / "pc_hist.txt"
            dis_p.write_text("  100080:\t00000013\taddi\tx0,x0,0\n", encoding="utf-8")
            # 包含一条未匹配 PC (0x00100090) 且 header total_retired 故意写错
            hist_p.write_text("# format=pc_hist_v1 unique_pcs=2 total_retired=99\n0x00100080 5\n0x00100090 2\n", encoding="utf-8")

            p_strict = subprocess.run(
                [sys.executable, str(PLATFORM_DIR / "dynamic_profile.py"), "analyze", "--dis", str(dis_p), "--pc-hist", str(hist_p), "--strict-unmatched"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_strict.returncode, 2)
            self.assertIn("unmatched=2", p_strict.stdout)
            self.assertIn("不一致", p_strict.stderr)

            p_missing = subprocess.run(
                [sys.executable, str(PLATFORM_DIR / "dynamic_profile.py"), "analyze", "--dis", str(Path(td) / "missing.dis"), "--pc-hist", str(hist_p)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_missing.returncode, 1)
            self.assertIn("不存在", p_missing.stderr)

    def test_report_embeds_dynamic_profile_zero_cdn_and_scrubs_hidden(self) -> None:
        """验证 与双视角隔离：contestant 默认构建期不打包内部审计数据；maintainer 嵌入并剥离隐藏单题。"""
        with tempfile.TemporaryDirectory(prefix="dynprof_html_") as td:
            td_p = Path(td)
            res_p = td_p / "results.json"
            cov_p = td_p / "coverage_matrix.json"
            dyn_p = td_p / "dynamic_profile.json"
            html_contestant = td_p / "report_contestant.html"
            html_p = td_p / "report_maintainer.html"
            html_no_dp = td_p / "report_nodp.html"

            cov_p.write_text(
                json.dumps(
                    {
                        "program_count": 1,
                        "layers": {},
                        "total": {"total_insts": 100, "rvc_insts": 20, "rv32i_hit": 10, "rv32m_hit": 1, "zicsr_hit": 0, "counts": {}},
                        "dimensions": {},
                        "programs": [{"name": "m_edge", "layer": "custom", "requires": ["I"], "dimensions": ["alu"]}],
                    }
                ),
                encoding="utf-8",
            )

            res_p.write_text(
                json.dumps(
                    {
                        "core": "picorv32",
                        "generated_at": "2026-12-25T10:00:00",
                        "counts": {"PASS": 1},
                        "results": [
                            {
                                "name": "m_edge",
                                "suite": "custom",
                                "visibility": "public",
                                "benchmark_tier": "shortened_sim",
                                "status": "PASS",
                                "cycles": 1068,
                                "instret": 112,
                                "cpi": 9.536,
                                "reason": "",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            p_pub = {
                "name": "m_edge",
                "suite": "custom",
                "visibility": "public",
                "source": "pc_hist",
                "matched_retired": 557,
                "total_retired": 557,
                "unmatched_retired": 0,
                "rvc_count": 307,
                "rvc_pct": 55.12,
                "static_total": 555,
                "static_rvc_pct": 42.0,
                "categories": {
                    "ALU": {"count": 265, "pct": 47.58},
                    "LSU": {"count": 131, "pct": 23.52},
                    "Branch": {"count": 135, "pct": 24.24},
                    "MulDiv": {"count": 24, "pct": 4.31},
                    "System": {"count": 2, "pct": 0.36},
                    "Other": {"count": 0, "pct": 0.0},
                },
                "static_categories": {
                    "ALU": {"count": 250, "pct": 45.05},
                    "LSU": {"count": 120, "pct": 21.62},
                    "Branch": {"count": 150, "pct": 27.03},
                    "MulDiv": {"count": 30, "pct": 5.41},
                    "System": {"count": 5, "pct": 0.90},
                    "Other": {"count": 0, "pct": 0.0},
                },
                "top_mnemonics": [{"mnemonic": "c.addi", "category": "ALU", "count": 90, "pct": 16.16}],
            }
            p_hid_leak = dict(p_pub, name="SECRET_HIDDEN_BENCH_XYZ", suite="bench", visibility="hidden")
            dyn_p.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "generated_at": "2026-12-25T10:00:00",
                        "core": "picorv32",
                        "source_mode": "pc_hist",
                        "benchmark_tiers_seen": ["shortened_sim"],
                        "total_programs": 2,
                        "public_count": 1,
                        "hidden_count": 1,
                        "skipped_count": 0,
                        "failed_count": 0,
                        "unmatched_total": 0,
                        "hidden_names_redacted": False,
                        "tracks": [
                            dp.aggregate_profiles([p_pub], group_key="public_l1"),
                            dp.aggregate_profiles([p_hid_leak], group_key="perf_compute"),
                        ],
                        "programs": [p_pub, p_hid_leak],
                    }
                ),
                encoding="utf-8",
            )

            # 1) 默认 contestant 视角：即使传入 coverage_path 与 dynamic_profile_path，构建期也严禁打包内部审计数据
            report.generate_report_file(
                res_p,
                html_contestant,
                coverage_path=cov_p,
                history_path=None,
                enable_history=False,
                dynamic_profile_path=dyn_p,
            )
            c_txt = html_contestant.read_text(encoding="utf-8")
            self.assertNotIn("SECRET_HIDDEN_BENCH_XYZ", c_txt)
            m_c = re.search(r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>', c_txt, re.S | re.I)
            self.assertIsNotNone(m_c)
            emb_c = json.loads(m_c.group(1).replace("<\\/", "</"))
            self.assertEqual(emb_c.get("audience"), "contestant")
            self.assertIsNone(emb_c.get("coverage"))
            self.assertIsNone(emb_c.get("dynamic_profile"))

            # 2) maintainer 维护者完整视角：嵌入 coverage 与 dynamic_profile，并强制剥离隐藏单题
            report.generate_report_file(
                res_p,
                html_p,
                coverage_path=cov_p,
                history_path=None,
                enable_history=False,
                dynamic_profile_path=dyn_p,
                audience="maintainer",
            )
            html_txt = html_p.read_text(encoding="utf-8")
            self.assertNotRegex(html_txt, re.compile(r"<(script|link)[^>]*(src|href)=[\"']https?://", re.I))
            self.assertIn("sec-dynprof", html_txt)
            self.assertIn("renderDynamicProfileSection", html_txt)
            self.assertNotIn("SECRET_HIDDEN_BENCH_XYZ", html_txt)

            m_json = re.search(r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>', html_txt, re.S | re.I)
            self.assertIsNotNone(m_json)
            embedded = json.loads(m_json.group(1).replace("<\\/", "</"))
            self.assertEqual(embedded.get("audience"), "maintainer")
            self.assertIsNotNone(embedded.get("coverage"))
            dp_emb = embedded.get("dynamic_profile")
            self.assertIsNotNone(dp_emb)
            self.assertTrue(dp_emb["hidden_names_redacted"])
            self.assertEqual([t["track"] for t in dp_emb["tracks"]], ["public_l1", "perf_compute"])
            self.assertEqual([p["name"] for p in dp_emb["programs"]], ["m_edge"])

            # 验证内联 JS 零语法错误
            node_bin = shutil.which("node") or shutil.which("node.exe")
            if node_bin:
                js_blocks = [
                    body
                    for attrs, body in re.findall(r"<script([^>]*)>(.*?)</script>", html_txt, re.S | re.I)
                    if not re.search(r'type=["\']application/json["\']', attrs, re.I)
                ]
                chk = subprocess.run(
                    [node_bin, "-e", "const fs=require('fs'),vm=require('vm');new vm.Script(fs.readFileSync(0,'utf8'));"],
                    input="\n".join(js_blocks),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(chk.returncode, 0, chk.stderr)

            # 3) maintainer 视角 + enable_dynamic_profile=False 时不嵌入动态画像
            report.generate_report_file(
                res_p,
                html_no_dp,
                coverage_path=cov_p,
                history_path=None,
                enable_history=False,
                dynamic_profile_path=dyn_p,
                enable_dynamic_profile=False,
                audience="maintainer",
            )
            m_json2 = re.search(
                r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
                html_no_dp.read_text(encoding="utf-8"),
                re.S | re.I,
            )
            self.assertIsNotNone(m_json2)
            emb2 = json.loads(m_json2.group(1).replace("<\\/", "</"))
            self.assertEqual(emb2.get("audience"), "maintainer")
            self.assertIsNotNone(emb2.get("coverage"))
            self.assertIsNone(emb2.get("dynamic_profile"))


if __name__ == "__main__":
    unittest.main()
