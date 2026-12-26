#!/usr/bin/env python3
"""platform/sandbox.py -- Docker 沙箱隔离执行引擎、资源硬配额管理与故障注入自检

核心职责：
  1. 为 platform/runner.py 提供 `--sandbox docker` 容器化隔离执行能力：
     - 断网隔离：`--network=none`（硬锁定，禁止关闭）
     - 只读防护：`--read-only` 根文件系统 + `-v <repo>:/workspace:ro` + `--cap-drop=ALL` + `no-new-privileges`
     - 资源配额：`--cpus`、`--memory` + 等值 `--memory-swap`（禁用 Swap 绕过 OOM）、
       `--pids-limit`（防 Fork 炸弹）、`--ulimit fsize=<B>:<B>`（防单文件写爆）与
       容量受限 `--tmpfs /tmp` / `--tmpfs /scratch`（防多小文件写爆宿主机磁盘）
     - 精准违例归类：基于 `docker inspect State.OOMKilled`、`SIGXFSZ (153)`、`EFBIG`、
       `ENOSPC`、`EAGAIN` 与 `EROFS` 准确区分 OOM / 文件超限 / 盘超限 / PID 超限 / 只读拦截，
       并在 finally 中强制 `docker rm -f` 确保零孤儿容器残留。
  2. 提供独立 CLI 子命令：
     - `check`       : 检测 Docker 守护进程与沙箱镜像就绪状态
     - `build-image` : 一键构建 docker/Dockerfile.eval
     - `build-sim`   : 在沙箱镜像内构建被测核 Verilator 仿真器至 build/.sandbox_sim/<core>/
     - `selftest`    : 执行 4 项真实容器故障注入自检（断网 / OOM 超内存 / 超文件与超盘 / 只读与 PID 上限）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SANDBOX_IMAGE = os.environ.get("RISCV_EVAL_SANDBOX_IMAGE", "riscv-eval-sandbox:latest")
DEFAULT_DOCKER_BIN = os.environ.get("DOCKER_BIN", "docker")


def _is_windows_docker_cli(docker_bin: str) -> bool:
    """判断当前是否在 WSL/POSIX 中通过 Windows 版 docker.exe 与 Docker Desktop 通信。"""
    if os.name != "posix":
        return False
    low = docker_bin.lower()
    if low.endswith(".exe"):
        return True
    resolved = shutil.which(docker_bin) if os.path.sep not in docker_bin else docker_bin
    return bool(resolved and resolved.lower().endswith(".exe"))


def resolve_effective_docker_bin(docker_bin: str = DEFAULT_DOCKER_BIN, timeout_s: float = 5.0) -> str:
    """解析可用的 Docker CLI：在 WSL2 未开启 Docker Desktop WSL 集成时自动回退至 docker.exe。"""
    if docker_bin != "docker" or os.name != "posix":
        return docker_bin
    if shutil.which("docker"):
        try:
            chk = subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if chk.returncode == 0:
                return "docker"
        except (subprocess.TimeoutExpired, OSError):
            pass
    if shutil.which("docker.exe"):
        return "docker.exe"
    return docker_bin


def format_host_path_for_docker(host_path: Path, docker_bin: str = DEFAULT_DOCKER_BIN) -> str:
    """将宿主机路径格式化为目标 Docker CLI 可直接挂载的路径（兼容 Linux/Windows/WSL+docker.exe）。"""
    res = host_path.resolve()
    if not _is_windows_docker_cli(docker_bin):
        return str(res)
    posix_s = res.as_posix()
    m = re.match(r"^/mnt/([a-zA-Z])(/.*)?$", posix_s)
    if m:
        drive = m.group(1).upper()
        rest = (m.group(2) or "").replace("/", "\\")
        return f"{drive}:{rest or '\\'}"
    wslpath_bin = shutil.which("wslpath")
    if wslpath_bin:
        proc = subprocess.run(
            [wslpath_bin, "-w", str(res)],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return str(res)


def sandbox_temp_base_dir(docker_bin: str = DEFAULT_DOCKER_BIN, repo_root: Path = REPO_ROOT) -> Path | None:
    """当 WSL 通过 Windows docker.exe 挂载时，将临时目录置于仓库 build/.sandbox_tmp 下确保 Docker Desktop 可挂载。"""
    if _is_windows_docker_cli(docker_bin):
        base = (repo_root / "build" / ".sandbox_tmp").resolve()
        base.mkdir(parents=True, exist_ok=True)
        return base
    return None

# 标准核默认仿真器环境变量名与宿主机回退相对路径（相对 $HOME）
CORE_SIM_DEFAULTS: dict[str, tuple[str, str]] = {
    "picorv32": ("PICORV32_SIM", "picorv32-build/Vpicorv32_soc"),
    "ibex": ("IBEX_SIM", "ibex-build/lowrisc_ibex_ibex_simple_system_0/sim-verilator/Vibex_simple_system"),
    "ibex_rv32im": ("IBEX_SIM", "ibex-build/lowrisc_ibex_ibex_simple_system_0/sim-verilator/Vibex_simple_system"),
    "ibex_rv32i": ("IBEX_SIM", "ibex-build-rv32i/sim-verilator/Vibex_simple_system"),
    "neorv32": ("NEORV32_SIM", "neorv32-build/Vneorv32_soc"),
    "vexriscv": ("VEXRISCV_SIM", "vexriscv-build/Vvexriscv_soc"),
}

# 允许按需只读挂载外部 Ibex 公共软件目录的受控核白名单
IBEX_ALLOWED_CORES = frozenset({"ibex", "ibex_rv32i", "ibex_rv32im"})

# 传递入容器的受控白名单环境变量（不透传宿主机敏感凭据/代理/SSH/CC 等环境）
ALLOWED_PASSTHROUGH_ENV_KEYS = (
    "ARCH",
    "OPT",
    "EXTRA_CFLAGS",
    "CM_ITERS",
    "EMBENCH_GSF",
    "IBEX_TRACE",
    "WAVE",
    "PC_HIST",
    "CORE_NAME",
    "CORE_LOG_FILE",
    "MEM_LATENCY",
    "MEM_STALL_SEED",
    "MEM_STALL_MAX",
)

# core.yaml sim.env 纵深防御白名单与禁词集合（防止宿主机路径挂载逃逸、环境变量劫持与编译参数注入）
SAFE_CORE_ENV_KEY_RE = re.compile(r"^CORE_CFG_[A-Z0-9_]{1,48}$")
SAFE_CORE_ENV_VAL_RE = re.compile(r"^(?:[A-Za-z0-9_]+(?:[.=][A-Za-z0-9_]+)*)?$")
SAFE_EXTRA_CFLAG_TOKEN_RE = re.compile(r"^-[DfW][A-Za-z0-9_=.-]+$")
FORBIDDEN_EXTRA_CFLAG_TOKENS = frozenset({"-O3", "-Ofast", "-flto"})
FORBIDDEN_CORE_ENV_KEYS = frozenset({
    "BASH_ENV",
    "ENV",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "LD_AUDIT",
    "PATH",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "GIT_ASKPASS",
    "GIT_SSH_COMMAND",
    "GIT_CONFIG_GLOBAL",
    "HOME",
    "GITHUB_ENV",
    "GITHUB_PATH",
    "SHELLOPTS",
    "PS4",
    "TMPDIR",
    "OUT_ROOT",
    "IBEX_DIR",
    "LOAD_DATA",
    "DUMP_MEM",
    "WAVE",
    "WAVE_FILE",
    "PC_HIST",
    "CORE_NAME",
    "CORE_LOG_FILE",
    "CC",
    "CXX",
    "CFLAGS",
    "CXXFLAGS",
    "LDFLAGS",
    "OPT",
    "ARCH",
    "EXTRA_CFLAGS",
    "CM_ITERS",
    "EMBENCH_GSF",
    "MEM_LATENCY",
    "MEM_STALL_SEED",
    "MEM_STALL_MAX",
})
FORBIDDEN_CORE_ENV_SUFFIXES = ("_SIM", "_DIR", "_BUILD_DIR", "_ROOT", "_PATH")


def validate_core_env(core_env: dict[str, Any] | None) -> dict[str, str]:
    """内核层校验 core.yaml sim.env，严格拦截危险系统变量、编译覆盖、*_SIM 与任意路径注入。"""
    if not core_env:
        return {}
    if not isinstance(core_env, dict):
        raise ValueError("安全红线：core.yaml sim.env 必须为键值映射")
    validated: dict[str, str] = {}
    for raw_k, raw_v in core_env.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            raise ValueError(f"安全红线：core.yaml sim.env 仅允许字符串键值，收到 {raw_k!r}={raw_v!r}")
        if raw_k in FORBIDDEN_CORE_ENV_KEYS or raw_k.endswith(FORBIDDEN_CORE_ENV_SUFFIXES):
            raise ValueError(f"安全红线：禁止在 core.yaml sim.env 中声明受控或危险环境变量 '{raw_k}'")
        if not SAFE_CORE_ENV_KEY_RE.match(raw_k):
            raise ValueError(f"安全红线：core.yaml sim.env 仅允许 CORE_CFG_* 白名单键，拒绝 '{raw_k}'")
        if (
            ".." in raw_v
            or "/" in raw_v
            or "\\" in raw_v
            or "$" in raw_v
            or "`" in raw_v
            or raw_v.startswith(("-", "~"))
            or not SAFE_CORE_ENV_VAL_RE.match(raw_v)
        ):
            raise ValueError(f"安全红线：core.yaml sim.env['{raw_k}'] 包含非法路径或参数注入值 '{raw_v}'")
        validated[raw_k] = raw_v
    return validated


def validate_extra_cflags(raw_flags: str) -> str:
    """校验透传给容器的平台受控 EXTRA_CFLAGS，拦截高阶优化覆盖与 Shell 元字符注入。"""
    tokens = raw_flags.split()
    for tok in tokens:
        if tok in FORBIDDEN_EXTRA_CFLAG_TOKENS or tok.startswith("-flto=") or tok.startswith("-O"):
            raise ValueError(f"安全红线：EXTRA_CFLAGS 禁止注入高阶优化覆盖参数 '{tok}'")
        if not SAFE_EXTRA_CFLAG_TOKEN_RE.match(tok):
            raise ValueError(f"安全红线：EXTRA_CFLAGS 包含未授权参数或非法字符 '{tok}'")
    return " ".join(tokens)

SIZE_RE = re.compile(r"^\s*(\d+)\s*([bBkKmMgG]?)\s*$")
SIZE_MULTIPLIERS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "m": 1024 * 1024,
    "g": 1024 * 1024 * 1024,
}

VIOLATION_OOM = "SANDBOX_OOM"
VIOLATION_FSIZE = "SANDBOX_FSIZE"
VIOLATION_DISK = "SANDBOX_DISK"
VIOLATION_PIDS = "SANDBOX_PIDS"
VIOLATION_ROFS = "SANDBOX_ROFS"
VIOLATION_SYMLINK = "SANDBOX_SYMLINK"


def parse_size_to_bytes(spec: str) -> int:
    """将人类可读大小（如 64m / 1g / 512k / 1048576）解析为正整数字节数。"""
    if not isinstance(spec, str):
        raise ValueError(f"非法容量规格: {spec!r}")
    m = SIZE_RE.match(spec)
    if not m:
        raise ValueError(f"无法解析容量规格 '{spec}'（示例: 64m, 1g, 512k, 1048576）")
    num = int(m.group(1))
    unit = m.group(2).lower()
    total = num * SIZE_MULTIPLIERS[unit]
    if total <= 0:
        raise ValueError(f"容量规格必须大于 0: '{spec}'")
    return total


def format_docker_memory(spec: str) -> str:
    """校验并规范化传给 docker --memory / --memory-swap 的规格字符串。"""
    total = parse_size_to_bytes(spec)
    if total < 4 * 1024 * 1024:
        raise ValueError(f"Docker 内存配额至少为 4m，当前: '{spec}'")
    m = SIZE_RE.match(spec)
    assert m is not None
    unit = m.group(2).lower()
    if unit in ("k", "m", "g"):
        return f"{int(m.group(1))}{unit}"
    return f"{total}b"


@dataclass(frozen=True)
class SandboxConfig:
    """Docker 沙箱运行时隔离与资源配额配置。"""

    mode: str = "none"  # "none" | "docker"
    image: str = DEFAULT_SANDBOX_IMAGE
    cpus: float = 2.0
    memory: str = "1g"
    pids_limit: int = 128
    fsize: str = "128m"
    tmpfs_mb: int = 64
    disk_mb: int = 256
    network: str = "none"  # 沙箱模式下硬锁定为 none
    docker_bin: str = DEFAULT_DOCKER_BIN

    def validate(self) -> None:
        if self.mode not in ("none", "docker"):
            raise ValueError(f"不支持的 --sandbox 模式: {self.mode!r}（仅支持 none / docker）")
        if self.mode == "none":
            return
        if not self.image or not self.image.strip():
            raise ValueError("--sandbox-image 不能为空")
        if self.cpus <= 0:
            raise ValueError(f"--sandbox-cpus 必须大于 0，当前: {self.cpus}")
        format_docker_memory(self.memory)
        if self.pids_limit < 8:
            raise ValueError(f"--sandbox-pids 至少为 8，当前: {self.pids_limit}")
        fsize_bytes = parse_size_to_bytes(self.fsize)
        if fsize_bytes < 64 * 1024:
            raise ValueError(f"--sandbox-fsize 至少为 64k，当前: {self.fsize}")
        if self.tmpfs_mb < 4:
            raise ValueError(f"--sandbox-tmpfs-mb 至少为 4 MB，当前: {self.tmpfs_mb}")
        if self.disk_mb < 4:
            raise ValueError(f"--sandbox-disk-mb 至少为 4 MB，当前: {self.disk_mb}")
        if self.network != "none":
            raise ValueError(f"安全红线：Docker 沙箱仅允许 --network=none，禁止 {self.network!r}")

    @property
    def fsize_bytes(self) -> int:
        return parse_size_to_bytes(self.fsize)

    @property
    def normalized_memory(self) -> str:
        return format_docker_memory(self.memory)

    def to_dict(self) -> dict[str, Any]:
        if self.mode == "none":
            return {"mode": "none"}
        return {
            "mode": "docker",
            "image": self.image,
            "network": self.network,
            "read_only_rootfs": True,
            "cap_drop": ["ALL"],
            "no_new_privileges": True,
            "cpus": self.cpus,
            "memory": self.normalized_memory,
            "memory_swap": self.normalized_memory,
            "pids_limit": self.pids_limit,
            "fsize": self.fsize,
            "fsize_bytes": self.fsize_bytes,
            "tmpfs_mb": self.tmpfs_mb,
            "disk_mb": self.disk_mb,
        }


@dataclass
class SandboxExecResult:
    """单次沙箱容器执行结果（含宿主机 Docker 守护进程核验的 OOM 与配额违例状态）。"""

    returncode: int
    stdout: str
    stderr: str
    oom_killed: bool = False
    timed_out: bool = False
    violation_kind: str | None = None
    violation_reason: str | None = None
    container_name: str = ""
    docker_cmd: list[str] | None = None
    wall_s: float = 0.0


def detect_docker_available(docker_bin: str = DEFAULT_DOCKER_BIN, timeout_s: float = 8.0) -> tuple[bool, str]:
    """检测 Docker CLI 与守护进程是否可用。"""
    resolved = shutil.which(docker_bin) if os.path.sep not in docker_bin else (docker_bin if Path(docker_bin).is_file() else None)
    if not resolved:
        return False, f"未找到 Docker CLI ({docker_bin})"
    try:
        proc = subprocess.run(
            [docker_bin, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"docker info 超时（>{timeout_s:.0f}s），请检查 Docker Desktop/daemon 是否运行"
    except OSError as exc:
        return False, f"执行 docker info 失败: {exc}"
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip().splitlines()
        hint = msg[-1] if msg else f"exit={proc.returncode}"
        return False, f"Docker 守护进程不可用: {hint}"
    ver = (proc.stdout or "").strip() or "unknown"
    return True, ver


def check_image_exists(image: str, docker_bin: str = DEFAULT_DOCKER_BIN, timeout_s: float = 8.0) -> bool:
    """检查目标沙箱镜像是否已在本地构建或拉取。"""
    try:
        proc = subprocess.run(
            [docker_bin, "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def verify_sandbox_ready(cfg: SandboxConfig) -> tuple[bool, str]:
    """前置核验 SandboxConfig 参数、Docker 守护进程与镜像就绪状态。"""
    try:
        cfg.validate()
    except ValueError as exc:
        return False, str(exc)
    if cfg.mode == "none":
        return True, "sandbox disabled"
    eff_bin = resolve_effective_docker_bin(cfg.docker_bin)
    ok, info = detect_docker_available(eff_bin)
    if not ok:
        return False, info
    if not check_image_exists(cfg.image, eff_bin):
        return (
            False,
            f"未找到 Docker 沙箱镜像 '{cfg.image}'（Docker Engine {info}）。"
            "请先构建：bash docker/build_image.sh",
        )
    cli_note = f" via {eff_bin}" if eff_bin != cfg.docker_bin else ""
    return True, f"Docker Engine {info}{cli_note}, image={cfg.image}"


def classify_sandbox_violation(
    returncode: int,
    oom_killed: bool,
    stdout: str,
    stderr: str,
) -> tuple[str | None, str | None]:
    """根据 Docker 守护进程 OOMKilled 状态、退出码与内核错误输出归类沙箱配额违例。"""
    combined = f"{stderr}\n{stdout}"
    low = combined.lower()

    if oom_killed:
        return VIOLATION_OOM, f"[{VIOLATION_OOM}] sandbox quota exceeded: memory limit (OOMKilled, rc={returncode})"
    if returncode == 154 or "[sandbox_symlink]" in low:
        return VIOLATION_SYMLINK, f"[{VIOLATION_SYMLINK}] sandbox policy blocked symlink escape in output artifacts (rc={returncode})"
    if returncode == 153 or "file too large" in low or "file size limit exceeded" in low:
        return VIOLATION_FSIZE, f"[{VIOLATION_FSIZE}] sandbox quota exceeded: file size limit (RLIMIT_FSIZE, rc={returncode})"
    if "no space left on device" in low:
        return VIOLATION_DISK, f"[{VIOLATION_DISK}] sandbox quota exceeded: writable disk/tmpfs quota (ENOSPC, rc={returncode})"
    if (
        "resource temporarily unavailable" in low
        or "cannot fork" in low
        or "pthread_create failed" in low
        or "can't start new thread" in low
    ):
        return VIOLATION_PIDS, f"[{VIOLATION_PIDS}] sandbox quota exceeded: process/PID limit (--pids-limit, rc={returncode})"
    if "read-only file system" in low:
        return VIOLATION_ROFS, f"[{VIOLATION_ROFS}] sandbox policy blocked write to read-only filesystem (EROFS, rc={returncode})"
    return None, None


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _rel_posix(path: Path, base: Path) -> str:
    return path.resolve().relative_to(base.resolve()).as_posix()


def resolve_core_sim_host_path(
    core_name: str,
    core_env: dict[str, str],
    host_env: dict[str, str] | None = None,
    repo_root: Path = REPO_ROOT,
) -> tuple[str | None, Path | None]:
    """解析被测核的 Verilator 仿真器环境变量名与宿主机二进制路径。

    安全红线：严禁采信 core.yaml sim.env 中声明的任何 *_SIM 或宿主机路径。
    解析优先级：
      1. 宿主机/CI 显式环境变量覆盖（如 `PICORV32_SIM=/tmp/picorv32-build/Vpicorv32_soc`）
      2. 容器预构建仿真器缓存（`build/.sandbox_sim/<core>/<sim_name>`，确保与镜像 glibc 100% 匹配）
      3. `CORE_SIM_DEFAULTS` 中的标准默认路径（`$HOME/<core>-build/...`）
    """
    validate_core_env(core_env)
    env_src = host_env if host_env is not None else os.environ
    sim_var, default_home_rel = CORE_SIM_DEFAULTS.get(
        core_name,
        (f"{core_name.upper()}_SIM", f"{core_name}-build/V{core_name}_soc"),
    )

    # 1. 显式宿主机环境变量覆盖
    explicit = env_src.get(sim_var)
    if explicit:
        return sim_var, Path(os.path.expanduser(os.path.expandvars(explicit))).resolve()

    # 2. 容器内编译缓存 build/.sandbox_sim/<core>/
    sandbox_cache_dir = (repo_root / "build" / ".sandbox_sim" / core_name).resolve()
    expected_name = Path(default_home_rel).name
    cached_exact = sandbox_cache_dir / expected_name
    if cached_exact.is_file():
        return sim_var, cached_exact
    if sandbox_cache_dir.is_dir():
        for cand in sorted(sandbox_cache_dir.iterdir()):
            if cand.is_file() and cand.name.startswith("V") and not cand.suffix:
                return sim_var, cand

    # 3. 标准 $HOME 默认路径
    return sim_var, (Path.home() / default_home_rel).resolve()


def _container_mount_arg(
    host_path: Path,
    container_path: str,
    readonly: bool = True,
    docker_bin: str = DEFAULT_DOCKER_BIN,
) -> str:
    mode = "ro" if readonly else "rw"
    host_str = format_host_path_for_docker(host_path, docker_bin)
    return f"{host_str}:{container_path}:{mode}"


def build_docker_test_cmd(
    *,
    cfg: SandboxConfig,
    repo_root: Path,
    run_script: Path,
    test_dir: Path,
    test_name: str,
    scaled_cycles: int,
    work_out_root: Path,
    core_name: str,
    core_env: dict[str, str],
    exec_env: dict[str, str],
    container_name: str | None = None,
    stage_out_dir: Path | None = None,
) -> tuple[list[str], str]:
    """构造单测在 Docker 沙箱内执行的完整命令列表与容器名。

    关键设计：
      - 仓库根目录只读挂载至 `/workspace:ro`；
      - 若测试程序在主仓外（私有隐藏基准），仅最小化只读挂载目标 `test_dir` 及必要公共子目录
        (`src`/`port`/`common`) 至 `/bench_ext/`，严禁向容器暴露同级隐藏目录；
      - 编译与仿真统一写入容量受限的 `--tmpfs /scratch:size=<disk_mb>m`（`OUT_ROOT=/scratch`），
        容器 `/out` 仅挂载单次执行独占的空暂存目录 `stage_out_dir`（严禁挂载整个 `build/<core>`），
        再由宿主机收割器拒绝符号链接并核验总落盘字节数后拷回 `work_out_root/<test_name>`；
      - 透传白名单环境变量并将 `LOAD_DATA`/`DUMP_MEM` 路径自动重写为容器内路径。
    """
    cfg.validate()
    safe_core_env = validate_core_env(core_env)
    eff_docker_bin = resolve_effective_docker_bin(cfg.docker_bin)
    cname = container_name or f"riscv-eval-{uuid.uuid4().hex[:12]}"
    repo_res = repo_root.resolve()
    test_res = test_dir.resolve()
    out_res = work_out_root.resolve()
    out_res.mkdir(parents=True, exist_ok=True)
    mount_out_res = stage_out_dir.resolve() if stage_out_dir is not None else out_res
    mount_out_res.mkdir(parents=True, exist_ok=True)

    run_script_res = run_script.resolve()
    if not _is_relative_to(run_script_res, repo_res):
        raise ValueError(f"run_script 必须位于仓库根目录内: {run_script_res}")
    container_run_script = f"/workspace/{_rel_posix(run_script_res, repo_res)}"

    mounts: list[str] = [
        _container_mount_arg(repo_res, "/workspace", readonly=True, docker_bin=eff_docker_bin),
        _container_mount_arg(mount_out_res, "/out", readonly=False, docker_bin=eff_docker_bin),
    ]
    container_env: dict[str, str] = {
        "OUT_ROOT": "/scratch",
        "HOME": "/tmp",
    }

    # 1) 测试目录映射：公开测试直接走 /workspace/...；外部隐藏测试最小化挂载至 /bench_ext/<name>
    ext_test_mounted = False
    if _is_relative_to(test_res, repo_res):
        container_test_dir = f"/workspace/{_rel_posix(test_res, repo_res)}"
    else:
        ext_test_mounted = True
        container_test_dir = f"/bench_ext/{test_res.name}"
        mounts.append(_container_mount_arg(test_res, container_test_dir, readonly=True, docker_bin=eff_docker_bin))
        parent_dir = test_res.parent
        # CoreMark / Embench-IoT / riscv_benchmarks 的共享同级目录按需最小挂载
        if (parent_dir / "src" / "core_main.c").is_file():
            mounts.append(_container_mount_arg(parent_dir / "src", "/bench_ext/src", readonly=True, docker_bin=eff_docker_bin))
            if (parent_dir / "port").is_dir():
                mounts.append(_container_mount_arg(parent_dir / "port", "/bench_ext/port", readonly=True, docker_bin=eff_docker_bin))
        elif (parent_dir / "common").is_dir() and (
            (parent_dir / "common" / "embench_main.c").is_file()
            or (parent_dir / "common" / "rb_runner.c").is_file()
        ):
            mounts.append(_container_mount_arg(parent_dir / "common", "/bench_ext/common", readonly=True, docker_bin=eff_docker_bin))

    # 2) 仿真器二进制只读挂载
    sim_var, sim_host_path = resolve_core_sim_host_path(
        core_name=core_name,
        core_env=core_env,
        host_env=exec_env,
        repo_root=repo_res,
    )
    if sim_var and sim_host_path is not None:
        if not sim_host_path.is_file():
            raise FileNotFoundError(
                f"Docker 沙箱未找到 {core_name} 仿真器二进制: {sim_host_path}。"
                f"请先在宿主机编译（bash cores/{core_name}/adapter/build_sim.sh）"
                f"或在镜像内构建（python3 platform/sandbox.py build-sim --core {core_name}）"
            )
        sim_container_path = f"/sim/{sim_host_path.name}"
        mounts.append(_container_mount_arg(sim_host_path, sim_container_path, readonly=True, docker_bin=eff_docker_bin))
        container_env[sim_var] = sim_container_path

    # 3) Ibex 软件公共目录按需只读挂载（仅限受控 Ibex 核，绝不读取 core.yaml sim.env["IBEX_DIR"]）
    if core_name in IBEX_ALLOWED_CORES:
        default_ibex_dir = (repo_res.parent / "_ibex_local").resolve()
        host_ibex_raw = os.environ.get("IBEX_DIR", "").strip()
        ibex_dir: Path | None = None
        if host_ibex_raw:
            cand_ibex = Path(os.path.expanduser(os.path.expandvars(host_ibex_raw))).resolve()
            if cand_ibex == default_ibex_dir or (
                cand_ibex.is_dir() and (cand_ibex / "examples" / "sw" / "simple_system" / "common").is_dir()
            ):
                ibex_dir = cand_ibex
        elif default_ibex_dir.is_dir():
            ibex_dir = default_ibex_dir
        if ibex_dir is not None and ibex_dir.is_dir():
            mounts.append(_container_mount_arg(ibex_dir, "/ext_rtl/ibex", readonly=True, docker_bin=eff_docker_bin))
            container_env["IBEX_DIR"] = "/ext_rtl/ibex"

    # 4) 白名单受控环境变量透传（移除 CC，并对 EXTRA_CFLAGS / PC_HIST / CORE_NAME / CORE_LOG_FILE 做强约束）
    for k in ALLOWED_PASSTHROUGH_ENV_KEYS:
        val = exec_env.get(k)
        if val is not None and val != "":
            sval = str(val)
            if k == "EXTRA_CFLAGS":
                sval = validate_extra_cflags(sval)
            elif k == "PC_HIST":
                if sval not in ("0", "1"):
                    raise ValueError(f"安全红线：沙箱模式下 PC_HIST 仅允许 '0' 或 '1'，拒绝 '{sval}'")
            elif k == "CORE_NAME":
                if sval != core_name:
                    raise ValueError(f"安全红线：CORE_NAME='{sval}' 与受控核名 '{core_name}' 不一致")
            elif k == "CORE_LOG_FILE":
                if not re.match(r"^[A-Za-z0-9_.-]+$", sval) or ".." in sval:
                    raise ValueError(f"安全红线：非法 CORE_LOG_FILE='{sval}'")
            container_env[k] = sval
    container_env.setdefault("CORE_NAME", core_name)
    for ck, cv in safe_core_env.items():
        container_env[ck] = cv

    # 5) 路径重写：LOAD_DATA / DUMP_MEM / WAVE_FILE
    extra_input_idx = 0
    raw_load_data = exec_env.get("LOAD_DATA", "")
    if raw_load_data:
        rewritten_ld: list[str] = []
        for item in raw_load_data.split(";"):
            item = item.strip()
            if not item or "@" not in item:
                continue
            p_str, addr_str = item.rsplit("@", 1)
            hp = Path(p_str).resolve()
            if _is_relative_to(hp, repo_res):
                cp = f"/workspace/{_rel_posix(hp, repo_res)}"
            elif ext_test_mounted and _is_relative_to(hp, test_res):
                cp = f"{container_test_dir}/{_rel_posix(hp, test_res)}"
            elif stage_out_dir is None and _is_relative_to(hp, mount_out_res):
                cp = f"/out/{_rel_posix(hp, mount_out_res)}"
            else:
                cp = f"/inputs/in_{extra_input_idx}_{hp.name}"
                extra_input_idx += 1
                mounts.append(_container_mount_arg(hp, cp, readonly=True, docker_bin=eff_docker_bin))
            rewritten_ld.append(f"{cp}@{addr_str}")
        if rewritten_ld:
            container_env["LOAD_DATA"] = ";".join(rewritten_ld)

    raw_dump_mem = exec_env.get("DUMP_MEM", "")
    if raw_dump_mem:
        rewritten_dm: list[str] = []
        for item in raw_dump_mem.split(";"):
            item = item.strip()
            if not item:
                continue
            parts = item.split(":", 2)
            if len(parts) != 3:
                continue
            d_addr, d_len, d_out_str = parts
            dp = Path(d_out_str).resolve()
            if _is_relative_to(dp, out_res):
                cp_out = f"/scratch/{_rel_posix(dp, out_res)}"
            else:
                cp_out = f"/scratch/{test_name}/run/{dp.name}"
            rewritten_dm.append(f"{d_addr}:{d_len}:{cp_out}")
        if rewritten_dm:
            container_env["DUMP_MEM"] = ";".join(rewritten_dm)

    raw_wave_file = exec_env.get("WAVE_FILE", "")
    if raw_wave_file:
        wp = Path(raw_wave_file).resolve()
        if _is_relative_to(wp, out_res):
            container_env["WAVE_FILE"] = f"/scratch/{_rel_posix(wp, out_res)}"
        else:
            container_env["WAVE_FILE"] = f"/scratch/{test_name}/run/{wp.name}"

    # 6) 组装硬隔离 docker run 参数（不传 --rm，改为执行后 docker inspect 核验 OOMKilled 再 docker rm -f）
    cmd: list[str] = [
        eff_docker_bin,
        "run",
        "--name",
        cname,
        "--label=riscv_eval.managed=1",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        f"--cpus={cfg.cpus}",
        f"--memory={cfg.normalized_memory}",
        f"--memory-swap={cfg.normalized_memory}",
        f"--pids-limit={cfg.pids_limit}",
        f"--ulimit=fsize={cfg.fsize_bytes}:{cfg.fsize_bytes}",
        f"--tmpfs=/tmp:rw,nosuid,nodev,mode=1777,size={cfg.tmpfs_mb}m",
        f"--tmpfs=/scratch:rw,nosuid,nodev,mode=1777,size={cfg.disk_mb}m",
        "-w",
        "/workspace",
    ]
    q_job_id = str(exec_env.get("RISCV_EVAL_QUEUE_JOB_ID") or os.environ.get("RISCV_EVAL_QUEUE_JOB_ID") or "").strip()
    if q_job_id and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", q_job_id):
        cmd.append(f"--label=riscv_eval.job_id={q_job_id}")
    if hasattr(os, "getuid") and hasattr(os, "getgid") and not _is_windows_docker_cli(eff_docker_bin):
        cmd.extend(["--user", f"{os.getuid()}:{os.getgid()}"])

    for m in mounts:
        cmd.extend(["-v", m])
    for ek, ev in sorted(container_env.items()):
        cmd.extend(["-e", f"{ek}={ev}"])

    # 容器内入口脚本：在受限 /scratch 中执行构建+仿真；拦截任何符号链接逃逸后仅复制普通文件至隔离暂存 /out/<test_name>
    q_script = shlex.quote(container_run_script)
    q_tdir = shlex.quote(container_test_dir)
    q_cycles = shlex.quote(str(int(scaled_cycles)))
    q_src_name = shlex.quote(test_res.name)
    q_dst_name = shlex.quote(test_name)
    inner_sh = (
        f"set +e; "
        f"bash {q_script} {q_tdir} {q_cycles}; "
        f"rc=$?; "
        f'if [ "$rc" -ne 153 ] && [ -d /scratch/{q_src_name} ]; then '
        f"  if find /scratch/{q_src_name} -type l | grep -q .; then "
        f'    echo "[SANDBOX_SYMLINK] blocked symlink in /scratch/{test_res.name}" >&2; exit 154; '
        f"  fi; "
        f"  mkdir -p /out/{q_dst_name} && cp -r --no-preserve=mode,ownership /scratch/{q_src_name}/. /out/{q_dst_name}/ 2>/dev/null || true; "
        f"fi; "
        f'exit "$rc"'
    )
    cmd.extend([cfg.image, "bash", "-c", inner_sh])
    return cmd, cname


def _inspect_container_oom(docker_bin: str, cname: str) -> tuple[bool, int | None]:
    """查询 Docker 守护进程确认容器是否触发 OOMKilled 及真实退出码。"""
    try:
        proc = subprocess.run(
            [docker_bin, "inspect", "--format", "{{.State.OOMKilled}} {{.State.ExitCode}}", cname],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0:
            return False, None
        parts = (proc.stdout or "").strip().split()
        oom = len(parts) >= 1 and parts[0].lower() == "true"
        code = int(parts[1]) if len(parts) >= 2 and parts[1].lstrip("-").isdigit() else None
        return oom, code
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return False, None


def _force_remove_container(docker_bin: str, cname: str) -> None:
    """强制清理容器（无论正常退出、超时还是异常中断，保证零孤儿容器残留）。"""
    try:
        subprocess.run(
            [docker_bin, "rm", "-f", cname],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass


def execute_docker_command(
    cmd: list[str],
    container_name: str,
    docker_bin: str,
    timeout_s: float,
) -> SandboxExecResult:
    """执行已构造的 docker run 命令，精确检测超时、OOMKilled 与配额违例，并强清理容器。"""
    t0 = time.monotonic()
    timed_out = False
    oom_killed = False
    rc = 1
    stdout = ""
    stderr = ""

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        rc = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = 124
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
    finally:
        if not timed_out:
            oom_killed, inspected_rc = _inspect_container_oom(docker_bin, container_name)
            if oom_killed and inspected_rc is not None:
                rc = inspected_rc
        _force_remove_container(docker_bin, container_name)

    wall_s = round(time.monotonic() - t0, 3)
    if timed_out:
        return SandboxExecResult(
            returncode=124,
            stdout=stdout,
            stderr=stderr,
            oom_killed=False,
            timed_out=True,
            violation_kind=None,
            violation_reason=f"wall-clock timeout > {timeout_s:.1f}s (container terminated)",
            container_name=container_name,
            docker_cmd=cmd,
            wall_s=wall_s,
        )

    v_kind, v_reason = classify_sandbox_violation(rc, oom_killed, stdout, stderr)
    return SandboxExecResult(
        returncode=rc,
        stdout=stdout,
        stderr=stderr,
        oom_killed=oom_killed,
        timed_out=False,
        violation_kind=v_kind,
        violation_reason=v_reason,
        container_name=container_name,
        docker_cmd=cmd,
        wall_s=wall_s,
    )


def _harvest_sandbox_outputs(
    stage_dir: Path,
    work_out_root: Path,
    test_name: str,
    max_bytes: int,
) -> tuple[str | None, str | None]:
    """宿主机侧安全收割单测容器产物：拒绝一切符号链接、非常规文件、越界写入及超磁盘配额产物。"""
    if not stage_dir.exists():
        return None, None
    if os.path.islink(stage_dir):
        return VIOLATION_SYMLINK, f"[{VIOLATION_SYMLINK}] sandbox staging root replaced by symlink"

    total_bytes = 0
    files_to_copy: list[tuple[Path, Path]] = []
    expected_sub = stage_dir / test_name

    for cur_root, dirnames, filenames in os.walk(stage_dir, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        # 检查所有子目录项：拦截目录级符号链接与非 /out/<test_name> 越界创建
        for dname in list(dirnames):
            dp = cur_path / dname
            if os.path.islink(dp):
                return VIOLATION_SYMLINK, f"[{VIOLATION_SYMLINK}] sandbox blocked directory symlink in /out: {dname}"
            if cur_path == stage_dir and dname != test_name:
                return (
                    VIOLATION_ROFS,
                    f"[{VIOLATION_ROFS}] sandbox blocked unauthorized directory write outside /out/{test_name}: {dname}",
                )

        for fname in filenames:
            fp = cur_path / fname
            if os.path.islink(fp):
                return VIOLATION_SYMLINK, f"[{VIOLATION_SYMLINK}] sandbox blocked file symlink escape in /out: {fname}"
            try:
                lst = os.lstat(fp)
            except OSError as exc:
                return VIOLATION_ROFS, f"[{VIOLATION_ROFS}] cannot stat sandbox output '{fname}': {exc}"
            if not stat.S_ISREG(lst.st_mode):
                return (
                    VIOLATION_SYMLINK,
                    f"[{VIOLATION_SYMLINK}] sandbox blocked non-regular special file in /out: {fname}",
                )
            if cur_path == stage_dir or not _is_relative_to(fp, expected_sub):
                return (
                    VIOLATION_ROFS,
                    f"[{VIOLATION_ROFS}] sandbox blocked unauthorized file write outside /out/{test_name}: {fname}",
                )
            total_bytes += lst.st_size
            if total_bytes > max_bytes:
                return (
                    VIOLATION_DISK,
                    f"[{VIOLATION_DISK}] sandbox quota exceeded: writable /out artifacts ({total_bytes} B) > disk quota ({max_bytes} B)",
                )
            rel = fp.relative_to(expected_sub)
            files_to_copy.append((fp, work_out_root.resolve() / test_name / rel))

    for src_fp, dst_fp in files_to_copy:
        dst_fp.parent.mkdir(parents=True, exist_ok=True)
        if os.path.islink(dst_fp):
            dst_fp.unlink()
        shutil.copyfile(src_fp, dst_fp)

    return None, None


def run_test_in_docker_sandbox(
    *,
    cfg: SandboxConfig,
    repo_root: Path,
    run_script: Path,
    test_dir: Path,
    test_name: str,
    scaled_cycles: int,
    work_out_root: Path,
    core_name: str,
    core_env: dict[str, str],
    exec_env: dict[str, str],
    timeout_s: float,
) -> SandboxExecResult:
    """高层入口：在 Docker 断网限额沙箱中执行单个 RISC-V 评测用例（单测独占 /out 暂存与防符号链接收割）。"""
    eff_docker_bin = resolve_effective_docker_bin(cfg.docker_bin)
    tmp_parent = sandbox_temp_base_dir(eff_docker_bin, repo_root)
    max_out_bytes = cfg.disk_mb * 1024 * 1024

    with tempfile.TemporaryDirectory(prefix=f".sbx_out_{test_name}_", dir=tmp_parent) as stage_td:
        stage_dir = Path(stage_td).resolve()
        cmd, cname = build_docker_test_cmd(
            cfg=cfg,
            repo_root=repo_root,
            run_script=run_script,
            test_dir=test_dir,
            test_name=test_name,
            scaled_cycles=scaled_cycles,
            work_out_root=work_out_root,
            core_name=core_name,
            core_env=core_env,
            exec_env=exec_env,
            stage_out_dir=stage_dir,
        )
        res = execute_docker_command(cmd, cname, cmd[0], timeout_s)
        if not res.timed_out:
            h_kind, h_reason = _harvest_sandbox_outputs(
                stage_dir=stage_dir,
                work_out_root=work_out_root,
                test_name=test_name,
                max_bytes=max_out_bytes,
            )
            if h_kind is not None:
                res.violation_kind = h_kind
                res.violation_reason = h_reason
                if res.returncode == 0:
                    res.returncode = 154 if h_kind == VIOLATION_SYMLINK else 1
        return res


def build_sim_in_sandbox(
    *,
    core_name: str,
    cfg: SandboxConfig,
    rtl_dir: Path | None = None,
    out_dir: Path | None = None,
    repo_root: Path = REPO_ROOT,
) -> tuple[bool, Path | None, str]:
    """在沙箱容器内运行 `cores/<core>/adapter/build_sim.sh` 编译 Verilator 仿真器。

    优势：生成的仿真器二进制与沙箱镜像内的 glibc/libstdc++ 100% 同源匹配，彻底消除跨发行版 ABI 差异。
    """
    import yaml  # noqa: PLC0415

    ok, info = verify_sandbox_ready(cfg)
    if not ok:
        return False, None, info
    eff_docker_bin = resolve_effective_docker_bin(cfg.docker_bin)

    core_yaml = repo_root / "cores" / core_name / "core.yaml"
    rtl_filelist = repo_root / "cores" / core_name / "adapter" / "rtl_files.f"
    build_sh = repo_root / "cores" / core_name / "adapter" / "build_sim.sh"
    platform_builder = repo_root / "cores" / "common" / "build_axi4_sim.sh"
    if not core_yaml.is_file():
        return False, None, f"未找到 {core_name} 的 core.yaml"
    use_platform_builder = rtl_filelist.is_file() or not build_sh.is_file()
    if use_platform_builder:
        if not (rtl_filelist.is_file() and platform_builder.is_file()):
            return False, None, f"未找到 {core_name} 的声明式 adapter/rtl_files.f 或平台构建脚本 build_axi4_sim.sh"
    elif not build_sh.is_file():
        return False, None, f"未找到 {core_name} 的 adapter/build_sim.sh"

    doc = yaml.safe_load(core_yaml.read_text(encoding="utf-8")) or {}
    src_cfg = doc.get("source") or {}
    local_env = str(src_cfg.get("local_env") or f"{core_name.upper()}_DIR")
    if local_env in FORBIDDEN_CORE_ENV_KEYS or not re.match(r"^[A-Z][A-Z0-9_]*_DIR$", local_env):
        return False, None, f"core.yaml source.local_env 非法: {local_env!r}"
    default_local = str(src_cfg.get("default_local_dir") or f"../_{core_name}_local")
    host_rtl = (
        rtl_dir.resolve()
        if rtl_dir is not None
        else (
            Path(os.path.expanduser(os.path.expandvars(os.environ[local_env]))).resolve()
            if local_env in os.environ
            else (repo_root / default_local).resolve()
        )
    )
    if not host_rtl.is_dir():
        return False, None, f"未找到 {core_name} 外部 RTL 源码目录: {host_rtl}"

    target_dir = (out_dir or (repo_root / "build" / ".sandbox_sim" / core_name)).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    build_dir_env = f"{core_name.upper()}_BUILD_DIR"

    cname = f"riscv-eval-buildsim-{uuid.uuid4().hex[:10]}"
    cmd: list[str] = [
        eff_docker_bin,
        "run",
        "--name",
        cname,
        "--label=riscv_eval.managed=1",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        f"--cpus={cfg.cpus}",
        f"--memory={cfg.normalized_memory}",
        f"--memory-swap={cfg.normalized_memory}",
        f"--pids-limit={max(cfg.pids_limit, 256)}",
        f"--ulimit=fsize={max(cfg.fsize_bytes, 512 * 1024 * 1024)}:{max(cfg.fsize_bytes, 512 * 1024 * 1024)}",
        f"--tmpfs=/tmp:rw,nosuid,nodev,mode=1777,size={max(cfg.tmpfs_mb, 256)}m",
        "-w",
        "/workspace",
    ]
    q_build_jid = str(os.environ.get("RISCV_EVAL_QUEUE_JOB_ID") or "").strip()
    if q_build_jid and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", q_build_jid):
        cmd.append(f"--label=riscv_eval.job_id={q_build_jid}")
    if hasattr(os, "getuid") and hasattr(os, "getgid") and not _is_windows_docker_cli(eff_docker_bin):
        cmd.extend(["--user", f"{os.getuid()}:{os.getgid()}"])
    if use_platform_builder:
        build_entry = [
            "bash",
            "/workspace/cores/common/build_axi4_sim.sh",
            "--core",
            core_name,
            "--rtl-dir",
            "/ext_rtl",
            "--out-dir",
            "/sim_out",
        ]
    else:
        build_entry = ["bash", f"/workspace/cores/{core_name}/adapter/build_sim.sh"]

    cmd.extend([
        "-v", _container_mount_arg(repo_root, "/workspace", readonly=True, docker_bin=eff_docker_bin),
        "-v", _container_mount_arg(host_rtl, "/ext_rtl", readonly=True, docker_bin=eff_docker_bin),
        "-v", _container_mount_arg(target_dir, "/sim_out", readonly=False, docker_bin=eff_docker_bin),
        "-e", "HOME=/tmp",
        "-e", f"{local_env}=/ext_rtl",
        "-e", f"{build_dir_env}=/sim_out",
        cfg.image,
        *build_entry,
    ])

    res = execute_docker_command(cmd, cname, eff_docker_bin, timeout_s=600.0)
    if res.returncode != 0:
        tail = "\n".join((res.stderr or res.stdout).splitlines()[-15:])
        return False, None, f"容器内构建 {core_name} 仿真器失败 (rc={res.returncode}):\n{tail}"

    _, expected_rel = CORE_SIM_DEFAULTS.get(core_name, ("", f"V{core_name}_soc"))
    sim_path = target_dir / Path(expected_rel).name
    if not sim_path.is_file():
        cands = [p for p in target_dir.iterdir() if p.is_file() and p.name.startswith("V") and not p.suffix]
        sim_path = cands[0] if cands else sim_path
    return True, sim_path, f"已构建容器同源仿真器: {sim_path}"


def run_sandbox_selftest(
    image: str = DEFAULT_SANDBOX_IMAGE,
    docker_bin: str = DEFAULT_DOCKER_BIN,
) -> dict[str, Any]:
    """执行 6 项真实容器故障注入自检，验证断网、OOM、超文件/超盘与只读/PID 限额全部生效。"""
    base_cfg = SandboxConfig(mode="docker", image=image, docker_bin=docker_bin)
    ok, info = verify_sandbox_ready(base_cfg)
    if not ok:
        raise RuntimeError(info)
    eff_docker_bin = resolve_effective_docker_bin(docker_bin)
    tmp_parent = sandbox_temp_base_dir(eff_docker_bin)

    cases: list[dict[str, Any]] = []

    def _run_probe(
        name: str,
        desc: str,
        *,
        memory: str = "128m",
        pids_limit: int = 64,
        fsize: str = "64m",
        tmpfs_mb: int = 32,
        disk_mb: int = 32,
        shell_code: str,
        expect_violation: str | None = None,
        expect_nonzero: bool = True,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        cname = f"riscv-eval-selftest-{uuid.uuid4().hex[:10]}"
        fsize_b = parse_size_to_bytes(fsize)
        norm_mem = format_docker_memory(memory)
        with tempfile.TemporaryDirectory(prefix="sandbox_selftest_", dir=tmp_parent) as td:
            cmd = [
                eff_docker_bin,
                "run",
                "--name", cname,
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--cpus=1.0",
                f"--memory={norm_mem}",
                f"--memory-swap={norm_mem}",
                f"--pids-limit={pids_limit}",
                f"--ulimit=fsize={fsize_b}:{fsize_b}",
                f"--tmpfs=/tmp:rw,nosuid,nodev,mode=1777,size={tmpfs_mb}m",
                f"--tmpfs=/scratch:rw,nosuid,nodev,mode=1777,size={disk_mb}m",
                "-v", _container_mount_arg(REPO_ROOT, "/workspace", readonly=True, docker_bin=eff_docker_bin),
                "-v", _container_mount_arg(Path(td), "/out", readonly=False, docker_bin=eff_docker_bin),
                "-w", "/workspace",
                image,
                "bash", "-c", shell_code,
            ]
            res = execute_docker_command(cmd, cname, eff_docker_bin, timeout_s=timeout_s)
            host_leftover_bytes = sum(p.stat().st_size for p in Path(td).rglob("*") if p.is_file())

        passed = True
        reasons: list[str] = []
        if expect_nonzero and res.returncode == 0:
            passed = False
            reasons.append("预期被沙箱拦截（非 0 退出码），但实际返回 0")
        if expect_violation and res.violation_kind != expect_violation:
            passed = False
            reasons.append(f"预期违例类型 {expect_violation}，实际 {res.violation_kind} (rc={res.returncode}, oom={res.oom_killed})")
        if host_leftover_bytes > 0:
            passed = False
            reasons.append(f"宿主机输出目录不应有残留字节，实际 {host_leftover_bytes} B")

        return {
            "name": name,
            "description": desc,
            "passed": passed,
            "returncode": res.returncode,
            "oom_killed": res.oom_killed,
            "violation_kind": res.violation_kind,
            "violation_reason": res.violation_reason,
            "wall_s": res.wall_s,
            "host_leftover_bytes": host_leftover_bytes,
            "stderr_tail": "\n".join((res.stderr or res.stdout).splitlines()[-5:]),
            "failure_detail": "; ".join(reasons),
        }

    # 1. 断网隔离注入：尝试连接公网 IP（1.1.1.1:80）必须被 --network=none 立即阻断
    net_res = _run_probe(
        name="network_isolation",
        desc="验证 --network=none 彻底阻断外网 TCP 连接",
        shell_code=(
            "python3 -c \"import socket; s=socket.socket(); s.settimeout(2); "
            "s.connect(('1.1.1.1', 80))\""
        ),
        expect_violation=None,
        expect_nonzero=True,
    )
    if net_res["passed"] and "network is unreachable" not in net_res["stderr_tail"].lower():
        net_res["passed"] = False
        net_res["failure_detail"] = f"未见到预期的 Network is unreachable: {net_res['stderr_tail']}"
    cases.append(net_res)

    # 2. 超内存 OOM 故障注入：限制 32m 内存（禁用 swap），主动分配并写脏 96m 物理页 -> 必须触发 OOMKilled
    cases.append(
        _run_probe(
            name="oom_memory_quota",
            desc="验证 --memory=32m --memory-swap=32m 拦截超内存分配 (OOMKilled)",
            memory="32m",
            shell_code=(
                "python3 -c \"chunks=[]; "
                "[chunks.append(bytearray(b'\\x55')*(4*1024*1024)) for _ in range(24)]; "
                "print(len(chunks))\""
            ),
            expect_violation=VIOLATION_OOM,
            expect_nonzero=True,
        )
    )

    # 3. 超单文件大小故障注入：限制 fsize=4m，向 /scratch 写 16m 单文件 -> 必须触发 SIGXFSZ / EFBIG
    cases.append(
        _run_probe(
            name="fsize_file_quota",
            desc="验证 --ulimit fsize=4m 拦截单文件写爆 (SIGXFSZ / EFBIG)",
            memory="128m",
            fsize="4m",
            disk_mb=32,
            shell_code=(
                "python3 -c \"f=open('/scratch/big.bin','wb'); "
                "[f.write(b'A'*(1024*1024)) for _ in range(16)]; f.close()\""
            ),
            expect_violation=VIOLATION_FSIZE,
            expect_nonzero=True,
        )
    )

    # 4. 多小文件超盘故障注入：限制 /scratch tmpfs=8m（单文件 1m 未破 fsize），连续写 16 个 1m 文件 -> 必须触发 ENOSPC
    cases.append(
        _run_probe(
            name="disk_tmpfs_quota",
            desc="验证 --tmpfs /scratch:size=8m 拦截多文件喷洒写爆磁盘 (ENOSPC)",
            memory="128m",
            fsize="32m",
            disk_mb=8,
            shell_code=(
                "python3 -c \""
                "for i in range(16):\n"
                "  with open(f'/scratch/f_{i}.bin','wb') as f:\n"
                "    f.write(b'B'*(1024*1024))\n"
                "\""
            ),
            expect_violation=VIOLATION_DISK,
            expect_nonzero=True,
        )
    )

    # 5. 只读代码仓防篡改注入：尝试修改 /workspace -> 必须触发 EROFS
    cases.append(
        _run_probe(
            name="readonly_workspace",
            desc="验证 --read-only 与 /workspace:ro 阻断篡改平台仓库文件 (EROFS)",
            shell_code="touch /workspace/.sandbox_tamper_probe",
            expect_violation=VIOLATION_ROFS,
            expect_nonzero=True,
        )
    )

    # 6. PID 进程数上限防 Fork 炸弹注入：限制 --pids-limit=24，尝试并发拉起 40 个子进程 -> 必须触发 SANDBOX_PIDS
    cases.append(
        _run_probe(
            name="pids_fork_bomb_quota",
            desc="验证 --pids-limit=24 阻断 Fork 炸弹 (EAGAIN / SANDBOX_PIDS)",
            pids_limit=24,
            shell_code=(
                "python3 -c \""
                "import subprocess, sys\n"
                "procs=[]\n"
                "try:\n"
                "  for _ in range(40):\n"
                "    procs.append(subprocess.Popen(['sleep', '5']))\n"
                "  sys.exit(0)\n"
                "except OSError as e:\n"
                "  print(f'fork blocked: {e}', file=sys.stderr)\n"
                "  sys.exit(1)\n"
                "finally:\n"
                "  for p in procs:\n"
                "    p.kill()\n"
                "\""
            ),
            expect_violation=VIOLATION_PIDS,
            expect_nonzero=True,
        )
    )

    overall = all(c["passed"] for c in cases)
    return {
        "schema_version": 1,
        "image": image,
        "docker_info": info,
        "overall_status": "PASS" if overall else "FAIL",
        "passed_count": sum(1 for c in cases if c["passed"]),
        "total_count": len(cases),
        "cases": cases,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="RISC-V 评测平台 Docker 沙箱管理工具与安全故障注入自检")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check", help="检查 Docker 守护进程与沙箱镜像是否就绪")
    p_chk.add_argument("--image", default=DEFAULT_SANDBOX_IMAGE, help=f"镜像标签（默认 {DEFAULT_SANDBOX_IMAGE}）")
    p_chk.add_argument("--docker-bin", default=DEFAULT_DOCKER_BIN, help="docker CLI 路径")

    p_bld = sub.add_parser("build-image", help="调用 docker/build_image.sh 构建沙箱镜像")
    p_bld.add_argument("--image", default=DEFAULT_SANDBOX_IMAGE, help=f"镜像标签（默认 {DEFAULT_SANDBOX_IMAGE}）")
    p_bld.add_argument("--base-image", default="ubuntu:24.04", help="基础镜像（默认 ubuntu:24.04）")
    p_bld.add_argument("--install-ghdl", action="store_true", help="同时安装 GHDL（用于 NEORV32）")
    p_bld.add_argument("--apt-mirror", default="", help="可选 APT 镜像源（如 mirrors.tuna.tsinghua.edu.cn）")
    p_bld.add_argument("--docker-bin", default=DEFAULT_DOCKER_BIN, help="docker CLI 路径")

    p_sim = sub.add_parser("build-sim", help="在沙箱镜像内构建指定核的 Verilator 仿真器至 build/.sandbox_sim/<core>/")
    p_sim.add_argument("--core", required=True, help="被测核名（如 picorv32 / neorv32 / vexriscv）")
    p_sim.add_argument("--rtl-dir", type=Path, default=None, help="可选：手动指定外部 RTL 源码目录")
    p_sim.add_argument("--out-dir", type=Path, default=None, help="可选：自定义输出目录")
    p_sim.add_argument("--image", default=DEFAULT_SANDBOX_IMAGE, help=f"镜像标签（默认 {DEFAULT_SANDBOX_IMAGE}）")
    p_sim.add_argument("--cpus", type=float, default=2.0, help="构建 CPU 配额")
    p_sim.add_argument("--memory", default="2g", help="构建内存配额（默认 2g）")
    p_sim.add_argument("--docker-bin", default=DEFAULT_DOCKER_BIN, help="docker CLI 路径")

    p_st = sub.add_parser("selftest", help="运行 6 项真实容器隔离与配额故障注入自检")
    p_st.add_argument("--image", default=DEFAULT_SANDBOX_IMAGE, help=f"镜像标签（默认 {DEFAULT_SANDBOX_IMAGE}）")
    p_st.add_argument("--docker-bin", default=DEFAULT_DOCKER_BIN, help="docker CLI 路径")
    p_st.add_argument("--json", type=Path, default=None, help="可选：将自检报告写入 JSON 文件")

    args = ap.parse_args()

    if args.cmd == "check":
        cfg = SandboxConfig(mode="docker", image=args.image, docker_bin=args.docker_bin)
        ok, msg = verify_sandbox_ready(cfg)
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1

    if args.cmd == "build-image":
        eff_bin = resolve_effective_docker_bin(args.docker_bin)
        build_cmd = [
            eff_bin,
            "build",
            "-f",
            format_host_path_for_docker(REPO_ROOT / "docker" / "Dockerfile.eval", eff_bin),
            "-t",
            args.image,
            "--build-arg",
            f"BASE_IMAGE={args.base_image}",
            "--build-arg",
            f"INSTALL_GHDL={'1' if args.install_ghdl else '0'}",
            "--build-arg",
            f"APT_MIRROR={args.apt_mirror}",
            format_host_path_for_docker(REPO_ROOT, eff_bin),
        ]
        proc = subprocess.run(build_cmd, cwd=REPO_ROOT, check=False)
        return proc.returncode

    if args.cmd == "build-sim":
        cfg = SandboxConfig(
            mode="docker",
            image=args.image,
            cpus=args.cpus,
            memory=args.memory,
            docker_bin=args.docker_bin,
        )
        ok, sim_path, msg = build_sim_in_sandbox(
            core_name=args.core,
            cfg=cfg,
            rtl_dir=args.rtl_dir,
            out_dir=args.out_dir,
        )
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1

    if args.cmd == "selftest":
        try:
            rep = run_sandbox_selftest(image=args.image, docker_bin=args.docker_bin)
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] 沙箱自检启动失败: {exc}", file=sys.stderr)
            return 1
        print(f"=== Docker Sandbox Fault-Injection Self-Test ({rep['image']}) ===")
        for c in rep["cases"]:
            tag = "PASS" if c["passed"] else "FAIL"
            vinfo = c["violation_kind"] or f"rc={c['returncode']}"
            print(f"  [{tag}] {c['name']:<22} ({c['wall_s']:>4.2f}s) | {vinfo:<14} | {c['description']}")
            if not c["passed"] and c["failure_detail"]:
                print(f"         -> {c['failure_detail']}")
        print(f"Verdict: {rep['overall_status']} ({rep['passed_count']}/{rep['total_count']})")
        if args.json is not None:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(rep, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
            print(f"[ OK ] 自检报告已写入: {args.json}")
        return 0 if rep["overall_status"] == "PASS" else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
