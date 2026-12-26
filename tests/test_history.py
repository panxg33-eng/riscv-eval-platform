#!/usr/bin/env python3
"""tests/test_history.py -- 历史版本持久化、防篡改哈希链与双版本回归 Diff 专项单元测试

覆盖契约：
  1. platform/schemas/history_snapshot.schema.json (Draft 2020-12) 正反例校验；
  2. compare 多核对比（含 公开/隐藏双维分与 RV32I/IM/IMC 分榜）及 single 单核结果摄入；
  3. 防作弊脱敏红线：严禁将隐藏用例原始失败原因/私密路径/黄金答案落盘到 JSONL、Diff 或前端负载；
  4. 防篡改追加哈希链（record_sha256 + prev_record_sha256）：改值、重签断链、删首行、换序、重 ID、坏 JSON、时间倒序检测；
  5. --skip-if-unchanged 内容指纹去重、同秒自动消歧与损坏账本拒绝追加；
  6. 趋势提取（多维度过滤）与版本选择器（latest/prev/HEAD~N/下标/ID 前缀/label/commit 前缀）；
  7. 任意双版本回归 Diff（状态回归/修复、认证降级/恢复、周期回归/提升、几何平均周期比、可比性告警、CI 退出码 2）；
  8. report.py 前端负载导出（build_history_report_payload）与全子命令 CLI 端到端闭环。
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parent.parent
PLATFORM_DIR = REPO_ROOT / "platform"
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

import history  # noqa: E402
import report  # noqa: E402
import runner  # noqa: E402

SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import build_pages_site as pages_builder  # noqa: E402


COMMIT_A = "1111111111111111111111111111111111111111"
COMMIT_B = "2222222222222222222222222222222222222222"
COMMIT_C = "3333333333333333333333333333333333333333"
RTL_HASH_A = "a" * 64
RTL_HASH_B = "b" * 64
PROV_DIGEST_A = "c" * 64


def _make_ref_core_cfg(name: str = "ibex") -> runner.CoreConfig:
    """构造不依赖已清理旧非 AXI4 核目录的合成对比基准 CoreConfig。"""
    cfg = copy.deepcopy(runner.load_core_config("picorv32"))
    cfg.name = name
    cfg.display_name = "Reference AXI4 Core (RV32IMC)"
    cfg.bus_protocol = "axi4"
    cfg.isa_extensions = {"I", "M", "C", "Zicsr", "Zifencei", "Zicntr"}
    cfg.priv_modes = ["M", "U"]
    cfg.instret_source = "minstret"
    return cfg


def _make_compare_json(
    *,
    ibex_cm_cycles: int = 1000,
    pico_cm_cycles: int = 2500,
    pico_add_status: str = runner.ST_PASS,
    pico_hid_status: str = runner.ST_PASS,
    include_hidden: bool = False,
    ibex_text: int = 10000,
    pico_text: int = 12000,
    include_extra_test: bool = False,
    upstream_pico_commit: str | None = None,
    rtl_hash_pico: str | None = None,
) -> dict[str, Any]:
    """用真实 runner.build_comparison_report 构造与平台完全同构的多核 compare JSON。"""
    cfg_a = _make_ref_core_cfg("ibex")
    cfg_b = runner.load_core_config("picorv32")
    suite_cfg = runner.load_suite_config("smoke")

    res_a = [
        runner.TestResult(
            name="rv32ui_add",
            suite="isa",
            rel_dir="bench/riscv_tests/rv32ui_add",
            status=runner.ST_PASS,
            cycles=200,
            instret=100,
            cpi=2.0,
            text_bytes=1024,
            visibility="public",
        ),
        runner.TestResult(
            name="coremark_o2",
            suite="bench",
            rel_dir="bench/coremark/coremark_o2",
            status=runner.ST_PASS,
            cycles=ibex_cm_cycles,
            instret=500,
            cpi=round(ibex_cm_cycles / 500.0, 3),
            text_bytes=ibex_text,
            score=f"{2000.0 / ibex_cm_cycles:.3f}",
            bus_wait_cycles=0,
            visibility="public",
        ),
    ]
    res_b = [
        runner.TestResult(
            name="rv32ui_add",
            suite="isa",
            rel_dir="bench/riscv_tests/rv32ui_add",
            status=pico_add_status,
            reason="" if pico_add_status == runner.ST_PASS else "RESULT: FAIL got=0x1 exp=0x2",
            cycles=400,
            instret=100,
            cpi=4.0,
            text_bytes=1200,
            visibility="public",
        ),
        runner.TestResult(
            name="coremark_o2",
            suite="bench",
            rel_dir="bench/coremark/coremark_o2",
            status=runner.ST_PASS,
            cycles=pico_cm_cycles,
            instret=500,
            cpi=round(pico_cm_cycles / 500.0, 3),
            text_bytes=pico_text,
            score=f"{2000.0 / pico_cm_cycles:.3f}",
            bus_wait_cycles=120,
            visibility="public",
        ),
    ]
    if include_extra_test:
        res_a.append(
            runner.TestResult(
                name="crc32",
                suite="bench",
                rel_dir="bench/embench_iot/crc32",
                status=runner.ST_PASS,
                cycles=5000,
                instret=3000,
                cpi=1.667,
                text_bytes=2048,
                visibility="public",
            )
        )
        res_b.append(
            runner.TestResult(
                name="crc32",
                suite="bench",
                rel_dir="bench/embench_iot/crc32",
                status=runner.ST_PASS,
                cycles=10000,
                instret=3000,
                cpi=3.333,
                text_bytes=2400,
                visibility="public",
            )
        )
    if include_hidden:
        res_a.extend([
            runner.TestResult(
                name="hid_func_1",
                suite="custom",
                rel_dir="<hidden>/hid_func_1",
                status=runner.ST_PASS,
                cycles=300,
                instret=150,
                cpi=2.0,
                visibility="hidden",
            ),
            runner.TestResult(
                name="hid_perf_1",
                suite="bench",
                rel_dir="<hidden>/hid_perf_1",
                status=runner.ST_PASS,
                cycles=2000,
                instret=1000,
                cpi=2.0,
                text_bytes=4096,
                visibility="hidden",
            ),
        ])
        res_b.extend([
            runner.TestResult(
                name="hid_func_1",
                suite="custom",
                rel_dir="/private/secret_repo/hid_func_1",
                status=pico_hid_status,
                reason="SECRET_GOLDEN_DEADBEEF exp=0xcafebabe" if pico_hid_status != runner.ST_PASS else "",
                cycles=360,
                instret=150,
                cpi=2.4,
                visibility="hidden",
            ),
            runner.TestResult(
                name="hid_perf_1",
                suite="bench",
                rel_dir="<hidden>/hid_perf_1",
                status=runner.ST_PASS,
                cycles=4000,
                instret=1000,
                cpi=4.0,
                text_bytes=4096,
                visibility="hidden",
            ),
        ])

    _, cmp_json = runner.build_comparison_report([cfg_a, cfg_b], [res_a, res_b], suite_cfg=suite_cfg)
    if upstream_pico_commit or rtl_hash_pico:
        cmp_json["core_profiles"]["picorv32"]["provenance_attestation"] = {
            "pinned_commit": upstream_pico_commit or "ef203c2b0a3fb793280f5114941416c425c5b461",
            "rtl_tree_sha256": rtl_hash_pico or RTL_HASH_A,
            "attestation_status": "verified_ci",
            "provenance_digest_sha256": PROV_DIGEST_A,
        }
    return cmp_json


def _make_single_json(
    *,
    core: str = "picorv32",
    cm_cycles: int = 1600000,
    cm_score: str = "0.625",
    m_edge_status: str = runner.ST_PASS,
    include_hidden_leak: bool = False,
) -> dict[str, Any]:
    results = [
        {
            "name": "m_edge",
            "suite": "custom",
            "rel_dir": "bench/custom/m_edge",
            "status": m_edge_status,
            "reason": "" if m_edge_status == runner.ST_PASS else "RESULT: FAIL",
            "cycles": 1000,
            "instret": 250,
            "cpi": 4.0,
            "text_bytes": 2048,
            "score": None,
            "bus_wait_cycles": 0,
            "visibility": "public",
        },
        {
            "name": "coremark_o2",
            "suite": "bench",
            "rel_dir": "bench/coremark/coremark_o2",
            "status": runner.ST_PASS,
            "reason": "",
            "cycles": cm_cycles,
            "instret": 313798,
            "cpi": round(cm_cycles / 313798.0, 3),
            "text_bytes": 11000,
            "score": cm_score,
            "bus_wait_cycles": 1200,
            "visibility": "public",
        },
    ]
    if include_hidden_leak:
        results.append({
            "name": "hid_secret_case",
            "suite": "custom",
            "rel_dir": "/opt/private_hidden_suite/hid_secret_case",
            "status": runner.ST_FAIL_WRONG,
            "reason": "mem mismatch @0x0018000c got=0x11 exp=0xDEADBEEF /opt/private_hidden_suite/golden.dat",
            "cycles": 777,
            "instret": 200,
            "cpi": 3.885,
            "text_bytes": 900,
            "score": None,
            "bus_wait_cycles": 0,
            "visibility": "hidden",
            "extra_secret_blob": "TOP_SECRET_DO_NOT_PERSIST",
        })

    n_fail = sum(1 for r in results if r["status"] in history.FAIL_STATES)
    n_pass = sum(1 for r in results if r["status"] == runner.ST_PASS)
    return {
        "generated_at": "2026-12-24T20:00:00",
        "core": core,
        "display_name": "YosysHQ PicoRV32 (RV32IMC)",
        "architecture": "multi-cycle FSM (picorv32_axi -> unified AXI4 base)",
        "xlen": 32,
        "core_isa": ["C", "I", "M", "Zicntr"],
        "isa_base": "RV32IMC",
        "isa_profile": "RV32IMC",
        "isa_track": "RV32IMC",
        "isa_probe": {"status": "VERIFIED"},
        "suite_profile": {
            "name": "smoke",
            "display_name": "快速冒烟组合",
            "category": "smoke",
            "selected_count": len(results),
        },
        "certification": {
            "status": "DISQUALIFIED" if n_fail > 0 else "CERTIFIED",
            "eligible_for_rank": n_fail == 0,
            "func_compat_rate_pct": 100.0 if n_fail == 0 else 0.0,
            "gate_blocked": False,
        },
        "counts": {"PASS": n_pass, "FAIL_WRONG_RESULT": n_fail},
        "results": results,
    }


class TestHistorySchema(unittest.TestCase):
    def setUp(self) -> None:
        self.schema = json.loads(history.HISTORY_SCHEMA_PATH.read_text(encoding="utf-8"))
        self.validator = Draft202012Validator(self.schema)

    def test_compare_and_single_snapshots_conform_to_schema(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_schema_") as tmp:
            tdir = Path(tmp)
            cmp_path = tdir / "compare.json"
            cmp_path.write_text(
                json.dumps(_make_compare_json(include_hidden=True, upstream_pico_commit=COMMIT_A, rtl_hash_pico=RTL_HASH_A)),
                encoding="utf-8",
            )
            cmp_rec = history.build_snapshot_record(
                cmp_path,
                recorded_at="2026-12-24T12:00:00Z",
                commit_override=COMMIT_A,
                branch_override="main",
                label="v0.2.0",
                require_jsonschema=True,
            )
            self.assertEqual(list(self.validator.iter_errors(cmp_rec)), [])
            self.assertEqual(cmp_rec["mode"], "compare")
            self.assertEqual(cmp_rec["board"], "standard")
            self.assertIn("RV32IMC", cmp_rec["sub_boards"])
            self.assertTrue(cmp_rec["fairness"]["has_hidden"])

            single_path = tdir / "results.json"
            single_path.write_text(json.dumps(_make_single_json()), encoding="utf-8")
            single_rec = history.build_snapshot_record(
                single_path,
                prev_record_sha256=cmp_rec["record_sha256"],
                recorded_at="2026-12-24T12:05:00Z",
                commit_override=COMMIT_B,
                require_jsonschema=True,
            )
            self.assertEqual(list(self.validator.iter_errors(single_rec)), [])
            self.assertEqual(single_rec["mode"], "single")
            self.assertEqual(single_rec["board"], "single")
            self.assertEqual(single_rec["cores"][0]["bus_protocol"], "axi4_lite")
            self.assertEqual(single_rec["cores"][0]["standard_isa_class"], "RV32IMC")
            self.assertEqual(single_rec["cores"][0]["coremark_o2"], 0.625)

    def test_schema_rejects_invalid_and_forbidden_fields(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_schema_neg_") as tmp:
            p = Path(tmp) / "results.json"
            p.write_text(json.dumps(_make_single_json()), encoding="utf-8")
            valid_rec = history.build_snapshot_record(p, recorded_at="2026-12-24T12:00:00Z", commit_override=COMMIT_A)

            # 1) 缺少 record_sha256
            bad1 = copy.deepcopy(valid_rec)
            del bad1["record_sha256"]
            self.assertTrue(len(history.validate_snapshot_doc(bad1, require_jsonschema=True)) > 0)

            # 2) tests 条目中出现禁止落盘的 reason 字段（防 泄密）
            bad2 = copy.deepcopy(valid_rec)
            bad2["tests"]["picorv32"]["m_edge"]["reason"] = "leaked golden"
            self.assertTrue(len(history.validate_snapshot_doc(bad2, require_jsonschema=True)) > 0)

            # 3) 非法状态枚举
            bad3 = copy.deepcopy(valid_rec)
            bad3["tests"]["picorv32"]["m_edge"]["status"] = "UNKNOWN_STATUS"
            self.assertTrue(len(history.validate_snapshot_doc(bad3, require_jsonschema=True)) > 0)

            # 4) 非法 board 与非 UTC Z 时间格式
            bad4 = copy.deepcopy(valid_rec)
            bad4["recorded_at"] = "2026-12-24 12:00:00"
            self.assertTrue(len(history.validate_snapshot_doc(bad4, require_jsonschema=True)) > 0)

    def test_ingest_real_ci_artifact_results_json_if_present(self) -> None:
        ci_results = sorted((REPO_ROOT / "build" / "selfcheck").glob("*/artifacts/results.json"))
        if not ci_results:
            self.skipTest("no local selfcheck results.json artifact found")
        latest_real = ci_results[-1]
        rec = history.build_snapshot_record(
            latest_real,
            recorded_at="2026-12-24T12:30:00Z",
            provenance_dir=latest_real.parent,
            require_jsonschema=True,
        )
        self.assertEqual(history.validate_snapshot_doc(rec, require_jsonschema=True), [])
        self.assertEqual(rec["cores"][0]["core"], "picorv32")
        self.assertGreater(rec["cores"][0]["counts"]["total"], 0)
        # 若同目录存在 provenance.json，应自动绑定 rtl_tree_sha256
        if (latest_real.parent / "provenance.json").is_file():
            self.assertIsNotNone(rec["cores"][0]["provenance"]["rtl_tree_sha256"])


class TestHistoryAntiCheatRedaction(unittest.TestCase):
    def test_hidden_secrets_never_enter_jsonl_diff_or_payload(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_redact_secret_dir_") as tmp:
            tdir = Path(tmp)
            hist_path = tdir / "leaderboard_history.jsonl"

            # 1) 单核输入：包含未脱敏隐藏失败原因、宿主机私密路径与额外私密字段
            s1 = tdir / "single_hidden.json"
            s1.write_text(json.dumps(_make_single_json(include_hidden_leak=True)), encoding="utf-8")
            rec1, app1 = history.record_snapshot(
                s1,
                hist_path,
                recorded_at="2026-12-24T10:00:00Z",
                commit_override=COMMIT_A,
                require_jsonschema=True,
            )
            self.assertTrue(app1)
            # 仓外输入路径仅存 basename，不得泄漏 history_ut_redact_secret_dir_
            self.assertEqual(rec1["source_file"], "single_hidden.json")

            # 2) 多核对比输入：包含隐藏测试失败及双维公开/隐藏分
            c1 = tdir / "cmp_pass.json"
            c1.write_text(json.dumps(_make_compare_json(include_hidden=True, pico_hid_status=runner.ST_PASS)), encoding="utf-8")
            c2 = tdir / "cmp_fail.json"
            c2.write_text(json.dumps(_make_compare_json(include_hidden=True, pico_hid_status=runner.ST_FAIL_WRONG)), encoding="utf-8")

            rec2, _ = history.record_snapshot(c1, hist_path, recorded_at="2026-12-24T11:00:00Z", commit_override=COMMIT_B, require_jsonschema=True)
            rec3, _ = history.record_snapshot(c2, hist_path, recorded_at="2026-12-24T12:00:00Z", commit_override=COMMIT_C, require_jsonschema=True)

            ok, _ = history.verify_history(hist_path, strict=True)
            self.assertTrue(ok)

            # 检查双维公开/隐藏分已保留
            pico_r3 = next(c for c in rec3["cores"] if c["core"] == "picorv32")
            self.assertTrue(pico_r3["visibility"]["has_hidden"])
            self.assertIsNotNone(pico_r3["visibility"]["public_score"])
            self.assertIsNotNone(pico_r3["visibility"]["hidden_score"])
            self.assertEqual(pico_r3["visibility"]["hidden_compliance_score"], 0.0)

            diff_doc = history.diff_snapshots(rec2, rec3)
            diff_md = history.render_diff_markdown(diff_doc)
            payload = history.build_history_report_payload(hist_path)
            assert payload is not None

            # 确认隐藏测试状态回归被捕获（严格盲测匿名化为 hidden_func_01，不泄漏真实题名与原因/期望值）
            pico_regs = diff_doc["test_diffs_by_core"]["picorv32"]["status_regressions"]
            self.assertEqual(len(pico_regs), 1)
            self.assertEqual(pico_regs[0]["test"], "hidden_func_01")
            self.assertEqual(pico_regs[0]["visibility"], "hidden")
            self.assertIn("`hidden_func_01` 🔒", diff_md)

            # 全量产物零敏感泄漏核验（含真实隐藏题名）
            all_serialized = "\n".join([
                hist_path.read_text(encoding="utf-8"),
                json.dumps(diff_doc, ensure_ascii=False),
                diff_md,
                json.dumps(payload, ensure_ascii=False),
            ])
            for forbidden in (
                "SECRET_GOLDEN_DEADBEEF",
                "0xcafebabe",
                "0xDEADBEEF",
                "private_hidden_suite",
                "private/secret_repo",
                "golden.dat",
                "TOP_SECRET_DO_NOT_PERSIST",
                "history_ut_redact_secret_dir_",
                "hid_func_1",
                "hid_perf_1",
            ):
                self.assertNotIn(forbidden, all_serialized)


class TestHistoryHashChainAndVerify(unittest.TestCase):
    def _build_three_snapshot_ledger(self, tdir: Path) -> tuple[Path, list[dict[str, Any]]]:
        hist = tdir / "leaderboard_history.jsonl"
        specs = [
            ("v1", "2026-12-24T10:00:00Z", COMMIT_A, 2500),
            ("v2", "2026-12-24T11:00:00Z", COMMIT_B, 2200),
            ("v3", "2026-12-24T12:00:00Z", COMMIT_C, 2000),
        ]
        recs: list[dict[str, Any]] = []
        for lbl, ts, sha, pico_cyc in specs:
            inp = tdir / f"{lbl}.json"
            inp.write_text(json.dumps(_make_compare_json(pico_cm_cycles=pico_cyc)), encoding="utf-8")
            rec, appended = history.record_snapshot(
                inp,
                hist,
                recorded_at=ts,
                commit_override=sha,
                label=lbl,
                require_jsonschema=True,
            )
            self.assertTrue(appended)
            recs.append(rec)
        return hist, recs

    def test_valid_chain_and_all_tamper_vectors_caught(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_chain_") as tmp:
            tdir = Path(tmp)
            hist, recs = self._build_three_snapshot_ledger(tdir)

            self.assertIsNone(recs[0]["prev_record_sha256"])
            self.assertEqual(recs[1]["prev_record_sha256"], recs[0]["record_sha256"])
            self.assertEqual(recs[2]["prev_record_sha256"], recs[1]["record_sha256"])

            ok, checks = history.verify_history(hist, strict=True)
            self.assertTrue(ok, checks)

            orig_lines = hist.read_text(encoding="utf-8").splitlines()

            # 1) 篡改第 2 行指标不重签 -> record_self_digest 拦截
            tampered1 = tdir / "t1.jsonl"
            r2 = json.loads(orig_lines[1])
            r2["cores"][0]["composite_score"] = 999.9
            tampered1.write_text("\n".join([orig_lines[0], history.canonical_json_line(r2), orig_lines[2]]) + "\n", encoding="utf-8")
            ok1, c1 = history.verify_history(tampered1, strict=True)
            self.assertFalse(ok1)
            self.assertEqual({x["check"]: x["status"] for x in c1}["record_self_digest"], "FAIL")

            # 2) 篡改第 2 行并重新计算第 2 行 record_sha256，但不改第 3 行 -> hash_chain_continuity 拦截
            tampered2 = tdir / "t2.jsonl"
            r2["record_sha256"] = history.compute_record_sha256(r2)
            tampered2.write_text("\n".join([orig_lines[0], history.canonical_json_line(r2), orig_lines[2]]) + "\n", encoding="utf-8")
            ok2, c2 = history.verify_history(tampered2, strict=True)
            self.assertFalse(ok2)
            c2_map = {x["check"]: x["status"] for x in c2}
            self.assertEqual(c2_map["record_self_digest"], "PASS")
            self.assertEqual(c2_map["hash_chain_continuity"], "FAIL")

            # 3) 删除创世首行 -> hash_chain_continuity 拦截
            tampered3 = tdir / "t3.jsonl"
            tampered3.write_text("\n".join(orig_lines[1:]) + "\n", encoding="utf-8")
            ok3, c3 = history.verify_history(tampered3, strict=True)
            self.assertFalse(ok3)
            self.assertEqual({x["check"]: x["status"] for x in c3}["hash_chain_continuity"], "FAIL")

            # 4) 交换第 2 与第 3 行 -> hash_chain_continuity 拦截
            tampered4 = tdir / "t4.jsonl"
            tampered4.write_text("\n".join([orig_lines[0], orig_lines[2], orig_lines[1]]) + "\n", encoding="utf-8")
            ok4, _ = history.verify_history(tampered4, strict=True)
            self.assertFalse(ok4)

            # 5) 损坏 JSON 语法 -> jsonl_parse 拦截
            tampered5 = tdir / "t5.jsonl"
            tampered5.write_text(orig_lines[0] + "\n{broken json\n", encoding="utf-8")
            ok5, c5 = history.verify_history(tampered5, strict=True)
            self.assertFalse(ok5)
            self.assertEqual({x["check"]: x["status"] for x in c5}["jsonl_parse"], "FAIL")

            # 6) 拒绝向已篡改账本继续追加写入
            inp_new = tdir / "new.json"
            inp_new.write_text(json.dumps(_make_compare_json()), encoding="utf-8")
            with self.assertRaises(ValueError):
                history.record_snapshot(inp_new, tampered1, recorded_at="2026-12-24T13:00:00Z", commit_override=COMMIT_C)

    def test_dedup_skip_if_unchanged_and_timestamp_strictness(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_dedup_") as tmp:
            tdir = Path(tmp)
            hist = tdir / "leaderboard_history.jsonl"
            inp = tdir / "cmp.json"
            inp.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2500)), encoding="utf-8")

            r1, app1 = history.record_snapshot(inp, hist, recorded_at="2026-12-24T12:00:00Z", commit_override=COMMIT_A)
            self.assertTrue(app1)
            before_bytes = hist.read_bytes()

            # 相同内容 + --skip-if-unchanged -> 跳过且账本字节不变
            r2, app2 = history.record_snapshot(
                inp,
                hist,
                recorded_at="2026-12-24T12:01:00Z",
                commit_override=COMMIT_A,
                skip_if_unchanged=True,
            )
            self.assertFalse(app2)
            self.assertEqual(r2["snapshot_id"], r1["snapshot_id"])
            self.assertEqual(hist.read_bytes(), before_bytes)

            # 同秒强制再记（不启用 skip_if_unchanged）-> 自动消歧生成 _2 后缀
            r3, app3 = history.record_snapshot(inp, hist, recorded_at="2026-12-24T12:00:00Z", commit_override=COMMIT_A)
            self.assertTrue(app3)
            self.assertTrue(r3["snapshot_id"].endswith("_2"))

            # 显式重复 snapshot_id 报错拦截
            with self.assertRaises(ValueError):
                history.record_snapshot(inp, hist, snapshot_id=r1["snapshot_id"], recorded_at="2026-12-24T12:05:00Z", commit_override=COMMIT_A)

            # 时间戳倒序：非 strict 仅 WARN 通过，strict 判 FAIL
            r4, app4 = history.record_snapshot(inp, hist, recorded_at="2026-12-24T09:00:00Z", commit_override=COMMIT_B)
            self.assertTrue(app4)
            self.assertEqual(r4["prev_record_sha256"], r3["record_sha256"])
            ok_loose, c_loose = history.verify_history(hist, strict=False)
            self.assertTrue(ok_loose)
            self.assertEqual({x["check"]: x["status"] for x in c_loose}["timestamp_monotonicity"], "WARN")
            ok_strict, c_strict = history.verify_history(hist, strict=True)
            self.assertFalse(ok_strict)
            self.assertEqual({x["check"]: x["status"] for x in c_strict}["timestamp_monotonicity"], "FAIL")


class TestHistoryTrendsAndSelectors(unittest.TestCase):
    def test_trend_extraction_and_selector_resolution(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_trend_") as tmp:
            tdir = Path(tmp)
            hist = tdir / "leaderboard_history.jsonl"

            p1 = tdir / "s1.json"
            p2 = tdir / "s2.json"
            p3 = tdir / "s3.json"
            p1.write_text(json.dumps(_make_compare_json(pico_cm_cycles=3000)), encoding="utf-8")
            p2.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2500, pico_add_status=runner.ST_FAIL_WRONG)), encoding="utf-8")
            p3.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2000)), encoding="utf-8")

            r1, _ = history.record_snapshot(p1, hist, recorded_at="2026-12-24T10:00:00Z", commit_override=COMMIT_A, label="m1")
            r2, _ = history.record_snapshot(p2, hist, recorded_at="2026-12-24T11:00:00Z", commit_override=COMMIT_B, label="m2")
            r3, _ = history.record_snapshot(p3, hist, recorded_at="2026-12-24T12:00:00Z", commit_override=COMMIT_C, label="m3")

            recs = history.load_history(hist)
            self.assertEqual(history.resolve_snapshot(recs, "latest")["snapshot_id"], r3["snapshot_id"])
            self.assertEqual(history.resolve_snapshot(recs, "prev")["snapshot_id"], r2["snapshot_id"])
            self.assertEqual(history.resolve_snapshot(recs, "HEAD~2")["snapshot_id"], r1["snapshot_id"])
            self.assertEqual(history.resolve_snapshot(recs, "0")["snapshot_id"], r1["snapshot_id"])
            self.assertEqual(history.resolve_snapshot(recs, "-2")["snapshot_id"], r2["snapshot_id"])
            self.assertEqual(history.resolve_snapshot(recs, "m2")["snapshot_id"], r2["snapshot_id"])
            self.assertEqual(history.resolve_snapshot(recs, r1["snapshot_id"][:26])["snapshot_id"], r1["snapshot_id"])
            self.assertEqual(history.resolve_snapshot(recs, COMMIT_C[:8])["snapshot_id"], r3["snapshot_id"])

            with self.assertRaises(ValueError):
                history.resolve_snapshot(recs, "snap_")  # 歧义前缀
            with self.assertRaises(ValueError):
                history.resolve_snapshot(recs, "HEAD~9")  # 越界

            # 趋势提取 + certified_only 过滤（picorv32 在 r2 为 DISQUALIFIED，应仅剩 2 点）
            tr_all = history.extract_trends(recs, core_filter=["picorv32"])
            self.assertEqual(len(tr_all["series_by_core"]["picorv32"]), 3)
            self.assertGreater(tr_all["summary_by_core"]["picorv32"]["metrics"]["perf_score"]["delta"], 0)

            tr_cert = history.extract_trends(recs, core_filter=["picorv32"], certified_only=True)
            self.assertEqual(len(tr_cert["series_by_core"]["picorv32"]), 2)
            md = history.render_trend_markdown(tr_all, metric="coremark_o2")
            self.assertIn("picorv32", md)
            self.assertIn("coremark_o2", md)


class TestHistoryRegressionDiff(unittest.TestCase):
    def test_regression_fix_perf_threshold_mixed_and_comparability(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_diff_") as tmp:
            tdir = Path(tmp)
            f1 = tdir / "v1.json"
            f2 = tdir / "v2.json"
            f3 = tdir / "v3.json"
            f4 = tdir / "v4.json"

            # v1: 双核全绿，picorv32 coremark_o2 = 2500
            f1.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2500, upstream_pico_commit=COMMIT_A, rtl_hash_pico=RTL_HASH_A)), encoding="utf-8")
            # v2: picorv32 rv32ui_add 回归 FAIL + coremark_o2 变慢 +12% (2800) + RTL 变更
            f2.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2800, pico_add_status=runner.ST_FAIL_WRONG, pico_text=13200, upstream_pico_commit=COMMIT_B, rtl_hash_pico=RTL_HASH_B)), encoding="utf-8")
            # v3: picorv32 修复 rv32ui_add + coremark_o2 优化至 2000 (-20% vs v1) + 新增 crc32
            f3.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2000, include_extra_test=True, upstream_pico_commit=COMMIT_B, rtl_hash_pico=RTL_HASH_B)), encoding="utf-8")
            # v4: 仅微小噪声 (+0.4%: 2510 vs 2500)，低于默认 2.0% 阈值
            f4.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2510, upstream_pico_commit=COMMIT_A, rtl_hash_pico=RTL_HASH_A)), encoding="utf-8")

            r1 = history.build_snapshot_record(f1, recorded_at="2026-12-24T10:00:00Z", commit_override=COMMIT_A, label="v1")
            r2 = history.build_snapshot_record(f2, recorded_at="2026-12-24T11:00:00Z", commit_override=COMMIT_B, label="v2")
            r3 = history.build_snapshot_record(f3, recorded_at="2026-12-24T12:00:00Z", commit_override=COMMIT_C, label="v3")
            r4 = history.build_snapshot_record(f4, recorded_at="2026-12-24T13:00:00Z", commit_override=COMMIT_A, label="v4")

            # v1 -> v2: 状态回归 + 认证降级 + 性能回归 + RTL 变更 + 代码体积变化
            d12 = history.diff_snapshots(r1, r2, cycle_threshold_pct=2.0)
            self.assertEqual(d12["verdict"], "REGRESSION")
            self.assertEqual(d12["totals"]["status_regressions"], 1)
            self.assertEqual(d12["totals"]["cert_regressions"], 1)
            self.assertEqual(d12["totals"]["perf_regressions"], 1)
            pico_cd = next(c for c in d12["core_diffs"] if c["core"] == "picorv32")
            self.assertTrue(pico_cd["certification_regressed"])
            self.assertTrue(pico_cd["upstream_commit_changed"])
            self.assertTrue(pico_cd["rtl_tree_changed"])
            self.assertEqual(d12["test_diffs_by_core"]["picorv32"]["perf_regressions"][0]["cycle_pct"], 12.0)
            self.assertEqual(len(d12["test_diffs_by_core"]["picorv32"]["code_size_changes"]), 1)
            md12 = history.render_diff_markdown(d12)
            self.assertIn("REGRESSION", md12)
            self.assertIn("rv32ui_add", md12)
            self.assertIn("+12.00%", md12)

            # v2 -> v3: 状态修复 + 认证恢复 + 性能大涨 + 新增测试 crc32
            d23 = history.diff_snapshots(r2, r3, cycle_threshold_pct=2.0)
            self.assertEqual(d23["verdict"], "IMPROVED")
            self.assertEqual(d23["totals"]["status_fixes"], 1)
            self.assertEqual(d23["totals"]["cert_recoveries"], 1)
            self.assertEqual(d23["totals"]["perf_improvements"], 1)
            self.assertEqual(d23["totals"]["added_tests"], 2)  # ibex + picorv32 各增 crc32
            self.assertLess(d23["test_diffs_by_core"]["picorv32"]["summary"]["geomean_cycle_ratio_target_over_base"], 1.0)

            # v1 -> v4: 0.4% 微小波动低于 2.0% 阈值 -> UNCHANGED
            d14 = history.diff_snapshots(r1, r4, cycle_threshold_pct=2.0)
            self.assertEqual(d14["verdict"], "UNCHANGED")
            self.assertEqual(d14["totals"]["perf_regressions"], 0)

            # 混合变化：ibex 变慢 +10% 同时 picorv32 变快 -20% -> 默认 MIXED；设置 perf_fail_threshold_pct=5.0 -> REGRESSION
            f_mix = tdir / "mix.json"
            f_mix.write_text(json.dumps(_make_compare_json(ibex_cm_cycles=1100, pico_cm_cycles=2000)), encoding="utf-8")
            r_mix = history.build_snapshot_record(f_mix, recorded_at="2026-12-24T14:00:00Z", commit_override=COMMIT_C)
            d_mix = history.diff_snapshots(r1, r_mix, cycle_threshold_pct=2.0)
            self.assertEqual(d_mix["verdict"], "MIXED")
            d_mix_strict = history.diff_snapshots(r1, r_mix, cycle_threshold_pct=2.0, perf_fail_threshold_pct=5.0)
            self.assertEqual(d_mix_strict["verdict"], "REGRESSION")

            # 跨模式不可比告警（compare vs single）
            f_single = tdir / "single.json"
            f_single.write_text(json.dumps(_make_single_json()), encoding="utf-8")
            r_single = history.build_snapshot_record(f_single, recorded_at="2026-12-24T15:00:00Z", commit_override=COMMIT_C)
            d_incomp = history.diff_snapshots(r1, r_single)
            self.assertFalse(d_incomp["comparability"]["comparable"])
            self.assertTrue(len(d_incomp["comparability"]["warnings"]) >= 2)


class TestHistoryPayloadAndCLI(unittest.TestCase):
    def test_frontend_payload_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_cli_") as tmp:
            tdir = Path(tmp)
            hist = tdir / "history" / "leaderboard_history.jsonl"
            f1 = tdir / "c1.json"
            f2 = tdir / "c2.json"
            f3 = tdir / "c3.json"
            f1.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2500)), encoding="utf-8")
            f2.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2000)), encoding="utf-8")
            f3.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2000, pico_add_status=runner.ST_FAIL_WRONG)), encoding="utf-8")

            def _run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(PLATFORM_DIR / "history.py"), *cli_args],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )

            # 1) record v1 / v2 / duplicate skip / v3
            p = _run_cli("record", str(f1), "--history", str(hist), "--timestamp", "2026-12-24T10:00:00Z", "--commit", COMMIT_A, "--label", "r1", "--strict-schema")
            self.assertEqual(p.returncode, 0, p.stderr)

            p = _run_cli("record", str(f2), "--history", str(hist), "--timestamp", "2026-12-24T11:00:00Z", "--commit", COMMIT_B, "--label", "r2", "--strict-schema")
            self.assertEqual(p.returncode, 0, p.stderr)

            p_dup = _run_cli("record", str(f2), "--history", str(hist), "--timestamp", "2026-12-24T11:05:00Z", "--commit", COMMIT_B, "--skip-if-unchanged", "--json")
            self.assertEqual(p_dup.returncode, 0, p_dup.stderr)
            self.assertFalse(json.loads(p_dup.stdout)["appended"])

            p = _run_cli("record", str(f3), "--history", str(hist), "--timestamp", "2026-12-24T12:00:00Z", "--commit", COMMIT_C, "--label", "r3", "--strict-schema")
            self.assertEqual(p.returncode, 0, p.stderr)

            # 2) verify --strict --json
            pv = _run_cli("verify", "--history", str(hist), "--strict", "--json")
            self.assertEqual(pv.returncode, 0, pv.stdout + pv.stderr)
            self.assertTrue(json.loads(pv.stdout)["ok"])

            # 3) list --markdown & trend --json
            pl = _run_cli("list", "--history", str(hist), "--markdown")
            self.assertEqual(pl.returncode, 0)
            self.assertIn("r1", pl.stdout)
            self.assertIn("r3", pl.stdout)

            pt = _run_cli("trend", "--history", str(hist), "--core", "picorv32", "--metric", "perf_score", "--json")
            self.assertEqual(pt.returncode, 0)
            self.assertEqual(len(json.loads(pt.stdout)["series_by_core"]["picorv32"]), 3)

            # 4) diff r1 -> r2 (IMPROVED, --fail-on-regression -> rc=0)
            pd_ok = _run_cli("diff", "r1", "r2", "--history", str(hist), "--fail-on-regression", "--json")
            self.assertEqual(pd_ok.returncode, 0, pd_ok.stderr)
            self.assertEqual(json.loads(pd_ok.stdout)["verdict"], "IMPROVED")

            # 5) diff prev -> latest (r2 -> r3 REGRESSION, --fail-on-regression -> rc=2)
            pd_reg = _run_cli("diff", "prev", "latest", "--history", str(hist), "--fail-on-regression", "--markdown")
            self.assertEqual(pd_reg.returncode, 2, pd_reg.stderr)
            self.assertIn("REGRESSION", pd_reg.stdout)

            # 6) export-payload --max-snapshots 2
            payload_out = tdir / "history_payload.json"
            pe = _run_cli("export-payload", "--history", str(hist), "--max-snapshots", "2", "--out", str(payload_out))
            self.assertEqual(pe.returncode, 0, pe.stderr)
            pl_doc = json.loads(payload_out.read_text(encoding="utf-8"))
            self.assertEqual(pl_doc["total_records_in_file"], 3)
            self.assertEqual(pl_doc["included_records"], 2)
            self.assertTrue(pl_doc["truncated"])
            self.assertTrue(pl_doc["chain_integrity"]["valid"])
            self.assertEqual(pl_doc["latest_diff"]["verdict"], "REGRESSION")
            self.assertIn("tests", pl_doc["snapshots"][-1])

            # 7) build_history_report_payload(include_tests=False)
            compact = history.build_history_report_payload(hist, include_tests=False)
            assert compact is not None
            self.assertNotIn("tests", compact["snapshots"][0])
            self.assertEqual(len(compact["available_metrics"]), len(history.TREND_METRICS))

    def test_report_history_tab_from_history_and_pages_site_builder(self) -> None:
        with tempfile.TemporaryDirectory(prefix="history_ut_pages_ut_") as tmp:
            tdir = Path(tmp)
            hist = tdir / "leaderboard_history.jsonl"
            c1 = tdir / "c1.json"
            c2 = tdir / "c2.json"
            c1.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2600, include_hidden=True, pico_hid_status=runner.ST_PASS)), encoding="utf-8")
            c2.write_text(json.dumps(_make_compare_json(pico_cm_cycles=2100, include_hidden=True, pico_hid_status=runner.ST_FAIL_WRONG)), encoding="utf-8")

            history.record_snapshot(c1, hist, recorded_at="2026-12-24T10:00:00Z", commit_override=COMMIT_A, label="v1-base", require_jsonschema=True)
            history.record_snapshot(c2, hist, recorded_at="2026-12-24T12:00:00Z", commit_override=COMMIT_B, label="v2-cand", require_jsonschema=True)

            # 1) 正常 compare 报告自动嵌入「历史演进」页签（零 CDN + JS 语法校验通过 + 零隐藏泄密）
            rep_html = tdir / "report.html"
            report.generate_report_file(c2, rep_html, history_path=hist, enable_history=True)
            pages_builder.verify_static_html(rep_html, check_node_js=True)
            rep_text = rep_html.read_text(encoding="utf-8")
            self.assertIn("sec-history", rep_text)
            self.assertIn("renderHistorySection", rep_text)
            self.assertNotIn("SECRET_GOLDEN_DEADBEEF", rep_text)
            self.assertNotIn("0xcafebabe", rep_text)

            # 2) --no-history 不嵌入 history 负载
            rep_no_hist = tdir / "report_no_hist.html"
            report.generate_report_file(c2, rep_no_hist, history_path=hist, enable_history=False)
            self.assertIn('"history": null', rep_no_hist.read_text(encoding="utf-8"))

            # 3) scripts/build_pages_site.py 从 JSONL 独立构建零 CDN GitHub Pages 静态站点
            site_dir = tdir / "site"
            info = pages_builder.build_pages_site(
                history_path=hist,
                out_dir=site_dir,
                prefer_compare=True,
                strict_verify=True,
            )
            self.assertTrue((site_dir / "index.html").is_file())
            self.assertTrue((site_dir / "leaderboard_history.jsonl").is_file())
            self.assertTrue((site_dir / "history_payload.json").is_file())
            self.assertTrue((site_dir / ".nojekyll").is_file())
            self.assertEqual(info["snapshot_count"], 2)
            self.assertTrue(info["chain_valid"])
            idx_text = (site_dir / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("SECRET_GOLDEN_DEADBEEF", idx_text)
            self.assertIn("v2-cand", idx_text)

    def test_concurrent_record_snapshot_preserves_all_entries_and_hash_chain(self) -> None:
        import concurrent.futures

        with tempfile.TemporaryDirectory(prefix="history_conc_ut_") as tmp:
            tdir = Path(tmp)
            hist = tdir / "leaderboard_history.jsonl"
            inputs: list[tuple[Path, str, str]] = []
            for idx in range(6):
                cp = tdir / f"cmp_{idx}.json"
                cp.write_text(
                    json.dumps(_make_compare_json(pico_cm_cycles=2000 + idx * 100, include_hidden=False)),
                    encoding="utf-8",
                )
                inputs.append((cp, f"2026-12-26T10:0{idx}:00Z", f"conc-v{idx}"))

            def _writer(item: tuple[Path, str, str]) -> str:
                inp, ts, lbl = item
                rec, appended = history.record_snapshot(
                    inp,
                    hist,
                    recorded_at=ts,
                    commit_override=COMMIT_A,
                    label=lbl,
                    require_jsonschema=True,
                )
                self.assertTrue(appended)
                return str(rec["snapshot_id"])

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                sids = list(pool.map(_writer, inputs))

            self.assertEqual(len(set(sids)), 6)
            records = history.load_history(hist)
            self.assertEqual(len(records), 6, "Concurrent record_snapshot lost entries!")
            # 并行线程完成顺序不定，不校验 strict 时间戳升序，重点核验哈希链、自校验摘要与唯一 ID 100% 完好
            ok, checks = history.verify_history(hist, strict=False)
            self.assertTrue(ok, f"Concurrent ledger hash chain broken: {checks}")


if __name__ == "__main__":
    unittest.main()
