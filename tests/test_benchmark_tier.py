#!/usr/bin/env python3
"""tests/test_benchmark_tier.py -- 正式/缩短双轨结构化标识 (benchmark_tier) 单元测试

覆盖范围：
  1. test.schema.json 的 benchmark_tier (shortened_sim | formal_hardware) 与 tier_note 正反例校验；
  2. runner.py compute_tier_summary（纯缩短 / 纯正式 / 混合 / 性能优先）与 _deserialize_result 向后兼容；
  3. runner.py write_outputs 与 build_comparison_report 透出 tier_summary 与 fairness_contract.benchmark_tier；
  4. history.py 录入 benchmark_tier、Strict Schema 校验、跨档位 diff_snapshots 不可比警告与现有历史账本兼容性；
  5. report.py 生成离线零 CDN HTML 正确渲染双轨结构化徽章且 JS 语法零报错。
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parent.parent
PLATFORM_DIR = REPO_ROOT / "platform"
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

import history  # noqa: E402
import report  # noqa: E402
import runner  # noqa: E402


def _make_sample_test_doc(**overrides) -> dict:
    doc = {
        "schema_version": 1,
        "name": "sample_bench",
        "suite": "bench",
        "description": "sample benchmark for tier unit test",
        "isa": {"march": "rv32imc_zicsr", "mabi": "ilp32", "requires": ["I"]},
        "build": {"opt": "O2"},
        "run": {"max_cycles": 100000},
        "check": {"mode": "uart_regex", "pass_regex": "^RESULT: PASS$"},
    }
    doc.update(overrides)
    return doc


class TestBenchmarkTierW66a(unittest.TestCase):
    """验证 正式/缩短双轨结构化标识全链路。"""

    def test_test_schema_benchmark_tier_validation(self) -> None:
        schema = json.loads((PLATFORM_DIR / "schemas" / "test.schema.json").read_text(encoding="utf-8"))
        val = Draft202012Validator(schema)
        self.assertEqual(list(val.iter_errors(_make_sample_test_doc())), [])
        self.assertEqual(
            list(val.iter_errors(_make_sample_test_doc(benchmark_tier="shortened_sim", tier_note="ITERATIONS=1"))),
            [],
        )
        self.assertEqual(
            list(val.iter_errors(_make_sample_test_doc(benchmark_tier="formal_hardware", tier_note=">=10s board run"))),
            [],
        )
        # 非法枚举值必须被拦截
        errs = list(val.iter_errors(_make_sample_test_doc(benchmark_tier="invalid_tier")))
        self.assertTrue(len(errs) >= 1)

    def test_runner_tier_summary_and_backward_compat(self) -> None:
        r_short = runner.TestResult(name="cm_o2", suite="bench", rel_dir="bench/cm", status=runner.ST_PASS, cycles=1000, instret=500, cpi=2.0, benchmark_tier=runner.TIER_SHORTENED)
        r_formal = runner.TestResult(name="cm_hw", suite="bench", rel_dir="bench/cm", status=runner.ST_PASS, cycles=2000, instret=1000, cpi=2.0, benchmark_tier=runner.TIER_FORMAL)
        r_func_short = runner.TestResult(name="m_edge", suite="custom", rel_dir="bench/custom/m_edge", status=runner.ST_PASS, cycles=100, instret=50, cpi=2.0, benchmark_tier=runner.TIER_SHORTENED)

        ts_short = runner.compute_tier_summary([r_func_short, r_short])
        self.assertEqual(ts_short["effective_tier"], "shortened_sim")
        self.assertFalse(ts_short["is_mixed"])

        # 含性能基准时以性能基准档位为主判定：公开 L1 功能为 shortened_sim + 性能基准为 formal_hardware -> formal_hardware
        ts_formal = runner.compute_tier_summary([r_func_short, r_formal])
        self.assertEqual(ts_formal["effective_tier"], "formal_hardware")
        self.assertEqual(ts_formal["perf_formal_count"], 1)

        ts_mixed = runner.compute_tier_summary([r_short, r_formal])
        self.assertEqual(ts_mixed["effective_tier"], "mixed")
        self.assertTrue(ts_mixed["is_mixed"])

        # 旧 results.json 缺 benchmark_tier 字段时向后兼容默认 shortened_sim
        old_raw = {"name": "m_edge", "suite": "custom", "rel_dir": "bench/custom/m_edge", "status": "PASS"}
        deser = runner._deserialize_result(old_raw)
        self.assertEqual(deser.benchmark_tier, "shortened_sim")

    def test_runner_outputs_history_cross_tier_diff_and_html(self) -> None:
        cfg_a = runner.load_core_config("picorv32")
        cfg_b = copy.deepcopy(cfg_a)
        cfg_b.name = "ref_axi4"
        cfg_b.display_name = "Ref AXI4 Core (RV32IMC)"
        cfg_b.bus_protocol = "axi4"
        cfg_b.isa_extensions = {"I", "M", "C", "Zicsr", "Zifencei", "Zicntr"}
        cfg_b.priv_modes = ["M", "U"]
        cfg_b.instret_source = "minstret"

        res_short_a = [
            runner.TestResult(name="m_edge", suite="custom", rel_dir="bench/custom/m_edge", status=runner.ST_PASS, cycles=1000, instret=200, cpi=5.0, text_bytes=1200, benchmark_tier="shortened_sim"),
            runner.TestResult(name="coremark_o2", suite="bench", rel_dir="<hidden>/coremark_o2", status=runner.ST_PASS, cycles=1600000, instret=313000, cpi=5.112, text_bytes=10000, score="0.625", visibility="hidden", benchmark_tier="shortened_sim"),
        ]
        res_formal_a = [
            runner.TestResult(name="m_edge", suite="custom", rel_dir="bench/custom/m_edge", status=runner.ST_PASS, cycles=1000, instret=200, cpi=5.0, text_bytes=1200, benchmark_tier="shortened_sim"),
            runner.TestResult(name="coremark_o2", suite="bench", rel_dir="<hidden>/coremark_o2", status=runner.ST_PASS, cycles=160000000, instret=31300000, cpi=5.112, text_bytes=10000, score="0.625", visibility="hidden", benchmark_tier="formal_hardware"),
        ]
        res_short_b = [
            runner.TestResult(name="m_edge", suite="custom", rel_dir="bench/custom/m_edge", status=runner.ST_PASS, cycles=470, instret=200, cpi=2.35, text_bytes=900, benchmark_tier="shortened_sim"),
            runner.TestResult(name="coremark_o2", suite="bench", rel_dir="<hidden>/coremark_o2", status=runner.ST_PASS, cycles=480000, instret=313000, cpi=1.534, text_bytes=8000, score="2.083", visibility="hidden", benchmark_tier="shortened_sim"),
        ]

        with tempfile.TemporaryDirectory(prefix="w66a_test_") as td:
            root = Path(td)
            j_short = root / "single_short.json"
            m_short = root / "single_short.md"
            j_formal = root / "single_formal.json"
            runner.write_outputs(res_short_a, cfg_a, 1.0, j_short, None, m_short)
            runner.write_outputs(res_formal_a, cfg_a, 10.0, j_formal, None, None)

            d_short = json.loads(j_short.read_text(encoding="utf-8"))
            self.assertEqual(d_short["tier_summary"]["effective_tier"], "shortened_sim")
            self.assertIn("shortened_sim", m_short.read_text(encoding="utf-8"))

            # 历史账本记录两条不同档位快照并验证跨档 Diff 预警
            hist_path = root / "hist.jsonl"
            rec1, app1 = history.record_snapshot(j_short, hist_path, label="sim-run", skip_if_unchanged=False)
            rec2, app2 = history.record_snapshot(j_formal, hist_path, label="hw-run", skip_if_unchanged=False)
            self.assertTrue(app1 and app2)
            self.assertEqual(rec1["fairness"]["benchmark_tier"], "shortened_sim")
            self.assertEqual(rec2["fairness"]["benchmark_tier"], "formal_hardware")
            ok_v, _ = history.verify_history(hist_path, strict=True)
            self.assertTrue(ok_v)

            diff_doc = history.diff_snapshots(rec1, rec2)
            self.assertFalse(diff_doc["comparability"]["comparable"])
            warn_text = "\n".join(diff_doc["comparability"]["warnings"])
            self.assertIn("评测档位", warn_text)
            self.assertIn("shortened_sim", warn_text)
            self.assertIn("formal_hardware", warn_text)

            # 多核对比 JSON + 离线 HTML 零 CDN & JS 语法校验
            _, cmp_json = runner.build_comparison_report([cfg_b, cfg_a], [res_short_b, res_short_a])
            self.assertEqual(cmp_json["tier_summary"]["effective_tier"], "shortened_sim")
            self.assertEqual(cmp_json["fairness_contract"]["benchmark_tier"], "shortened_sim")
            cmp_path = root / "compare.json"
            cmp_path.write_text(json.dumps(cmp_json, ensure_ascii=False), encoding="utf-8")

            html_single = root / "single.html"
            html_cmp = root / "compare.html"
            report.generate_report_file(j_formal, html_single, enable_history=False)
            report.generate_report_file(cmp_path, html_cmp, enable_history=False)

            for hp, expected_token in ((html_single, "formal_hardware"), (html_cmp, "shortened_sim")):
                html = hp.read_text(encoding="utf-8")
                self.assertIn(expected_token, html)
                self.assertIsNone(re.search(r"<(script|link)[^>]*(src|href)=[\"']https?://", html, re.I))
                scripts = re.findall(r"<script([^>]*)>(.*?)</script>", html, re.S | re.I)
                js_code = "\n".join(body for attrs, body in scripts if "application/json" not in attrs.lower())
                node_bin = shutil.which("node") or shutil.which("node.exe")
                if node_bin:
                    chk = subprocess.run(
                        [node_bin, "-e", "const fs=require('fs'),vm=require('vm');new vm.Script(fs.readFileSync(0,'utf8'));"],
                        input=js_code,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    self.assertEqual(chk.returncode, 0, f"JS syntax error in {hp.name}: {chk.stderr}")

    def test_existing_repo_history_ledger_remains_strictly_valid(self) -> None:
        ledger = REPO_ROOT / "history" / "leaderboard_history.jsonl"
        if ledger.is_file():
            ok, checks = history.verify_history(ledger, strict=True)
            self.assertTrue(ok, f"Existing history ledger failed strict verify: {checks}")


if __name__ == "__main__":
    unittest.main()
