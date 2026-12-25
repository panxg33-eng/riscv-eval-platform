#!/usr/bin/env python3
"""platform/provenance.py -- 场景 A（open_upstream_pinned）不入仓开源核可信溯源闭环引擎

设计目标（解决“参赛者不向主仓提交开源核 RTL 源码，后期如何可信溯源、防篡改、防删库/force-push”）：
  1. 不可变版本锁定校验：读取并校验 cores/<core>/core.yaml（强约束 40 位完整 Git Commit SHA），
     核验上游检出目录 git HEAD == source.commit 且工作区洁净；
  2. 确定性内容指纹（canonical-merkle-sha256-v1）：对整个 RTL 源码树（剥离 .git 与无关缓存）按 UTF-8 字典序
     逐文件计算规范化 Merkle 清单哈希 rtl_tree_sha256——与时间戳、UID/GID、文件系统顺序无关，
     因此线上 Git 检出目录与离线解压后的只读源码快照算出 100% 逐位一致的 rtl_tree_sha256；
  3. 全链路绑定不可变 provenance.json：将 rtl_tree_sha256 与 cores/<core>/adapter/ 目录哈希、
     共享底座 cores/common/ 哈希、运行脚本哈希、Verilator 仿真器二进制哈希、results.json / isa_probe.json
     与全部测试 ELF 清单哈希、平台仓 Commit 及 CI Run ID 绑定，并写入自校验摘要 provenance_digest_sha256；
  4. 平台只读源码快照归档与离线灾备还原：生成逐字节确定性的只读压缩归档 rtl_snapshot_<core>_<sha12>.tar.gz
     及 sha256sum 兼容清单 .sha256；即使上游日后删库、改名或 force-push，随时可通过 verify / restore
     100% 离线下发验真并重建完全一致的 Verilator 仿真器。

常用子命令：
  # 生成 provenance.json 并同步打包只读源码快照
  python3 platform/provenance.py generate --core picorv32 --snapshot-dir build/picorv32/snapshots

  # 端到端核验 provenance.json 自完整性、只读快照与/或本地工作区和产物
  python3 platform/provenance.py verify build/picorv32/provenance.json \
    --snapshot build/picorv32/snapshots/rtl_snapshot_picorv32_ef203c2b0a3f.tar.gz \
    --check-workspace --check-artifacts

  # 模拟上游删库后从内部只读快照安全还原并验真
  python3 platform/provenance.py restore \
    --provenance build/picorv32/provenance.json \
    --snapshot build/picorv32/snapshots/rtl_snapshot_picorv32_ef203c2b0a3f.tar.gz \
    --dest /tmp/restored_picorv32

  # 渲染溯源摘要（终端或 Markdown）
  python3 platform/provenance.py summary build/picorv32/provenance.json --markdown
"""

from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = Path(__file__).resolve().parent / "schemas"
CORE_SCHEMA_PATH = SCHEMAS_DIR / "core.schema.json"
PROVENANCE_SCHEMA_PATH = SCHEMAS_DIR / "provenance.schema.json"

HASH_ALGORITHM = "canonical-merkle-sha256-v1"
ARCHIVE_LAYOUT = "rtl_src_root_v1"

# 计算确定性目录树指纹及打包只读源码快照时忽略的 VCS/瞬态缓存条目
DEFAULT_IGNORE_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
DEFAULT_IGNORE_FILES = {".DS_Store", "Thumbs.db"}

# 常见硬件描述源码后缀，用于统计 rtl_file_count（所有非忽略文件均参与 rtl_tree_sha256）
RTL_SOURCE_EXTS = {
    ".v", ".vh", ".sv", ".svh", ".vhd", ".vhdl",
    ".scala", ".sbt", ".core", ".f", ".flist", ".tcl", ".xdc",
}

COMMIT_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def safe_rel(path: Path, base: Path = REPO_ROOT) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return str(path)


def sanitize_provenance_path(path: Path, base: Path = REPO_ROOT) -> str:
    """将写入 provenance.json 的路径脱敏：仓内保留相对 POSIX 路径，仓外仅保留 <external>/<basename>。"""
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return f"<external>/{path.name}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_cmd_first_line(cmd: list[str], cwd: Path | None = None, timeout: float = 10.0) -> str:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            return ""
        out = (proc.stdout or proc.stderr or "").strip()
        return out.splitlines()[0] if out else ""
    except Exception:
        return ""


def collect_git_state(repo_dir: Path) -> dict[str, Any]:
    """检测目录是否为 Git 仓库并获取 40 位 HEAD Commit 与工作区洁净状态。"""
    if not (repo_dir / ".git").exists():
        return {"is_git": False, "commit": None, "dirty": None}
    head = _run_cmd_first_line(["git", "rev-parse", "HEAD"], cwd=repo_dir)
    if not COMMIT_40_RE.fullmatch(head):
        return {"is_git": True, "commit": None, "dirty": None}
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=60.0,
            errors="replace",
            check=False,
        )
        dirty = bool((proc.stdout or "").strip()) if proc.returncode == 0 else None
    except subprocess.TimeoutExpired:
        dirty = None
    return {"is_git": True, "commit": head.lower(), "dirty": dirty}


def collect_toolchain_versions() -> dict[str, str]:
    return {
        "verilator": _run_cmd_first_line(["verilator", "--version"]),
        "gcc": _run_cmd_first_line(["riscv64-unknown-elf-gcc", "--version"]),
        "ghdl": _run_cmd_first_line(["ghdl", "--version"]),
        "python": sys.version.splitlines()[0],
    }


def collect_ci_context(env: dict[str, str] | None = None) -> dict[str, Any]:
    """自动采集 GitHub Actions 运行上下文（本地运行时标注 provider=local）。"""
    e = os.environ if env is None else env
    in_ci = str(e.get("GITHUB_ACTIONS", "")).lower() == "true"
    server = e.get("GITHUB_SERVER_URL", "").strip()
    repo = e.get("GITHUB_REPOSITORY", "").strip()
    run_id = e.get("GITHUB_RUN_ID", "").strip() or None
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if (server and repo and run_id) else None
    return {
        "in_ci": in_ci,
        "provider": "github_actions" if in_ci else "local",
        "run_id": run_id,
        "run_attempt": e.get("GITHUB_RUN_ATTEMPT", "").strip() or None,
        "run_url": run_url,
        "workflow": e.get("GITHUB_WORKFLOW", "").strip() or None,
        "job": e.get("GITHUB_JOB", "").strip() or None,
        "repository": repo or None,
        "ref": e.get("GITHUB_REF", "").strip() or None,
        "event_name": e.get("GITHUB_EVENT_NAME", "").strip() or None,
        "actor": e.get("GITHUB_ACTOR", "").strip() or None,
        "runner_os": e.get("RUNNER_OS", "").strip() or None,
    }


def _iter_tree_entries(
    root: Path,
    ignore_dirs: set[str] | None = None,
    ignore_files: set[str] | None = None,
) -> list[tuple[str, Path, bool]]:
    """按 UTF-8 POSIX 相对路径严格排序遍历目录树，返回 [(rel_posix, abs_path, is_symlink), ...]。"""
    ig_dirs = DEFAULT_IGNORE_DIRS if ignore_dirs is None else ignore_dirs
    ig_files = DEFAULT_IGNORE_FILES if ignore_files is None else ignore_files
    root_resolved = root.resolve()
    entries: list[tuple[str, Path, bool]] = []

    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in ig_dirs)
        cur = Path(dirpath)
        # 检查符号链接子目录（os.walk 默认把 symlink dir 放进 dirnames 且不递归）
        kept_dirs: list[str] = []
        for d in dirnames:
            dp = cur / d
            if dp.is_symlink():
                rel = dp.relative_to(root_resolved).as_posix()
                entries.append((rel, dp, True))
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            if fn in ig_files:
                continue
            fp = cur / fn
            rel = fp.relative_to(root_resolved).as_posix()
            if fp.is_symlink():
                entries.append((rel, fp, True))
            elif fp.is_file():
                entries.append((rel, fp, False))

    entries.sort(key=lambda item: item[0].encode("utf-8"))
    return entries


def compute_tree_sha256(
    root: Path,
    ignore_dirs: set[str] | None = None,
    ignore_files: set[str] | None = None,
) -> dict[str, Any]:
    """计算目录树的确定性规范化 Merkle SHA-256（与 mtime/UID/GID/文件系统顺序和 .git 无关）。

    规范化清单每行格式：
      - 普通文件: F\\t<rel_posix>\\t<size_bytes>\\t<file_sha256>\\n
      - 符号链接: L\\t<rel_posix>\\t<link_target_posix>\\n
    最终 tree_sha256 = SHA-256(规范化清单 UTF-8 字节流)。
    """
    if not root.is_dir():
        raise FileNotFoundError(f"目录不存在，无法计算内容指纹: {root}")
    entries = _iter_tree_entries(root, ignore_dirs=ignore_dirs, ignore_files=ignore_files)
    h = hashlib.sha256()
    file_count = 0
    rtl_file_count = 0
    total_bytes = 0

    for rel, path, is_link in entries:
        if is_link:
            target = os.readlink(path).replace("\\", "/")
            line = f"L\t{rel}\t{target}\n".encode("utf-8")
            h.update(line)
            file_count += 1
        else:
            st = path.stat()
            fhash = sha256_file(path)
            line = f"F\t{rel}\t{st.st_size}\t{fhash}\n".encode("utf-8")
            h.update(line)
            file_count += 1
            total_bytes += st.st_size
            if path.suffix.lower() in RTL_SOURCE_EXTS:
                rtl_file_count += 1

    return {
        "hash_algorithm": HASH_ALGORITHM,
        "tree_sha256": h.hexdigest(),
        "file_count": file_count,
        "rtl_file_count": rtl_file_count,
        "total_bytes": total_bytes,
    }


def compute_elf_manifest(
    build_dir: Path,
    only_tests: set[str] | None = None,
) -> tuple[int, str | None, dict[str, str]]:
    """收集 build/<core>/<test>/<test>.elf 的 SHA-256 映射并计算规范化总指纹。"""
    if not build_dir.is_dir():
        return 0, None, {}
    elf_hashes: dict[str, str] = {}
    for child in sorted(build_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        if only_tests is not None and child.name not in only_tests:
            continue
        elf = child / f"{child.name}.elf"
        if elf.is_file():
            elf_hashes[child.name] = sha256_file(elf)
    if not elf_hashes:
        return 0, None, {}
    h = hashlib.sha256()
    for name in sorted(elf_hashes.keys()):
        h.update(f"{name}\t{elf_hashes[name]}\n".encode("utf-8"))
    return len(elf_hashes), h.hexdigest(), elf_hashes


def compute_provenance_digest(doc: dict[str, Any]) -> str:
    """计算 provenance.json 的自校验 SHA-256（覆盖除 provenance_digest_sha256 外全部字段）。"""
    body = {k: v for k, v in doc.items() if k != "provenance_digest_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return sha256_bytes(canonical)


def validate_provenance_doc(doc: dict[str, Any]) -> list[str]:
    """按 provenance.schema.json 校验文档并返回错误列表。"""
    schema = json.loads(PROVENANCE_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    errs = sorted(validator.iter_errors(doc), key=lambda e: list(e.path))
    return [f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errs]


def load_validated_core_yaml(core_name: str, core_yaml_override: Path | None = None) -> tuple[Path, dict[str, Any]]:
    """读取并按 core.schema.json 校验核心配置，确保 40 位 Commit SHA 锁定契约成立。"""
    yaml_path = (
        core_yaml_override.resolve()
        if core_yaml_override
        else (REPO_ROOT / "cores" / core_name / "core.yaml").resolve()
    )
    if not yaml_path.is_file():
        raise FileNotFoundError(f"未找到处理器核配置: {yaml_path}")
    doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    schema = json.loads(CORE_SCHEMA_PATH.read_text(encoding="utf-8"))
    errs = sorted(Draft202012Validator(schema).iter_errors(doc), key=lambda e: list(e.path))
    if errs:
        details = "; ".join(f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errs)
        raise ValueError(f"core.yaml 校验失败 ({yaml_path}): {details}")
    return yaml_path, doc


def resolve_rtl_dir(core_doc: dict[str, Any], rtl_dir_override: Path | None = None) -> Path:
    """解析上游开源核 RTL 源码目录（优先级：CLI --rtl-dir > source.local_env > source.default_local_dir）。"""
    if rtl_dir_override is not None:
        return rtl_dir_override.resolve()
    src = core_doc.get("source") or {}
    local_env = str(src.get("local_env") or "").strip()
    if local_env and os.environ.get(local_env):
        return Path(os.path.expanduser(os.environ[local_env])).resolve()
    default_dir = str(src.get("default_local_dir") or f"../_{core_doc['name']}_local").strip()
    return (REPO_ROOT / default_dir).resolve()


def resolve_sim_binary(core_doc: dict[str, Any], sim_bin_override: Path | None = None) -> Path | None:
    """自动定位已编译的 Verilator 仿真器二进制，用于绑定 sim_binary_sha256。"""
    if sim_bin_override is not None:
        return sim_bin_override.resolve()
    core_name = str(core_doc["name"])
    sim_cfg = core_doc.get("sim") or {}
    sim_env = sim_cfg.get("env") or {}

    # 1) core.yaml sim.env 中显式指定的 *_SIM
    for k, v in sim_env.items():
        if k.endswith("_SIM") and v:
            cand = Path(os.path.expanduser(os.path.expandvars(str(v)))).resolve()
            if cand.is_file():
                return cand

    # 2) 进程环境变量 <CORE_UPPER>_SIM（如 PICORV32_SIM / IBEX_SIM / NEORV32_SIM / VEXRISCV_SIM）
    base_key = "IBEX" if core_name.startswith("ibex") else core_name.upper()
    for env_key in (f"{core_name.upper()}_SIM", f"{base_key}_SIM"):
        val = os.environ.get(env_key, "").strip()
        if val:
            cand = Path(os.path.expanduser(val)).resolve()
            if cand.is_file():
                return cand

    # 3) 按约定目录探测（支持 <CORE>_BUILD_DIR 覆盖）
    candidates: list[Path] = []
    if core_name == "ibex_rv32i":
        bdir = Path(os.path.expanduser(os.environ.get("IBEX_RV32I_BUILD_DIR", "~/ibex-build-rv32i")))
        candidates.append(bdir / "sim-verilator" / "Vibex_simple_system")
    elif core_name.startswith("ibex"):
        bdir = Path(os.path.expanduser(os.environ.get("IBEX_BUILD_DIR", "~/ibex-build")))
        candidates.append(bdir / "lowrisc_ibex_ibex_simple_system_0" / "sim-verilator" / "Vibex_simple_system")
    else:
        bdir = Path(os.path.expanduser(os.environ.get(f"{core_name.upper()}_BUILD_DIR", f"~/{core_name}-build")))
        candidates.append(bdir / f"V{core_name}_soc")

    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def create_readonly_snapshot(
    rtl_dir: Path,
    core_name: str,
    pinned_commit: str,
    rtl_tree_sha256: str,
    upstream_url: str,
    snapshot_dir: Path,
    snapshot_uri: str | None = None,
    ci_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """打包逐字节确定性的只读源码快照压缩包 (.tar.gz) 与 .sha256 校验清单。

    打包规范（rtl_src_root_v1）：
      - 剥离 .git 与瞬态缓存目录；
      - 所有条目置于归档根目录下且按 UTF-8 相对路径排序；
      - 固定 mtime=0、uid=0、gid=0、uname='root'、gname='root'、gzip mtime=0，保证重复打包 SHA-256 逐位一致；
      - 解压至空目录后直接运行 compute_tree_sha256(dest) 必与 rtl_tree_sha256 逐位相等。
    """
    short_sha = pinned_commit[:12].lower()
    archive_name = f"rtl_snapshot_{core_name}_{short_sha}.tar.gz"
    manifest_name = f"rtl_snapshot_{core_name}_{short_sha}.sha256"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    archive_path = snapshot_dir / archive_name
    manifest_path = snapshot_dir / manifest_name
    tmp_archive = snapshot_dir / f".{archive_name}.tmp.{os.getpid()}"

    entries = _iter_tree_entries(rtl_dir)
    if not entries:
        raise ValueError(f"RTL 源码目录为空，拒绝打包快照: {rtl_dir}")

    try:
        with tmp_archive.open("wb") as raw_f:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=6) as gz_f:
                with tarfile.open(fileobj=gz_f, mode="w", format=tarfile.PAX_FORMAT) as tf:
                    for rel, path, is_link in entries:
                        ti = tarfile.TarInfo(name=rel)
                        ti.mtime = 0
                        ti.uid = 0
                        ti.gid = 0
                        ti.uname = "root"
                        ti.gname = "root"
                        if is_link:
                            ti.type = tarfile.SYMTYPE
                            ti.linkname = os.readlink(path).replace("\\", "/")
                            ti.mode = 0o777
                            ti.size = 0
                            tf.addfile(ti)
                        else:
                            st = path.stat()
                            ti.type = tarfile.REGTYPE
                            ti.size = st.st_size
                            is_exec = bool(st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
                            ti.mode = 0o755 if is_exec else 0o644
                            with path.open("rb") as src_f:
                                tf.addfile(ti, fileobj=src_f)
        os.replace(tmp_archive, archive_path)
    finally:
        if tmp_archive.exists():
            tmp_archive.unlink(missing_ok=True)

    archive_sha = sha256_file(archive_path)
    archive_size = archive_path.stat().st_size

    if not snapshot_uri:
        if ci_ctx and ci_ctx.get("in_ci") and ci_ctx.get("run_id"):
            snapshot_uri = f"artifact://{ci_ctx['run_id']}/rtl-snapshot-{core_name}-{short_sha}"
        else:
            snapshot_uri = f"vault://rtl-snapshots/{core_name}/{archive_name}"

    manifest_lines = [
        f"# RISC-V Eval Platform Scene-A Read-Only RTL Snapshot Manifest",
        f"# core={core_name}",
        f"# upstream={upstream_url}",
        f"# pinned_commit={pinned_commit.lower()}",
        f"# rtl_tree_sha256={rtl_tree_sha256}",
        f"# snapshot_uri={snapshot_uri}",
        f"{archive_sha}  {archive_name}",
    ]
    manifest_path.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8", newline="\n")

    return {
        "archive_filename": archive_name,
        "archive_sha256": archive_sha,
        "archive_size_bytes": archive_size,
        "manifest_filename": manifest_name,
        "snapshot_uri": snapshot_uri,
        "deterministic_tar": True,
        "archive_layout": ARCHIVE_LAYOUT,
    }


def safe_extract_snapshot(archive_path: Path, dest_dir: Path) -> None:
    """安全解压只读源码快照，严防路径穿越 (TarSlip)、绝对路径、越界符号链接与特殊设备文件。"""
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)

    with tarfile.open(archive_path, mode="r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            name = m.name
            if not name or name.startswith("/") or name.startswith("\\"):
                raise ValueError(f"快照含非法绝对路径条目: {name}")
            norm_parts = Path(name).parts
            if ".." in norm_parts:
                raise ValueError(f"快照含路径穿越条目: {name}")
            if m.isdev() or m.isfifo() or m.islnk():
                raise ValueError(f"快照含禁止的特殊/硬链接条目: {name}")

            target_path = (dest_resolved / name).resolve()
            if not target_path.is_relative_to(dest_resolved):
                raise ValueError(f"快照条目越出目标目录: {name}")

            if m.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
            elif m.issym():
                link_target = (target_path.parent / m.linkname).resolve()
                if not link_target.is_relative_to(dest_resolved):
                    raise ValueError(f"快照符号链接越出目标目录: {name} -> {m.linkname}")
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                os.symlink(m.linkname, target_path)
            elif m.isfile():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                src_f = tf.extractfile(m)
                if src_f is None:
                    raise ValueError(f"无法读取快照文件条目: {name}")
                with src_f, target_path.open("wb") as out_f:
                    shutil.copyfileobj(src_f, out_f)
                if os.name != "nt":
                    os.chmod(target_path, 0o755 if (m.mode & 0o111) else 0o644)
            else:
                raise ValueError(f"快照含未知类型条目: {name}")


def generate_provenance(
    core_name: str,
    rtl_dir: Path | None = None,
    sim_bin: Path | None = None,
    build_dir: Path | None = None,
    results_json: Path | None = None,
    isa_probe_json: Path | None = None,
    out_path: Path | None = None,
    snapshot_dir: Path | None = None,
    snapshot_uri: str | None = None,
    allow_dirty: bool = False,
    require_sim_bin: bool = False,
    strict: bool = False,
    core_yaml_override: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], Path]:
    """执行场景 A 溯源采集、指纹计算、可选只读快照归档并落盘不可变 provenance.json。"""
    yaml_path, core_doc = load_validated_core_yaml(core_name, core_yaml_override=core_yaml_override)
    prov_cfg = core_doc.get("provenance") or {}
    sub_mode = str(prov_cfg.get("submission_mode") or "open_upstream_pinned")
    if sub_mode != "open_upstream_pinned":
        raise ValueError(f"仅支持场景 A submission_mode=open_upstream_pinned，实际为: {sub_mode}")

    src_cfg = core_doc["source"]
    pinned_commit = str(src_cfg["commit"]).strip().lower()
    if not COMMIT_40_RE.fullmatch(pinned_commit):
        raise ValueError(f"core.yaml source.commit 必须为 40 位完整 Git SHA: {pinned_commit!r}")
    upstream_url = str(src_cfg["upstream"]).strip()

    eff_rtl_dir = resolve_rtl_dir(core_doc, rtl_dir_override=rtl_dir)
    if not eff_rtl_dir.is_dir():
        raise FileNotFoundError(
            f"未找到上游 RTL 源码目录 ({eff_rtl_dir})，请通过 --rtl-dir 或环境变量 "
            f"{src_cfg.get('local_env', '<CORE>_DIR')} 指定"
        )

    git_state = collect_git_state(eff_rtl_dir)
    checked_out_commit = git_state["commit"]
    git_dirty = git_state["dirty"]

    if git_state["is_git"]:
        if checked_out_commit != pinned_commit:
            raise ValueError(
                f"上游 RTL Commit 不匹配！core.yaml 锁定 {pinned_commit}，"
                f"实际检出 {checked_out_commit or '<unknown>'} ({eff_rtl_dir})"
            )
        commit_verified = True
        if git_dirty and not allow_dirty:
            raise ValueError(
                f"上游 RTL 目录存在未提交改动 ({eff_rtl_dir})，违反场景 A 不可变溯源要求（本地调试可传 --allow-dirty）"
            )
    else:
        if strict:
            raise ValueError(f"--strict 模式下要求上游目录含 .git 以核验 40 位 Commit SHA: {eff_rtl_dir}")
        commit_verified = False

    rtl_hash_info = compute_tree_sha256(eff_rtl_dir)

    # 适配器、核心目录、共享底座、运行脚本指纹
    core_dir = yaml_path.parent
    core_dir_info = compute_tree_sha256(core_dir)
    adapter_dir = core_dir / "adapter"
    if adapter_dir.is_dir():
        adapter_info = compute_tree_sha256(adapter_dir)
        adapter_dir_rel: str | None = sanitize_provenance_path(adapter_dir)
        adapter_tree_sha: str | None = adapter_info["tree_sha256"]
        adapter_file_cnt = adapter_info["file_count"]
    else:
        # 消融核（如 ibex_rv32i / ibex_rv32im）复用基核 cores/ibex/adapter
        base_core = core_name.split("_", 1)[0]
        fallback_adapter = REPO_ROOT / "cores" / base_core / "adapter"
        if fallback_adapter.is_dir():
            adapter_info = compute_tree_sha256(fallback_adapter)
            adapter_dir_rel = sanitize_provenance_path(fallback_adapter)
            adapter_tree_sha = adapter_info["tree_sha256"]
            adapter_file_cnt = adapter_info["file_count"]
        else:
            adapter_dir_rel = None
            adapter_tree_sha = None
            adapter_file_cnt = 0

    common_dir = REPO_ROOT / "cores" / "common"
    common_base_sha = compute_tree_sha256(common_dir)["tree_sha256"] if common_dir.is_dir() else None

    run_script_rel = str(core_doc["sim"]["run_script"])
    run_script_path = (REPO_ROOT / run_script_rel).resolve()
    if not run_script_path.is_file():
        raise FileNotFoundError(f"运行脚本不存在: {run_script_path}")
    run_script_sha = sha256_file(run_script_path)

    # 仿真器二进制指纹
    eff_sim_bin = resolve_sim_binary(core_doc, sim_bin_override=sim_bin)
    if (require_sim_bin or strict) and (eff_sim_bin is None or not eff_sim_bin.is_file()):
        raise FileNotFoundError(f"未找到仿真器二进制文件（可通过 --sim-bin 指定）: core={core_name}")

    sim_block: dict[str, Any] = {
        "backend": str(core_doc["sim"]["backend"]),
        "binary_name": eff_sim_bin.name if (eff_sim_bin and eff_sim_bin.is_file()) else None,
        "binary_path": sanitize_provenance_path(eff_sim_bin) if (eff_sim_bin and eff_sim_bin.is_file()) else None,
        "binary_sha256": sha256_file(eff_sim_bin) if (eff_sim_bin and eff_sim_bin.is_file()) else None,
        "binary_size_bytes": eff_sim_bin.stat().st_size if (eff_sim_bin and eff_sim_bin.is_file()) else None,
        "toolchain": collect_toolchain_versions(),
    }

    # 评测产物绑定（results.json / isa_probe.json / 本次运行关联的全部 .elf）
    eff_build_dir = (build_dir if build_dir is not None else (REPO_ROOT / "build" / core_name)).resolve()
    eff_results = results_json.resolve() if results_json is not None else (eff_build_dir / "results.json")
    eff_probe = isa_probe_json.resolve() if isa_probe_json is not None else (eff_build_dir / "isa_probe.json")
    scoped_tests: set[str] | None = None
    if eff_results.is_file():
        try:
            rdoc = json.loads(eff_results.read_text(encoding="utf-8"))
            all_rows = [r for r in (rdoc.get("results") or []) if isinstance(r, dict) and r.get("name")]
            if all_rows:
                # 仅绑定公开测试 ELF，排除 visibility=hidden 防作弊隔离项（其临时二进制已销毁且不可外泄）
                scoped_tests = {
                    str(r["name"])
                    for r in all_rows
                    if str(r.get("visibility") or "public") != "hidden"
                    and not str(r.get("rel_dir") or "").startswith("<hidden>")
                }
        except Exception:
            scoped_tests = None
    elf_count, elf_manifest_sha, elf_hashes = compute_elf_manifest(eff_build_dir, only_tests=scoped_tests)

    artifacts_block: dict[str, Any] = {
        "results_json_path": sanitize_provenance_path(eff_results) if eff_results.is_file() else None,
        "results_json_sha256": sha256_file(eff_results) if eff_results.is_file() else None,
        "isa_probe_json_path": sanitize_provenance_path(eff_probe) if eff_probe.is_file() else None,
        "isa_probe_json_sha256": sha256_file(eff_probe) if eff_probe.is_file() else None,
        "elf_count": elf_count,
        "elf_manifest_sha256": elf_manifest_sha,
        "elf_hashes": elf_hashes,
    }

    # 平台主仓自身状态
    plat_git = collect_git_state(REPO_ROOT)
    plat_tree = compute_tree_sha256(REPO_ROOT / "platform")
    ci_ctx = collect_ci_context(env=env)

    # 推导 ISA 简洁标签
    isa_doc = core_doc["isa"]
    xlen = int(isa_doc.get("xlen", 32))
    exts = set(isa_doc.get("extensions") or [])
    isa_letters = "".join(e for e in ("I", "E", "M", "A", "F", "D", "C", "B") if e in exts) or "I"
    isa_profile = f"RV{xlen}{isa_letters}"

    # 只读源码快照归档（可选）
    snapshot_block: dict[str, Any] | None = None
    if snapshot_dir is not None:
        snapshot_block = create_readonly_snapshot(
            rtl_dir=eff_rtl_dir,
            core_name=core_name,
            pinned_commit=pinned_commit,
            rtl_tree_sha256=rtl_hash_info["tree_sha256"],
            upstream_url=upstream_url,
            snapshot_dir=snapshot_dir.resolve(),
            snapshot_uri=snapshot_uri,
            ci_ctx=ci_ctx,
        )

    if git_dirty:
        att_status = "unverified_dirty"
    elif ci_ctx["in_ci"] and commit_verified:
        att_status = "verified_ci"
    else:
        att_status = "reproducible_local"

    doc: dict[str, Any] = {
        "schema_version": 1,
        "submission_mode": "open_upstream_pinned",
        "attestation_status": att_status,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "core": {
            "name": core_name,
            "display_name": str(core_doc.get("display_name") or core_name),
            "core_yaml_path": sanitize_provenance_path(yaml_path),
            "core_yaml_sha256": sha256_file(yaml_path),
            "bus_protocol": str((core_doc.get("microarch") or {}).get("bus_protocol") or ""),
            "isa_profile": isa_profile,
        },
        "upstream_rtl": {
            "upstream_url": upstream_url,
            "pinned_commit": pinned_commit,
            "checked_out_commit": checked_out_commit,
            "commit_verified": commit_verified,
            "git_dirty": git_dirty,
            "license": str(src_cfg["license"]),
            "hash_algorithm": rtl_hash_info["hash_algorithm"],
            "rtl_tree_sha256": rtl_hash_info["tree_sha256"],
            "file_count": rtl_hash_info["file_count"],
            "rtl_file_count": rtl_hash_info["rtl_file_count"],
            "total_bytes": rtl_hash_info["total_bytes"],
        },
        "adapter": {
            "core_dir_path": sanitize_provenance_path(core_dir),
            "core_dir_sha256": core_dir_info["tree_sha256"],
            "adapter_dir_path": adapter_dir_rel,
            "adapter_tree_sha256": adapter_tree_sha,
            "adapter_file_count": adapter_file_cnt,
            "common_base_sha256": common_base_sha,
            "run_script_path": run_script_rel,
            "run_script_sha256": run_script_sha,
        },
        "simulator": sim_block,
        "benchmark_artifacts": artifacts_block,
        "platform": {
            "repo_commit": plat_git["commit"],
            "repo_dirty": plat_git["dirty"],
            "platform_tree_sha256": plat_tree["tree_sha256"],
        },
        "ci_context": ci_ctx,
        "snapshot": snapshot_block,
    }
    doc["provenance_digest_sha256"] = compute_provenance_digest(doc)

    schema_errs = validate_provenance_doc(doc)
    if schema_errs:
        raise ValueError("内部错误：生成的 provenance.json 未通过 Schema 校验: " + "; ".join(schema_errs))

    eff_out = (out_path if out_path is not None else (eff_build_dir / "provenance.json")).resolve()
    eff_out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = eff_out.with_name(f".{eff_out.name}.tmp.{os.getpid()}")
    tmp_out.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp_out, eff_out)
    return doc, eff_out


def verify_provenance(
    provenance_path: Path,
    snapshot_path: Path | None = None,
    rtl_dir: Path | None = None,
    check_workspace: bool = False,
    check_artifacts: bool = False,
    build_dir: Path | None = None,
    require_snapshot: bool = False,
    sim_bin: Path | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """全链路验真 provenance.json（自校验摘要 + Schema + 快照还原比对 + RTL 树比对 + 工作区与产物校验）。"""
    checks: list[dict[str, Any]] = []

    def _add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "status": "PASS" if ok else "FAIL", "detail": detail})

    if not provenance_path.is_file():
        _add("provenance_file", False, f"文件不存在: {provenance_path}")
        return False, checks

    try:
        doc = json.loads(provenance_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        _add("json_parse", False, f"JSON 解析失败: {exc}")
        return False, checks

    # 1) Schema 校验
    schema_errs = validate_provenance_doc(doc)
    _add(
        "schema",
        len(schema_errs) == 0,
        "符合 provenance.schema.json (v1)" if not schema_errs else "; ".join(schema_errs[:3]),
    )
    if schema_errs:
        return False, checks

    # 2) 自校验摘要防篡改检查
    expected_digest = str(doc.get("provenance_digest_sha256") or "")
    actual_digest = compute_provenance_digest(doc)
    _add(
        "self_digest",
        actual_digest == expected_digest,
        f"digest={actual_digest[:16]}... 一致"
        if actual_digest == expected_digest
        else f"检测到 provenance.json 篡改！记录={expected_digest[:16]}... 实算={actual_digest[:16]}...",
    )

    core_name = doc["core"]["name"]
    pinned_commit = doc["upstream_rtl"]["pinned_commit"].lower()
    expected_rtl_sha = doc["upstream_rtl"]["rtl_tree_sha256"]

    # 3) 工作区 core.yaml & 适配器一致性校验
    if check_workspace:
        try:
            yp, cdoc = load_validated_core_yaml(core_name)
            ws_commit = str(cdoc["source"]["commit"]).strip().lower()
            _add(
                "core_yaml_commit",
                ws_commit == pinned_commit,
                f"core.yaml source.commit={ws_commit[:12]} 与溯源锁定一致"
                if ws_commit == pinned_commit
                else f"core.yaml commit 漂移: workspace={ws_commit} vs provenance={pinned_commit}",
            )
            ws_yaml_sha = sha256_file(yp)
            _add(
                "core_yaml_sha256",
                ws_yaml_sha == doc["core"]["core_yaml_sha256"],
                f"core.yaml SHA-256={ws_yaml_sha[:12]}... 一致"
                if ws_yaml_sha == doc["core"]["core_yaml_sha256"]
                else f"core.yaml 内容已变更: {ws_yaml_sha[:12]}... != {doc['core']['core_yaml_sha256'][:12]}...",
            )
            ad_rel = doc["adapter"].get("adapter_dir_path")
            if ad_rel and not str(ad_rel).startswith("<external>/") and doc["adapter"].get("adapter_tree_sha256"):
                ad_dir = (REPO_ROOT / ad_rel).resolve()
                ws_ad_sha = compute_tree_sha256(ad_dir)["tree_sha256"] if ad_dir.is_dir() else ""
                _add(
                    "adapter_tree_sha256",
                    ws_ad_sha == doc["adapter"]["adapter_tree_sha256"],
                    f"{ad_rel} SHA-256={ws_ad_sha[:12]}... 一致"
                    if ws_ad_sha == doc["adapter"]["adapter_tree_sha256"]
                    else f"{ad_rel} 内容已变更: {ws_ad_sha[:12]}... != {doc['adapter']['adapter_tree_sha256'][:12]}...",
                )
            rs_path = (REPO_ROOT / doc["adapter"]["run_script_path"]).resolve()
            ws_rs_sha = sha256_file(rs_path) if rs_path.is_file() else ""
            _add(
                "run_script_sha256",
                ws_rs_sha == doc["adapter"]["run_script_sha256"],
                f"{doc['adapter']['run_script_path']} 一致"
                if ws_rs_sha == doc["adapter"]["run_script_sha256"]
                else f"运行脚本已变更: {ws_rs_sha[:12]}...",
            )
        except Exception as exc:  # noqa: BLE001
            _add("workspace", False, str(exc))

    # 4) 只读源码快照归档核验（校验压缩包 SHA-256 + 隔离解压 + 重算 rtl_tree_sha256）
    snap_meta = doc.get("snapshot")
    eff_snap = snapshot_path
    if eff_snap is None and isinstance(snap_meta, dict):
        cand1 = provenance_path.parent / "snapshots" / snap_meta["archive_filename"]
        cand2 = provenance_path.parent / snap_meta["archive_filename"]
        if cand1.is_file():
            eff_snap = cand1
        elif cand2.is_file():
            eff_snap = cand2

    if eff_snap is not None or require_snapshot:
        if not isinstance(snap_meta, dict):
            _add("snapshot_meta", False, "provenance.json 未包含 snapshot 元数据")
        elif eff_snap is None or not eff_snap.is_file():
            _add("snapshot_file", False, f"未找到只读源码快照文件: {eff_snap or snap_meta.get('archive_filename')}")
        else:
            actual_arc_sha = sha256_file(eff_snap)
            exp_arc_sha = snap_meta["archive_sha256"]
            _add(
                "snapshot_archive_sha256",
                actual_arc_sha == exp_arc_sha,
                f"{eff_snap.name} SHA-256={actual_arc_sha[:16]}... 一致 ({eff_snap.stat().st_size:,} B)"
                if actual_arc_sha == exp_arc_sha
                else f"快照压缩包损坏或被篡改！实算={actual_arc_sha[:16]}... 期望={exp_arc_sha[:16]}...",
            )
            if actual_arc_sha == exp_arc_sha:
                with tempfile.TemporaryDirectory(prefix="riscv_prov_verify_") as td:
                    extract_dir = Path(td) / "rtl_src"
                    try:
                        safe_extract_snapshot(eff_snap, extract_dir)
                        restored_hash = compute_tree_sha256(extract_dir)
                        match = restored_hash["tree_sha256"] == expected_rtl_sha
                        _add(
                            "snapshot_rtl_tree_sha256",
                            match,
                            f"快照离线解压重算 rtl_tree_sha256={restored_hash['tree_sha256'][:16]}... "
                            f"({restored_hash['file_count']} 文件) 与溯源记录 100% 一致"
                            if match
                            else f"快照解压后源码树哈希不匹配！实算={restored_hash['tree_sha256'][:16]}... "
                            f"期望={expected_rtl_sha[:16]}...",
                        )
                    except Exception as exc:  # noqa: BLE001
                        _add("snapshot_extract", False, f"快照安全解压失败: {exc}")

    # 5) 直接核验本地 RTL 目录
    if rtl_dir is not None:
        if not rtl_dir.is_dir():
            _add("rtl_dir", False, f"RTL 目录不存在: {rtl_dir}")
        else:
            gs = collect_git_state(rtl_dir)
            if gs["is_git"]:
                _add(
                    "rtl_dir_git_commit",
                    gs["commit"] == pinned_commit and not gs["dirty"],
                    f"HEAD={str(gs['commit'])[:12]} clean=True"
                    if (gs["commit"] == pinned_commit and not gs["dirty"])
                    else f"HEAD={gs['commit']} dirty={gs['dirty']} (期望 {pinned_commit} 且 clean)",
                )
            cur_hash = compute_tree_sha256(rtl_dir)
            _add(
                "rtl_dir_tree_sha256",
                cur_hash["tree_sha256"] == expected_rtl_sha,
                f"rtl_tree_sha256={cur_hash['tree_sha256'][:16]}... 一致"
                if cur_hash["tree_sha256"] == expected_rtl_sha
                else f"RTL 目录内容被修改！实算={cur_hash['tree_sha256'][:16]}... 期望={expected_rtl_sha[:16]}...",
            )

    # 6) 产物一致性校验（仿真器、results.json、isa_probe.json、ELF 清单）
    if check_artifacts:
        eff_bdir = (build_dir if build_dir is not None else provenance_path.parent).resolve()
        art = doc["benchmark_artifacts"]
        if art.get("results_json_sha256"):
            rpath = eff_bdir / "results.json"
            ok = rpath.is_file() and sha256_file(rpath) == art["results_json_sha256"]
            _add(
                "results_json_sha256",
                ok,
                f"results.json 一致 ({art['results_json_sha256'][:12]}...)"
                if ok
                else f"results.json 缺失或已变更 ({rpath})",
            )
        if art.get("isa_probe_json_sha256"):
            ppath = eff_bdir / "isa_probe.json"
            rec_probe = art.get("isa_probe_json_path")
            if not ppath.is_file() and isinstance(rec_probe, str) and rec_probe and not rec_probe.startswith("<external>/"):
                rec_p = Path(rec_probe)
                cand_p = rec_p if rec_p.is_absolute() else (REPO_ROOT / rec_p)
                if cand_p.is_file():
                    ppath = cand_p
            ok = ppath.is_file() and sha256_file(ppath) == art["isa_probe_json_sha256"]
            _add(
                "isa_probe_json_sha256",
                ok,
                f"isa_probe.json 一致 ({art['isa_probe_json_sha256'][:12]}...)"
                if ok
                else f"isa_probe.json 缺失或已变更 ({ppath})",
            )
        sim_meta = doc["simulator"]
        if sim_meta.get("binary_sha256"):
            spath: Path | None = None
            if sim_bin is not None:
                spath = sim_bin.resolve()
            else:
                rec_bp = sim_meta.get("binary_path")
                if isinstance(rec_bp, str) and rec_bp and not rec_bp.startswith("<external>/"):
                    cand = Path(rec_bp)
                    spath = cand if cand.is_absolute() else (REPO_ROOT / cand).resolve()
                elif sim_meta.get("binary_name"):
                    # 对脱敏的 <external>/<binary_name>：仅当显式环境变量指定 *_SIM 时自动关联核验（或由 --sim-bin 显式传入）
                    base_key = "IBEX" if core_name.startswith("ibex") else core_name.upper()
                    for env_key in (f"{core_name.upper()}_SIM", f"{base_key}_SIM"):
                        env_val = os.environ.get(env_key, "").strip()
                        if env_val:
                            cand = Path(os.path.expanduser(env_val)).resolve()
                            if cand.is_file() and cand.name == sim_meta["binary_name"]:
                                spath = cand
                                break
            if spath is not None and spath.is_file():
                s_sha = sha256_file(spath)
                _add(
                    "sim_binary_sha256",
                    s_sha == sim_meta["binary_sha256"],
                    f"{spath.name} 一致 ({s_sha[:12]}...)"
                    if s_sha == sim_meta["binary_sha256"]
                    else f"仿真器二进制已变更: {s_sha[:12]}... != {sim_meta['binary_sha256'][:12]}...",
                )
        exp_elfs = art.get("elf_hashes") or {}
        if exp_elfs:
            bad_elfs: list[str] = []
            for tname, exp_h in sorted(exp_elfs.items()):
                ep = eff_bdir / tname / f"{tname}.elf"
                if not ep.is_file() or sha256_file(ep) != exp_h:
                    bad_elfs.append(tname)
            _add(
                "elf_hashes",
                len(bad_elfs) == 0,
                f"全部 {len(exp_elfs)} 份测试 ELF SHA-256 一致"
                if not bad_elfs
                else f"{len(bad_elfs)} 份 ELF 缺失或变更: {', '.join(bad_elfs[:5])}",
            )

    all_ok = all(c["status"] == "PASS" for c in checks)
    return all_ok, checks


def restore_from_snapshot(
    provenance_path: Path,
    snapshot_path: Path,
    dest_dir: Path,
    force: bool = False,
) -> dict[str, Any]:
    """从平台内部只读源码快照安全还原 RTL 源码并做双重加密验真（防上游删库/force-push 灾备闭环）。"""
    doc = json.loads(provenance_path.read_text(encoding="utf-8"))
    schema_errs = validate_provenance_doc(doc)
    if schema_errs:
        raise ValueError("provenance.json Schema 校验失败: " + "; ".join(schema_errs))
    if compute_provenance_digest(doc) != doc["provenance_digest_sha256"]:
        raise ValueError("provenance.json 自校验摘要不匹配，拒绝还原（疑似被篡改）！")

    snap_meta = doc.get("snapshot")
    if not isinstance(snap_meta, dict):
        raise ValueError("provenance.json 中未记录只读快照元数据")
    if not snapshot_path.is_file():
        raise FileNotFoundError(f"只读快照文件不存在: {snapshot_path}")

    actual_arc_sha = sha256_file(snapshot_path)
    if actual_arc_sha != snap_meta["archive_sha256"]:
        raise ValueError(
            f"只读快照压缩包 SHA-256 不匹配！实算={actual_arc_sha} 期望={snap_meta['archive_sha256']}"
        )

    dest_resolved = dest_dir.resolve()
    if dest_resolved.exists() and any(dest_resolved.iterdir()):
        if not force:
            raise FileExistsError(f"目标目录非空（可传 --force 覆盖）: {dest_resolved}")
        shutil.rmtree(dest_resolved)

    safe_extract_snapshot(snapshot_path, dest_resolved)
    tree_info = compute_tree_sha256(dest_resolved)
    expected_rtl_sha = doc["upstream_rtl"]["rtl_tree_sha256"]
    if tree_info["tree_sha256"] != expected_rtl_sha:
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise ValueError(
            f"还原后 RTL 源码树指纹不匹配，已回滚清理！实算={tree_info['tree_sha256']} 期望={expected_rtl_sha}"
        )

    core_name = doc["core"]["name"]
    local_env = f"{core_name.upper()}_DIR"
    try:
        _, cdoc = load_validated_core_yaml(core_name)
        local_env = str((cdoc.get("source") or {}).get("local_env") or local_env)
    except Exception:
        pass

    return {
        "core": core_name,
        "dest_dir": str(dest_resolved),
        "pinned_commit": doc["upstream_rtl"]["pinned_commit"],
        "rtl_tree_sha256": tree_info["tree_sha256"],
        "file_count": tree_info["file_count"],
        "archive_sha256": actual_arc_sha,
        "rebuild_cmd": f"{local_env}={dest_resolved} bash cores/{core_name}/adapter/build_sim.sh",
    }


def load_provenance_summary(core_name: str, build_dir: Path | None = None) -> dict[str, Any] | None:
    """读取 build/<core>/provenance.json 并返回可供 runner.py / report.py / scorecard 嵌入的紧凑摘要。"""
    eff_bdir = build_dir if build_dir is not None else (REPO_ROOT / "build" / core_name)
    prov_path = eff_bdir / "provenance.json"
    if not prov_path.is_file():
        return None
    try:
        doc = json.loads(prov_path.read_text(encoding="utf-8"))
        digest_ok = compute_provenance_digest(doc) == doc.get("provenance_digest_sha256")
        up = doc.get("upstream_rtl") or {}
        ad = doc.get("adapter") or {}
        sim = doc.get("simulator") or {}
        art = doc.get("benchmark_artifacts") or {}
        ci = doc.get("ci_context") or {}
        snap = doc.get("snapshot") or {}
        return {
            "submission_mode": doc.get("submission_mode", "open_upstream_pinned"),
            "attestation_status": doc.get("attestation_status", "reproducible_local"),
            "digest_ok": digest_ok,
            "generated_at": doc.get("generated_at", ""),
            "upstream_url": up.get("upstream_url", ""),
            "pinned_commit": up.get("pinned_commit", ""),
            "commit_verified": bool(up.get("commit_verified")),
            "rtl_tree_sha256": up.get("rtl_tree_sha256", ""),
            "rtl_file_count": up.get("rtl_file_count", 0),
            "file_count": up.get("file_count", 0),
            "adapter_tree_sha256": ad.get("adapter_tree_sha256"),
            "sim_binary_name": sim.get("binary_name"),
            "sim_binary_sha256": sim.get("binary_sha256"),
            "elf_count": art.get("elf_count", 0),
            "elf_manifest_sha256": art.get("elf_manifest_sha256"),
            "ci_provider": ci.get("provider", "local"),
            "ci_run_id": ci.get("run_id"),
            "ci_run_url": ci.get("run_url"),
            "snapshot_archive": snap.get("archive_filename") if isinstance(snap, dict) else None,
            "snapshot_sha256": snap.get("archive_sha256") if isinstance(snap, dict) else None,
            "snapshot_uri": snap.get("snapshot_uri") if isinstance(snap, dict) else None,
            "provenance_digest_sha256": doc.get("provenance_digest_sha256", ""),
        }
    except Exception:
        return None


def render_provenance_markdown(doc: dict[str, Any]) -> str:
    """将 provenance.json 渲染为简洁可审计的 Markdown 表格（用于 Step Summary / PR 成绩单）。"""
    core = doc["core"]
    up = doc["upstream_rtl"]
    ad = doc["adapter"]
    sim = doc["simulator"]
    art = doc["benchmark_artifacts"]
    ci = doc["ci_context"]
    snap = doc.get("snapshot")
    digest_ok = compute_provenance_digest(doc) == doc.get("provenance_digest_sha256")

    status_icon = "✅" if (digest_ok and doc["attestation_status"] in ("verified_ci", "reproducible_local")) else "⚠️"
    snap_cell = (
        f"`{snap['archive_filename']}` (`{snap['archive_sha256'][:12]}...`, `{snap['archive_size_bytes']:,}` B)"
        if isinstance(snap, dict)
        else "未打包（可传 `--snapshot-dir` 启用只读归档）"
    )
    ci_cell = (
        f"[Run #{ci['run_id']}]({ci['run_url']})"
        if (ci.get("run_id") and ci.get("run_url"))
        else (f"Run `{ci['run_id']}`" if ci.get("run_id") else "本地可复现 (`local`)")
    )
    sim_sha = f"`{sim['binary_sha256'][:16]}...` (`{sim['binary_name']}`)" if sim.get("binary_sha256") else "-"
    elf_sha = f"`{art['elf_manifest_sha256'][:16]}...` ({art['elf_count']} 份 ELF)" if art.get("elf_manifest_sha256") else f"{art.get('elf_count', 0)} 份"

    lines = [
        f"### 🔐 场景 A 可信溯源证明 (`{core['name']}` · `{doc['submission_mode']}`)",
        "",
        f"- **溯源状态**：{status_icon} `{doc['attestation_status']}` ｜ **自校验摘要**：`{'OK' if digest_ok else 'TAMPERED'}` (`{doc['provenance_digest_sha256'][:16]}...`)",
        f"- **构建上下文**：{ci_cell} ｜ **生成时间**：`{doc['generated_at']}`",
        "",
        "| 溯源锚点 | 绑定值 / 内容指纹 (SHA-256) | 说明 |",
        "| :--- | :--- | :--- |",
        f"| **上游锁定 Commit** | `{up['pinned_commit']}` | `{'✅ Git HEAD 严格一致' if up['commit_verified'] else 'ℹ️ 非 Git 快照校验'}` · `{up['license']}` |",
        f"| **RTL 源码树指纹 (`rtl_tree_sha256`)** | `{up['rtl_tree_sha256']}` | `{up['file_count']}` 文件（含 `{up['rtl_file_count']}` 份 RTL，规范化 Merkle 哈希） |",
        f"| **适配器目录指纹 (`adapter_tree_sha256`)** | `{ad.get('adapter_tree_sha256') or '-'}` | `{ad.get('adapter_dir_path') or '-'}` + `{ad['run_script_path']}` |",
        f"| **仿真器二进制指纹 (`sim_binary_sha256`)** | {sim_sha} | 后端 `{sim['backend']}` |",
        f"| **测试 ELF 清单指纹 (`elf_manifest_sha256`)** | {elf_sha} | 绑定本次运行全部测试镜像与 `results.json` |",
        f"| **平台只读源码快照 (`snapshot`)** | {snap_cell} | 防上游删库 / `force-push`，随时离线还原复现 |",
        "",
    ]
    return "\n".join(lines)


def _cmd_generate(args: argparse.Namespace) -> int:
    try:
        doc, out_path = generate_provenance(
            core_name=args.core,
            rtl_dir=args.rtl_dir,
            sim_bin=args.sim_bin,
            build_dir=args.build_dir,
            results_json=args.results_json,
            isa_probe_json=args.isa_probe_json,
            out_path=args.out,
            snapshot_dir=args.snapshot_dir,
            snapshot_uri=args.snapshot_uri,
            allow_dirty=args.allow_dirty,
            require_sim_bin=args.require_sim_bin,
            strict=args.strict,
            core_yaml_override=args.core_yaml,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 生成场景 A 溯源证明失败: {exc}", file=sys.stderr)
        return 1

    up = doc["upstream_rtl"]
    snap = doc.get("snapshot")
    print(f"[ OK ] 场景 A 溯源证明已生成: {safe_rel(out_path)}")
    print(f"       core={doc['core']['name']}  status={doc['attestation_status']}  commit={up['pinned_commit']}")
    print(f"       rtl_tree_sha256={up['rtl_tree_sha256']}  ({up['file_count']} files, {up['rtl_file_count']} RTL)")
    print(f"       adapter_tree_sha256={doc['adapter'].get('adapter_tree_sha256') or '-'}")
    print(f"       sim_binary_sha256={doc['simulator'].get('binary_sha256') or '-'}")
    print(
        f"       elf_manifest_sha256={doc['benchmark_artifacts'].get('elf_manifest_sha256') or '-'} "
        f"(elf_count={doc['benchmark_artifacts']['elf_count']})"
    )
    if isinstance(snap, dict):
        print(
            f"       snapshot={snap['archive_filename']}  sha256={snap['archive_sha256']}  "
            f"size={snap['archive_size_bytes']:,} B"
        )
    print(f"       provenance_digest_sha256={doc['provenance_digest_sha256']}")
    if args.json_summary:
        print(json.dumps(load_provenance_summary(args.core, build_dir=out_path.parent), ensure_ascii=False))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    ok, checks = verify_provenance(
        provenance_path=args.provenance.resolve(),
        snapshot_path=args.snapshot.resolve() if args.snapshot else None,
        rtl_dir=args.rtl_dir.resolve() if args.rtl_dir else None,
        check_workspace=args.check_workspace,
        check_artifacts=args.check_artifacts,
        build_dir=args.build_dir.resolve() if args.build_dir else None,
        require_snapshot=args.require_snapshot,
        sim_bin=args.sim_bin.resolve() if args.sim_bin else None,
    )
    for item in checks:
        print(f"  [{item['status']}] {item['check']}: {item['detail']}")
    print(f"[{'OK' if ok else 'FAIL'}] 溯源核验{'全部通过' if ok else '发现异常'} ({sum(c['status']=='PASS' for c in checks)}/{len(checks)} PASS)")
    return 0 if ok else 1


def _cmd_restore(args: argparse.Namespace) -> int:
    try:
        info = restore_from_snapshot(
            provenance_path=args.provenance.resolve(),
            snapshot_path=args.snapshot.resolve(),
            dest_dir=args.dest.resolve(),
            force=args.force,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 只读快照离线还原失败: {exc}", file=sys.stderr)
        return 1

    print(f"[ OK ] 只读源码快照已安全还原并验真: {info['dest_dir']}")
    print(f"       core={info['core']}  pinned_commit={info['pinned_commit']}  files={info['file_count']}")
    print(f"       rtl_tree_sha256={info['rtl_tree_sha256']}  (与 provenance.json 100% 一致)")
    print(f"       离线重建仿真器命令: {info['rebuild_cmd']}")
    return 0


def _cmd_summary(args: argparse.Namespace) -> int:
    p = args.provenance.resolve()
    if not p.is_file():
        print(f"[FAIL] 未找到 provenance.json: {p}", file=sys.stderr)
        return 1
    doc = json.loads(p.read_text(encoding="utf-8"))
    if args.markdown:
        print(render_provenance_markdown(doc))
    else:
        up = doc["upstream_rtl"]
        print(
            f"core={doc['core']['name']} mode={doc['submission_mode']} status={doc['attestation_status']} "
            f"commit={up['pinned_commit'][:12]} rtl_tree={up['rtl_tree_sha256'][:16]} "
            f"digest={doc['provenance_digest_sha256'][:16]}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="RISC-V 评测平台 · 场景 A (open_upstream_pinned) 可信溯源与只读快照归档工具"
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="计算 RTL/适配器/仿真器/ELF 指纹并生成 provenance.json（可选打包只读快照）")
    p_gen.add_argument("--core", required=True, help="处理器核名（对应 cores/<core>/core.yaml）")
    p_gen.add_argument("--core-yaml", type=Path, default=None, help="可选：手动指定 core.yaml 路径")
    p_gen.add_argument("--rtl-dir", type=Path, default=None, help="可选：上游 RTL 源码目录路径")
    p_gen.add_argument("--sim-bin", type=Path, default=None, help="可选：Verilator 仿真器可执行文件路径")
    p_gen.add_argument("--build-dir", type=Path, default=None, help="可选：产物目录（默认 build/<core>）")
    p_gen.add_argument("--results-json", type=Path, default=None, help="可选：results.json 路径")
    p_gen.add_argument("--isa-probe-json", type=Path, default=None, help="可选：isa_probe.json 路径")
    p_gen.add_argument("--out", type=Path, default=None, help="输出 provenance.json 路径（默认 build/<core>/provenance.json）")
    p_gen.add_argument("--snapshot-dir", type=Path, default=None, help="可选：启用并输出确定性只读源码快照归档的目录")
    p_gen.add_argument("--snapshot-uri", default=None, help="可选：平台私有归档存储 URI（如 s3://... 或 artifact://...）")
    p_gen.add_argument("--allow-dirty", action="store_true", help="允许上游 RTL 存在未提交改动（仅本地调试用，标记 unverified_dirty）")
    p_gen.add_argument("--require-sim-bin", action="store_true", help="若未找到仿真器二进制则失败退出")
    p_gen.add_argument("--strict", action="store_true", help="严格模式：要求含 .git 且 Commit 精确一致、洁净、且存在仿真器二进制")
    p_gen.add_argument("--json-summary", action="store_true", help="额外输出单行紧凑 JSON 摘要")
    p_gen.set_defaults(func=_cmd_generate)

    p_ver = sub.add_parser("verify", help="验真 provenance.json、只读源码快照、本地 RTL 与构建产物")
    p_ver.add_argument("provenance", type=Path, help="待验真的 provenance.json 路径")
    p_ver.add_argument("--snapshot", type=Path, default=None, help="可选：只读源码快照 .tar.gz 路径（省略时自动在同目录探测）")
    p_ver.add_argument("--rtl-dir", type=Path, default=None, help="可选：待比对的上游 RTL 目录")
    p_ver.add_argument("--sim-bin", type=Path, default=None, help="可选：配合 --check-artifacts 指定仓外仿真器二进制路径")
    p_ver.add_argument("--build-dir", type=Path, default=None, help="可选：配合 --check-artifacts 指定产物目录")
    p_ver.add_argument("--check-workspace", action="store_true", help="同时比对当前仓库 core.yaml / adapter / run_script 指纹")
    p_ver.add_argument("--check-artifacts", action="store_true", help="同时比对 results.json / isa_probe.json / 仿真器 / 全部 ELF 指纹")
    p_ver.add_argument("--require-snapshot", action="store_true", help="强制要求只读快照存在并通过解压指纹验真")
    p_ver.set_defaults(func=_cmd_verify)

    p_res = sub.add_parser("restore", help="从平台内部只读源码快照安全还原并双重验真（防上游删库/force-push）")
    p_res.add_argument("--provenance", type=Path, required=True, help="provenance.json 路径")
    p_res.add_argument("--snapshot", type=Path, required=True, help="只读源码快照 .tar.gz 路径")
    p_res.add_argument("--dest", type=Path, required=True, help="还原目标目录")
    p_res.add_argument("--force", action="store_true", help="若目标目录非空则清空后覆盖还原")
    p_res.set_defaults(func=_cmd_restore)

    p_sum = sub.add_parser("summary", help="输出 provenance.json 的人类可读或 Markdown 摘要")
    p_sum.add_argument("provenance", type=Path, help="provenance.json 路径")
    p_sum.add_argument("--markdown", action="store_true", help="输出 Markdown 表格")
    p_sum.set_defaults(func=_cmd_summary)

    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
