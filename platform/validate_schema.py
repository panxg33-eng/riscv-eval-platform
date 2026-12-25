#!/usr/bin/env python3
"""validate_schema.py -- 用 JSON Schema 校验 test.yaml、core.yaml 或 platform/suites/*.yaml，并可对已跑出的串口日志做 pass/fail 与指标解析。

用法:
  python platform/validate_schema.py bench/custom/m_edge/test.yaml [...]
  python platform/validate_schema.py bench/custom/m_edge/test.yaml --log build/m_edge/run/ibex_simple_system.log
  python platform/validate_schema.py cores/ibex/core.yaml cores/picorv32/core.yaml
  python platform/validate_schema.py platform/suites/*.yaml
  python platform/validate_schema.py --schema suite custom_suite.yaml
依赖: pip install pyyaml jsonschema
退出码: 0 全部通过；1 校验失败或日志判定非 PASS
"""
import argparse
import json
import re
import sys
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = Path(__file__).parent / "schemas"
TEST_SCHEMA = SCHEMAS_DIR / "test.schema.json"
CORE_SCHEMA = SCHEMAS_DIR / "core.schema.json"
SUITE_SCHEMA = SCHEMAS_DIR / "suite.schema.json"


def resolve_schema_kind(yaml_path: Path, mode: str) -> str:
    if mode in ("test", "core", "suite"):
        return mode
    if yaml_path.name == "core.yaml" or yaml_path.name.endswith(".core.yaml"):
        return "core"
    if yaml_path.name.endswith(".suite.yaml") or yaml_path.parent.name == "suites":
        return "suite"
    return "test"


def _load_bench_catalog(extra_bench_dirs: list[Path] | None = None) -> list[tuple[Path, dict]]:
    """读取仓库 bench/ 及可选外部隐藏目录下全部 test.yaml，供 suite 引用完整性与数量断言校验。"""
    roots: list[Path] = []
    bench_dir = REPO_ROOT / "bench"
    if bench_dir.is_dir():
        roots.append(bench_dir)
    for ed in (extra_bench_dirs or []):
        ed_res = ed.expanduser().resolve()
        if ed_res.is_dir():
            roots.append(ed_res)
    if not roots:
        return []
    catalog: list[tuple[Path, dict]] = []
    seen_paths: set[Path] = set()
    for root in roots:
        for yp in sorted(root.rglob("test.yaml")):
            yp_res = yp.resolve()
            if yp_res in seen_paths:
                continue
            seen_paths.add(yp_res)
            doc = yaml.safe_load(yp.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and "name" in doc and "suite" in doc:
                catalog.append((yp, doc))
    return catalog


def _check_suite_semantics(
    doc: dict,
    extra_bench_dirs: list[Path] | None = None,
) -> tuple[list[str], int | None]:
    """检查 suite.yaml 的逻辑一致性、引用测试名存在性与 expect 数量断言。"""
    errors: list[str] = []
    sel = doc.get("selection", {})
    inc_suites = set(sel.get("include_suites") or [])
    inc_tests = set(sel.get("include_tests") or [])
    exc_tests = set(sel.get("exclude_tests") or [])
    isa_subset = set(sel.get("isa_subset") or [])
    filter_regex = sel.get("filter_regex")

    overlap = sorted(inc_tests & exc_tests)
    if overlap:
        errors.append(f"selection: include_tests 与 exclude_tests 存在冲突项 {overlap}")

    rx = None
    if filter_regex:
        try:
            rx = re.compile(filter_regex)
        except re.error as exc:
            errors.append(f"selection/filter_regex: 非法正则表达式 ({exc})")

    expect = doc.get("expect") or {}
    min_t = expect.get("min_tests")
    max_t = expect.get("max_tests")
    exact_t = expect.get("exact_tests")
    if min_t is not None and max_t is not None and min_t > max_t:
        errors.append(f"expect: min_tests ({min_t}) 大于 max_tests ({max_t})")

    catalog = _load_bench_catalog(extra_bench_dirs=extra_bench_dirs)
    if not catalog:
        return errors, None

    known_names = {d["name"] for _, d in catalog}
    for field_name, names in (("selection/include_tests", inc_tests), ("selection/exclude_tests", exc_tests)):
        missing = sorted(n for n in names if n not in known_names)
        if missing:
            errors.append(f"{field_name}: 引用了不存在的测试程序 {missing}")

    for idx, dim in enumerate(doc.get("dimensions") or []):
        dim_tests = dim.get("tests") or []
        missing = sorted(n for n in dim_tests if n not in known_names)
        if missing:
            errors.append(f"dimensions[{idx}]/tests: 引用了不存在的测试程序 {missing}")

    if errors:
        return errors, None

    selected: list[dict] = []
    for yp, tdoc in catalog:
        tname = tdoc["name"]
        tsuite = tdoc["suite"]
        if inc_suites or inc_tests:
            if (tsuite not in inc_suites) and (tname not in inc_tests):
                continue
        if tname in exc_tests:
            continue
        if isa_subset:
            reqs = set(tdoc.get("isa", {}).get("requires") or [])
            if not reqs.issubset(isa_subset):
                continue
        if rx is not None:
            try:
                rel_dir = yp.parent.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
            except ValueError:
                rel_dir = yp.parent.as_posix()
            if not (rx.search(tname) or rx.search(rel_dir)):
                continue
        selected.append(tdoc)

    count = len(selected)
    if count == 0:
        errors.append("selection: 在当前 bench/ 下未匹配到任何测试程序")
    if exact_t is not None and count != exact_t:
        errors.append(f"expect/exact_tests: 期望选中 {exact_t} 项，实际选中 {count} 项")
    if min_t is not None and count < min_t:
        errors.append(f"expect/min_tests: 期望至少 {min_t} 项，实际选中 {count} 项")
    if max_t is not None and count > max_t:
        errors.append(f"expect/max_tests: 期望至多 {max_t} 项，实际选中 {count} 项")

    return errors, count


def validate(
    yaml_path: Path,
    schema_mode: str = "auto",
    extra_bench_dirs: list[Path] | None = None,
) -> tuple[dict | None, str]:
    kind = resolve_schema_kind(yaml_path, schema_mode)
    schema_map = {"core": CORE_SCHEMA, "suite": SUITE_SCHEMA, "test": TEST_SCHEMA}
    schema_path = schema_map[kind]
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    errs = sorted(Draft202012Validator(schema).iter_errors(doc), key=lambda e: list(e.path))
    if errs:
        print(f"[FAIL] {yaml_path}  (schema={kind})")
        for e in errs:
            print(f"   - {'/'.join(map(str, e.path)) or '<root>'}: {e.message}")
        return None, kind
    if kind == "suite":
        sem_errs, selected_cnt = _check_suite_semantics(doc, extra_bench_dirs=extra_bench_dirs)
        if sem_errs:
            print(f"[FAIL] {yaml_path}  (schema={kind}, semantic check)")
            for se in sem_errs:
                print(f"   - {se}")
            return None, kind
        cnt_str = f", selected={selected_cnt}" if selected_cnt is not None else ""
        print(f"[ OK ] {yaml_path}  (suite={doc['name']}, category={doc['category']}{cnt_str})")
    elif kind == "core":
        exts = ",".join(doc["isa"]["extensions"])
        print(f"[ OK ] {yaml_path}  (core={doc['name']}, isa={exts}, backend={doc['sim']['backend']})")
    else:
        test_dir = yaml_path.parent.resolve()
        ref_errs: list[str] = []

        def _check_rel_file(rel_str: str, field: str, label: str) -> None:
            p = (test_dir / rel_str).resolve()
            if not p.is_relative_to(test_dir):
                ref_errs.append(f"{field}: 路径越界，必须位于测试目录内 ({rel_str})")
            elif not p.is_file():
                ref_errs.append(f"{field}: {label}不存在 ({rel_str})")

        for idx, inp in enumerate(doc.get("inputs") or []):
            _check_rel_file(inp["file"], f"inputs[{idx}]/file", "外部输入文件")
        chk = doc.get("check") or {}
        if chk.get("mode") == "memory_compare":
            _check_rel_file(chk["expected_file"], "check/expected_file", "参考二进制文件")
        if chk.get("mode") == "signature":
            _check_rel_file(chk["signature_ref"], "check/signature_ref", "参考签名文件")
        if ref_errs:
            print(f"[FAIL] {yaml_path}  (schema={kind}, file reference check)")
            for re_msg in ref_errs:
                print(f"   - {re_msg}")
            return None, kind
        vis = doc.get("visibility", "public")
        vis_tag = f", visibility={vis}" if vis != "public" else ""
        print(f"[ OK ] {yaml_path}  (name={doc['name']}, suite={doc['suite']}, check={chk.get('mode')}{vis_tag})")
    return doc, kind


def parse_signature_lines(sig_path: Path) -> list[str]:
    words: list[str] = []
    for lineno, raw in enumerate(sig_path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            val = int(line, 16)
        except ValueError as exc:
            raise ValueError(f"{sig_path.name}:{lineno} 非法十六进制签名 '{line}'") from exc
        if val < 0 or val > 0xFFFFFFFF:
            raise ValueError(f"{sig_path.name}:{lineno} 签名超出 32-bit 范围 '{line}'")
        words.append(f"{val:08x}")
    return words


def check_memory_dump(doc: dict, test_dir: Path, dump_path: Path) -> tuple[bool, str]:
    """核验 memory_compare（逐字节）或 signature（32-bit 小端十六进制行）结果区比对。"""
    chk = doc["check"]
    mode = chk["mode"]
    base_addr = int(chk.get("dump_addr", 0))
    expected_len = int(chk.get("dump_length", 0))
    if not dump_path.is_file():
        return False, f"missing dump file: {dump_path.name}"
    got_bytes = dump_path.read_bytes()
    if expected_len > 0 and len(got_bytes) != expected_len:
        return False, f"dump length mismatch: got={len(got_bytes)}B expected_dump_length={expected_len}B"

    test_dir_res = test_dir.resolve()
    if mode == "memory_compare":
        exp_path = (test_dir / chk["expected_file"]).resolve()
        if not exp_path.is_relative_to(test_dir_res) or not exp_path.is_file():
            return False, f"missing or invalid expected_file: {chk['expected_file']}"
        exp_bytes = exp_path.read_bytes()
        if len(got_bytes) != len(exp_bytes):
            return False, f"mem length mismatch: got={len(got_bytes)}B exp={len(exp_bytes)}B"
        for off, (gb, eb) in enumerate(zip(got_bytes, exp_bytes)):
            if gb != eb:
                return False, f"mem mismatch @0x{base_addr + off:08x} (off={off}): got=0x{gb:02x} exp=0x{eb:02x}"
        return True, f"memory_compare PASS ({len(got_bytes)}B @0x{base_addr:08x})"

    if mode == "signature":
        ref_path = (test_dir / chk["signature_ref"]).resolve()
        if not ref_path.is_relative_to(test_dir_res) or not ref_path.is_file():
            return False, f"missing or invalid signature_ref: {chk['signature_ref']}"
        if len(got_bytes) % 4 != 0:
            return False, f"signature dump size not 4-byte aligned: {len(got_bytes)}B"
        got_words = [
            f"{int.from_bytes(got_bytes[i : i + 4], 'little'):08x}"
            for i in range(0, len(got_bytes), 4)
        ]
        try:
            exp_words = parse_signature_lines(ref_path)
        except ValueError as exc:
            return False, f"invalid signature_ref: {exc}"
        if doc.get("visibility", "public") != "hidden":
            actual_sig_path = dump_path.parent / "actual.sig"
            actual_sig_path.write_text("\n".join(got_words) + "\n", encoding="utf-8", newline="\n")
        if len(got_words) != len(exp_words):
            return False, f"sig line count mismatch: got={len(got_words)} exp={len(exp_words)}"
        for idx, (gw, ew) in enumerate(zip(got_words, exp_words)):
            if gw != ew:
                return False, f"sig mismatch line {idx + 1} @0x{base_addr + idx * 4:08x}: got={gw} exp={ew}"
        return True, f"signature PASS ({len(got_words)} words @0x{base_addr:08x})"

    return False, f"unsupported dump check mode: {mode}"


def check_log(doc: dict, log_path: Path) -> bool:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    chk = doc["check"]
    flags = re.M
    failed = chk.get("fail_regex") and re.search(chk["fail_regex"], text, flags)
    passed = chk.get("pass_regex") and re.search(chk["pass_regex"], text, flags)
    status = "FAIL" if failed else ("PASS" if passed else "NO_MATCH")
    out = [f"status={status}"]
    for key, label in (("cycles_regex", "cycles"), ("instret_regex", "instret")):
        rx = doc.get("metrics", {}).get(key)
        m = rx and re.search(rx, text, flags)
        if m:
            out.append(f"{label}={int(m.group(1), 16)}")
    score_rx = doc.get("metrics", {}).get("score_regex")
    m_score = score_rx and re.search(score_rx, text, flags)
    if m_score:
        out.append(f"score={m_score.group(1)}")
    print(f"       log {log_path.name}: " + "  ".join(out))
    return status == "PASS"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("yamls", nargs="+", type=Path)
    ap.add_argument(
        "--schema",
        choices=("auto", "test", "core", "suite"),
        default="auto",
        help="选择校验 Schema：auto 根据文件名/目录自动识别 core.yaml / suites/*.yaml / test.yaml",
    )
    ap.add_argument("--log", type=Path, help="串口日志（仅在传入单个 test.yaml 时使用）")
    ap.add_argument("--dump", type=Path, help="内存结果区二进制 dump 文件（用于 memory_compare / signature 校验）")
    ap.add_argument(
        "--extra-bench-dir",
        type=Path,
        action="append",
        default=[],
        help="可选：额外挂载主仓外私有隐藏测试目录，供校验外部隐藏套件 YAML 引用完整性（可重复指定）",
    )
    a = ap.parse_args()
    for ed in a.extra_bench_dir:
        if not ed.expanduser().resolve().is_dir():
            print(f"[FAIL] --extra-bench-dir 目录不存在: {ed}")
            return 1
    ok = True
    for y in a.yamls:
        doc, kind = validate(y, a.schema, extra_bench_dirs=a.extra_bench_dir)
        if doc is None:
            ok = False
        elif len(a.yamls) == 1 and kind == "test":
            if a.log and doc["check"]["mode"] == "uart_regex":
                ok = check_log(doc, a.log) and ok
            if a.dump and doc["check"]["mode"] in ("memory_compare", "signature"):
                d_ok, d_msg = check_memory_dump(doc, y.parent, a.dump)
                if not d_ok and doc.get("visibility") == "hidden":
                    d_msg = "hidden test failed (details redacted)"
                print(f"       dump {a.dump.name}: {'PASS' if d_ok else 'FAIL'} ({d_msg})")
                ok = d_ok and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
