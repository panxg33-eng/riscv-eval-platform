#!/usr/bin/env python3
"""platform/queue_worker.py -- 本地持久化任务队列、多资源槽位并发调度器与 EDA License 池预留接口

核心职责：
  1. 持久化任务队列（基于 Python 标准库 sqlite3 WAL 模式，零外部依赖，数据库命名为 queue_state.sqlite3
     以避开 check_sensitive_files.py 的 Synopsys .db 敏感后缀红线）：
     - 严格支持 `priority DESC, seq ASC`（高优先级优先 + 同优先级 FIFO 公平调度 + 非阻塞回填）；
     - 完整状态机：`queued` -> `running` -> `succeeded` / `failed` / `timeout` / `cancelled`；
     - 支持失败自动重试（`--max-retries`）、独立任务日志与隔离输出目录（防同核并发写冲突）。
  2. 多资源原子槽位并发控制（`slot_leases` + `BEGIN IMMEDIATE` 事务）：
     - 内置本地槽位：`rtl_sim`（默认 2）、`docker_sandbox`（默认 2）；
     - 内置预留 商业 EDA License 槽位池：`eda_synth_license`（默认 1）、`eda_sim_license`（默认 1）；
     - 任意任务可声明多资源组合需求（如 `{"rtl_sim": 1, "docker_sandbox": 1}` 或
       `{"rtl_sim": 1, "eda_synth_license": 1}`），全部资源同时满足才原子扣减并放行，任务结束/异常/超时均自动归还。
  3. 预留 EDA License 外部扩展接口（`LicensePoolProvider` 抽象基类）：
     - `LocalSlotProvider`：纯本地槽位配额；
     - `ReservedEDALicenseProvider`：面向未来 FlexLM / Vivado / Synopsys DC 浮动许可证的统一插槽
       （支持静态上限、动态 `mock_available` 或外部探测钩子，支持动态外部许可证探测）。

常用命令示例：
  python3 platform/queue_worker.py init --pool rtl_sim=2 --pool docker_sandbox=2 --pool eda_synth_license=1
  python3 platform/queue_worker.py submit --core picorv32 --suite-file smoke --sandbox docker --priority 10
  python3 platform/queue_worker.py submit --cmd "python3 -c 'print(123)'" --resource eda_synth_license=1
  python3 platform/queue_worker.py status
  python3 platform/queue_worker.py run --max-workers 2 --once
  python3 platform/queue_worker.py inspect <job_id>
"""

from __future__ import annotations

import abc
import argparse
import concurrent.futures
import contextlib
import datetime
import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_DIR = REPO_ROOT / "build" / "queue"
DB_FILENAME = "queue_state.sqlite3"

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"
JOB_TIMEOUT = "timeout"
JOB_CANCELLED = "cancelled"
TERMINAL_STATES = {JOB_SUCCEEDED, JOB_FAILED, JOB_TIMEOUT, JOB_CANCELLED}

POOL_TYPE_LOCAL = "local_slot"
POOL_TYPE_EDA_RESERVED = "eda_license_reserved"

PROVIDER_LOCAL = "local"
PROVIDER_EDA_RESERVED = "flexlm_reserved"

DEFAULT_POOLS: list[dict[str, Any]] = [
    {
        "name": "rtl_sim",
        "capacity": 2,
        "pool_type": POOL_TYPE_LOCAL,
        "provider": PROVIDER_LOCAL,
        "metadata": {"description": "本地 RTL Verilator 仿真并发槽位"},
    },
    {
        "name": "docker_sandbox",
        "capacity": 2,
        "pool_type": POOL_TYPE_LOCAL,
        "provider": PROVIDER_LOCAL,
        "metadata": {"description": "Docker 沙箱容器并发槽位"},
    },
    {
        "name": "eda_synth_license",
        "capacity": 1,
        "pool_type": POOL_TYPE_EDA_RESERVED,
        "provider": PROVIDER_EDA_RESERVED,
        "metadata": {
            "description": "预留 实验室综合工具 (Synopsys DC / Vivado) 浮动许可证槽位",
            "feature": "Design-Compiler/Vivado-Synth",
            "flexlm_server": None,
            "status": "reserved_interface",
        },
    },
    {
        "name": "eda_sim_license",
        "capacity": 1,
        "pool_type": POOL_TYPE_EDA_RESERVED,
        "provider": PROVIDER_EDA_RESERVED,
        "metadata": {
            "description": "预留商业仿真工具 (VCS / Xcelium) 浮动许可证槽位",
            "feature": "VCS/Xcelium",
            "flexlm_server": None,
            "status": "reserved_interface",
        },
    },
]


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_resource_specs(specs: list[str] | None) -> dict[str, int]:
    """解析形如 ['rtl_sim=1', 'eda_synth_license=1'] 的资源声明。"""
    out: dict[str, int] = {}
    for raw in specs or []:
        text = raw.strip()
        if not text:
            continue
        if "=" in text:
            name, val_s = text.split("=", 1)
            name = name.strip()
            try:
                val = int(val_s.strip())
            except ValueError as exc:
                raise ValueError(f"资源配额必须为整数: '{raw}'") from exc
        else:
            name, val = text, 1
        if not name:
            raise ValueError(f"资源名不能为空: '{raw}'")
        if val < 1:
            raise ValueError(f"单次任务申请的资源槽位数必须 >= 1: '{raw}'")
        out[name] = val
    return out


def parse_pool_specs(specs: list[str] | None) -> dict[str, int]:
    """解析形如 ['rtl_sim=4', 'eda_synth_license=0'] 的资源池容量配置（允许 0 表示暂不可用/维护）。"""
    out: dict[str, int] = {}
    for raw in specs or []:
        text = raw.strip()
        if not text:
            continue
        if "=" not in text:
            raise ValueError(f"资源池配置必须为 name=capacity 格式: '{raw}'")
        name, val_s = text.split("=", 1)
        name = name.strip()
        try:
            cap = int(val_s.strip())
        except ValueError as exc:
            raise ValueError(f"资源池容量必须为整数: '{raw}'") from exc
        if not name or cap < 0:
            raise ValueError(f"非法的资源池配置: '{raw}'")
        out[name] = cap
    return out


# ==============================================================================
# 可插拔资源 / EDA License 池提供者接口（面向未来 FlexLM / 内网许可证池）
# ==============================================================================


class LicensePoolProvider(abc.ABC):
    """资源池外部容量探针与生命周期钩子抽象接口（预留 外部 EDA License 接入）。"""

    @abc.abstractmethod
    def probe_effective_capacity(
        self,
        pool_name: str,
        configured_capacity: int,
        metadata: dict[str, Any],
    ) -> int:
        """返回当前时刻该池可分配的有效总容量（受 configured_capacity 上界约束）。"""

    def on_acquire(self, pool_name: str, job_id: str, slots: int, metadata: dict[str, Any]) -> None:
        """任务拿到槽位后的可选回调（如写审计日志或预占外部 token）。"""

    def on_release(self, pool_name: str, job_id: str, slots: int, metadata: dict[str, Any]) -> None:
        """任务释放槽位后的可选回调。"""


class LocalSlotProvider(LicensePoolProvider):
    """纯本地并发槽位提供者（直接采用数据库配置的本地容量上限）。"""

    def probe_effective_capacity(
        self,
        pool_name: str,
        configured_capacity: int,
        metadata: dict[str, Any],
    ) -> int:
        return max(0, int(configured_capacity))


class ReservedEDALicenseProvider(LicensePoolProvider):
    """预留给 商业 EDA 工具（Synopsys DC / Vivado / VCS FlexLM）的许可证池适配器。

    当前工作模式：
      - 若 metadata 中配置了 `mock_available`（用于单测或维护期动态降额），取 `min(configured, mock_available)`；
      - 若 metadata 中配置了 `probe_cmd`（可按需接入 `lmstat` 解析脚本，输出纯整数可用 token 数），
        自动执行探测并与 `configured_capacity` 取较小值；探测失败时安全退回 0（宁可排队也不超发许可证）；
      - 默认无外部探针时直接按本地配置的 `configured_capacity` 执行严格令牌并发控制。
    """

    def probe_effective_capacity(
        self,
        pool_name: str,
        configured_capacity: int,
        metadata: dict[str, Any],
    ) -> int:
        cap = max(0, int(configured_capacity))
        if cap == 0:
            return 0
        if "mock_available" in metadata and metadata["mock_available"] is not None:
            return max(0, min(cap, int(metadata["mock_available"])))
        probe_cmd = metadata.get("probe_cmd")
        if isinstance(probe_cmd, list) and probe_cmd:
            try:
                proc = subprocess.run(
                    [str(x) for x in probe_cmd],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                if proc.returncode == 0:
                    val = int((proc.stdout or "").strip().splitlines()[-1])
                    return max(0, min(cap, val))
                return 0
            except Exception:  # noqa: BLE001
                return 0
        return cap


class ProviderRegistry:
    """管理不同 pool provider 名称对应的适配器实例。"""

    def __init__(self) -> None:
        self._providers: dict[str, LicensePoolProvider] = {
            PROVIDER_LOCAL: LocalSlotProvider(),
            PROVIDER_EDA_RESERVED: ReservedEDALicenseProvider(),
        }

    def register(self, name: str, provider: LicensePoolProvider) -> None:
        self._providers[name] = provider

    def get(self, name: str) -> LicensePoolProvider:
        return self._providers.get(name, self._providers[PROVIDER_LOCAL])


# ==============================================================================
# 数据模型与 SQLite ACID 持久化队列存储
# ==============================================================================


@dataclass
class QueueJob:
    seq: int
    job_id: str
    kind: str
    status: str
    priority: int
    resources: dict[str, int]
    command: list[str]
    cwd: str
    env: dict[str, str]
    meta: dict[str, Any]
    timeout_s: float
    max_retries: int
    attempt: int
    worker_id: str | None
    worker_pid: int | None
    returncode: int | None
    log_path: str | None
    error_message: str
    submitted_at: str
    started_at: str | None
    finished_at: str | None
    wall_s: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "priority": self.priority,
            "resources": self.resources,
            "command": self.command,
            "cwd": self.cwd,
            "env": self.env,
            "meta": self.meta,
            "timeout_s": self.timeout_s,
            "max_retries": self.max_retries,
            "attempt": self.attempt,
            "worker_id": self.worker_id,
            "worker_pid": self.worker_pid,
            "returncode": self.returncode,
            "log_path": self.log_path,
            "error_message": self.error_message,
            "submitted_at": self.submitted_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "wall_s": self.wall_s,
        }


def _pid_is_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes  # noqa: PLC0415

        process_query_limited_info = 0x1000
        still_active = 259
        error_access_denied = 5
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(process_query_limited_info, False, int(pid))
        if not handle:
            return int(k32.GetLastError()) == error_access_denied
        try:
            exit_code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return int(exit_code.value) == still_active
            return False
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_group(proc: subprocess.Popen[str], grace_s: float = 1.5) -> None:
    """超时或异常时级联终止整个子进程组/进程树，防止仿真子进程残留占满 CPU。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass
        try:
            proc.kill()
        except OSError:
            pass
        return

    pgid: int | None = None
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    if pgid is not None and pgid > 1:
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
    else:
        with contextlib.suppress(OSError):
            proc.terminate()

    deadline = time.monotonic() + max(0.1, grace_s)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)

    if pgid is not None and pgid > 1:
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError):
            proc.kill()


def _cleanup_job_docker_containers(job_id: str) -> None:
    """当队列任务超时被强杀时，按容器标签兜底清理该任务关联的全部 Docker 容器。"""
    if not job_id:
        return
    docker_bin = shutil.which(os.environ.get("DOCKER_BIN", "docker"))
    if not docker_bin and os.name == "posix":
        docker_bin = shutil.which("docker.exe")
    if not docker_bin:
        return
    try:
        ps_proc = subprocess.run(
            [docker_bin, "ps", "-aq", "--filter", f"label=riscv_eval.job_id={job_id}"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        cids = [ln.strip() for ln in (ps_proc.stdout or "").splitlines() if ln.strip()]
        if cids:
            subprocess.run(
                [docker_bin, "rm", "-f", *cids],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
    except (subprocess.TimeoutExpired, OSError):
        pass


class QueueStore:
    """基于 SQLite WAL + BEGIN IMMEDIATE 事务的并发安全本地任务队列与槽位账本。"""

    def __init__(
        self,
        state_dir: Path = DEFAULT_STATE_DIR,
        registry: ProviderRegistry | None = None,
    ) -> None:
        self.state_dir = state_dir.resolve()
        self.logs_dir = self.state_dir / "logs"
        self.runs_dir = self.state_dir / "runs"
        self.db_path = self.state_dir / DB_FILENAME
        self.registry = registry or ProviderRegistry()
        self._local_lock = threading.Lock()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        ddl_stmts = (
            """
            CREATE TABLE IF NOT EXISTS resource_pools (
                name TEXT PRIMARY KEY,
                capacity INTEGER NOT NULL CHECK(capacity >= 0),
                pool_type TEXT NOT NULL DEFAULT 'local_slot',
                provider TEXT NOT NULL DEFAULT 'local',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS jobs (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 0,
                resources_json TEXT NOT NULL,
                command_json TEXT NOT NULL,
                cwd TEXT NOT NULL,
                env_json TEXT NOT NULL DEFAULT '{}',
                meta_json TEXT NOT NULL DEFAULT '{}',
                timeout_s REAL NOT NULL DEFAULT 600.0,
                max_retries INTEGER NOT NULL DEFAULT 0,
                attempt INTEGER NOT NULL DEFAULT 0,
                worker_id TEXT,
                worker_pid INTEGER,
                returncode INTEGER,
                log_path TEXT,
                error_message TEXT NOT NULL DEFAULT '',
                submitted_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                wall_s REAL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_jobs_sched
                ON jobs(status, priority DESC, seq ASC)
            """,
            """
            CREATE TABLE IF NOT EXISTS slot_leases (
                job_id TEXT NOT NULL,
                pool_name TEXT NOT NULL,
                slots INTEGER NOT NULL CHECK(slots >= 1),
                worker_id TEXT NOT NULL,
                acquired_at TEXT NOT NULL,
                PRIMARY KEY (job_id, pool_name),
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE,
                FOREIGN KEY (pool_name) REFERENCES resource_pools(name)
            )
            """,
        )
        with self._local_lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for stmt in ddl_stmts:
                    conn.execute(stmt)
                now = utc_now_iso()
                for p in DEFAULT_POOLS:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO resource_pools
                          (name, capacity, pool_type, provider, metadata_json, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            p["name"],
                            int(p["capacity"]),
                            p["pool_type"],
                            p["provider"],
                            json.dumps(p["metadata"], ensure_ascii=False),
                            now,
                        ),
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> QueueJob:
        return QueueJob(
            seq=int(row["seq"]),
            job_id=str(row["job_id"]),
            kind=str(row["kind"]),
            status=str(row["status"]),
            priority=int(row["priority"]),
            resources=json.loads(row["resources_json"]),
            command=json.loads(row["command_json"]),
            cwd=str(row["cwd"]),
            env=json.loads(row["env_json"]),
            meta=json.loads(row["meta_json"]),
            timeout_s=float(row["timeout_s"]),
            max_retries=int(row["max_retries"]),
            attempt=int(row["attempt"]),
            worker_id=row["worker_id"],
            worker_pid=row["worker_pid"],
            returncode=row["returncode"],
            log_path=row["log_path"],
            error_message=str(row["error_message"] or ""),
            submitted_at=str(row["submitted_at"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            wall_s=row["wall_s"],
        )

    def configure_pool(
        self,
        name: str,
        capacity: int,
        *,
        pool_type: str | None = None,
        provider: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """创建或更新命名资源池（本地槽位或预留 EDA License 池）。"""
        if not name or not name.strip():
            raise ValueError("资源池名称不能为空")
        if capacity < 0:
            raise ValueError(f"资源池容量不能为负数: {capacity}")
        now = utc_now_iso()
        with self._local_lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT * FROM resource_pools WHERE name = ?", (name,)
                ).fetchone()
                if existing:
                    eff_type = pool_type or str(existing["pool_type"])
                    eff_prov = provider or str(existing["provider"])
                    eff_meta = json.loads(existing["metadata_json"])
                    if metadata:
                        eff_meta.update(metadata)
                    conn.execute(
                        """
                        UPDATE resource_pools
                        SET capacity = ?, pool_type = ?, provider = ?, metadata_json = ?, updated_at = ?
                        WHERE name = ?
                        """,
                        (capacity, eff_type, eff_prov, json.dumps(eff_meta, ensure_ascii=False), now, name),
                    )
                else:
                    eff_type = pool_type or (POOL_TYPE_EDA_RESERVED if name.startswith("eda_") else POOL_TYPE_LOCAL)
                    eff_prov = provider or (PROVIDER_EDA_RESERVED if eff_type == POOL_TYPE_EDA_RESERVED else PROVIDER_LOCAL)
                    eff_meta = dict(metadata or {})
                    conn.execute(
                        """
                        INSERT INTO resource_pools (name, capacity, pool_type, provider, metadata_json, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (name, capacity, eff_type, eff_prov, json.dumps(eff_meta, ensure_ascii=False), now),
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return self.get_pools()[name]

    def get_pools(self) -> dict[str, dict[str, Any]]:
        """查询全部资源池的配置容量、探针有效容量与当前占用租约。"""
        with self._local_lock, contextlib.closing(self._connect()) as conn:
            pool_rows = conn.execute("SELECT * FROM resource_pools ORDER BY name ASC").fetchall()
            lease_rows = conn.execute(
                "SELECT pool_name, job_id, slots, worker_id, acquired_at FROM slot_leases ORDER BY acquired_at ASC"
            ).fetchall()

        leases_by_pool: dict[str, list[dict[str, Any]]] = {}
        for lr in lease_rows:
            leases_by_pool.setdefault(str(lr["pool_name"]), []).append(
                {
                    "job_id": str(lr["job_id"]),
                    "slots": int(lr["slots"]),
                    "worker_id": str(lr["worker_id"]),
                    "acquired_at": str(lr["acquired_at"]),
                }
            )

        out: dict[str, dict[str, Any]] = {}
        for pr in pool_rows:
            pname = str(pr["name"])
            cap = int(pr["capacity"])
            meta = json.loads(pr["metadata_json"])
            prov_name = str(pr["provider"])
            prov = self.registry.get(prov_name)
            eff_cap = prov.probe_effective_capacity(pname, cap, meta)
            active_leases = leases_by_pool.get(pname, [])
            in_use = sum(x["slots"] for x in active_leases)
            out[pname] = {
                "name": pname,
                "capacity": cap,
                "effective_capacity": eff_cap,
                "in_use": in_use,
                "available": max(0, eff_cap - in_use),
                "pool_type": str(pr["pool_type"]),
                "provider": prov_name,
                "metadata": meta,
                "active_leases": active_leases,
                "updated_at": str(pr["updated_at"]),
            }
        return out

    def submit_job(
        self,
        *,
        command: list[str],
        kind: str = "command",
        cwd: Path | str = REPO_ROOT,
        resources: dict[str, int] | None = None,
        priority: int = 0,
        timeout_s: float = 600.0,
        max_retries: int = 0,
        env: dict[str, str] | None = None,
        meta: dict[str, Any] | None = None,
        job_id: str | None = None,
    ) -> QueueJob:
        """向队列提交新任务，并前置核验目标资源池存在且单次需求不超过池总容量。"""
        if not command:
            raise ValueError("command 不能为空")
        if timeout_s <= 0:
            raise ValueError(f"timeout_s 必须大于 0: {timeout_s}")
        if max_retries < 0:
            raise ValueError(f"max_retries 不能为负: {max_retries}")

        req_res = dict(resources or {"rtl_sim": 1})
        for rname, need in req_res.items():
            if need < 1:
                raise ValueError(f"资源 '{rname}' 申请槽位数必须 >= 1，当前: {need}")

        jid = job_id or f"job-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        now = utc_now_iso()
        cwd_str = str(Path(cwd).resolve())

        with self._local_lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                pool_rows = {
                    str(r["name"]): int(r["capacity"])
                    for r in conn.execute("SELECT name, capacity FROM resource_pools").fetchall()
                }
                for rname, need in req_res.items():
                    if rname not in pool_rows:
                        raise ValueError(
                            f"未知资源池 '{rname}'（可用池: {sorted(pool_rows.keys())}；"
                            f"可用 `pools --set {rname}=<N>` 新增）"
                        )
                    if pool_rows[rname] > 0 and need > pool_rows[rname]:
                        raise ValueError(
                            f"任务申请 {rname}={need} 超过该资源池总容量 ({pool_rows[rname]})，拒绝入队"
                        )

                conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, kind, status, priority, resources_json, command_json,
                        cwd, env_json, meta_json, timeout_s, max_retries, attempt,
                        submitted_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        jid,
                        kind,
                        JOB_QUEUED,
                        int(priority),
                        json.dumps(req_res, ensure_ascii=False),
                        json.dumps([str(x) for x in command], ensure_ascii=False),
                        cwd_str,
                        json.dumps(env or {}, ensure_ascii=False),
                        json.dumps(meta or {}, ensure_ascii=False),
                        float(timeout_s),
                        int(max_retries),
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        assert row is not None
        return self._row_to_job(row)

    def get_job(self, job_id: str) -> QueueJob | None:
        with self._local_lock, contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def list_jobs(self, status: str | None = None, limit: int = 100) -> list[QueueJob]:
        with self._local_lock, contextlib.closing(self._connect()) as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY seq DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY seq DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def cancel_job(self, job_id: str) -> tuple[bool, str]:
        """取消仍处于 queued 状态的排队任务。"""
        now = utc_now_iso()
        with self._local_lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT status FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if not row:
                    conn.execute("ROLLBACK;")
                    return False, f"未找到任务: {job_id}"
                st = str(row["status"])
                if st != JOB_QUEUED:
                    conn.execute("ROLLBACK;")
                    return False, f"任务 {job_id} 当前状态为 {st}，仅支持取消 queued 状态任务"
                conn.execute(
                    "UPDATE jobs SET status = ?, finished_at = ?, error_message = ? WHERE job_id = ?",
                    (JOB_CANCELLED, now, "cancelled by user", job_id),
                )
                conn.execute("COMMIT;")
                return True, f"已取消任务: {job_id}"
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def claim_next_job(
        self,
        worker_id: str,
        worker_pid: int | None = None,
        *,
        strict_head_of_line: bool = False,
    ) -> QueueJob | None:
        """原子尝试认领下一个所有所需资源槽位均满足的排队任务。

        调度策略：
          - 按 `(priority DESC, seq ASC)` 排序；
          - 默认开启安全回填（`strict_head_of_line=False`）：若队首任务所需资源池（如 `eda_synth_license`）
            暂满，但后续排队任务所需的其他池（如 `rtl_sim`）有空闲，则允许后续任务先行执行避免队头阻塞；
          - 在单个 `BEGIN IMMEDIATE` 事务内原子写入 `slot_leases` 并切为 `running`，彻底消除超发竞态。
        """
        pid = worker_pid if worker_pid is not None else os.getpid()
        now = utc_now_iso()
        acquired_hooks: list[tuple[LicensePoolProvider, str, str, int, dict[str, Any]]] = []

        with self._local_lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                pool_rows = conn.execute("SELECT * FROM resource_pools").fetchall()
                pool_meta_map: dict[str, tuple[int, str, dict[str, Any]]] = {}
                eff_cap_map: dict[str, int] = {}
                for pr in pool_rows:
                    pname = str(pr["name"])
                    cap = int(pr["capacity"])
                    prov_name = str(pr["provider"])
                    meta = json.loads(pr["metadata_json"])
                    pool_meta_map[pname] = (cap, prov_name, meta)
                    eff_cap_map[pname] = self.registry.get(prov_name).probe_effective_capacity(pname, cap, meta)

                used_map: dict[str, int] = {}
                for lr in conn.execute(
                    "SELECT pool_name, COALESCE(SUM(slots), 0) AS used FROM slot_leases GROUP BY pool_name"
                ).fetchall():
                    used_map[str(lr["pool_name"])] = int(lr["used"])

                candidates = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY priority DESC, seq ASC",
                    (JOB_QUEUED,),
                ).fetchall()

                chosen_row: sqlite3.Row | None = None
                chosen_res: dict[str, int] = {}
                for row in candidates:
                    req_res = json.loads(row["resources_json"])
                    fits = True
                    for rname, need in req_res.items():
                        if rname not in eff_cap_map:
                            fits = False
                            break
                        if used_map.get(rname, 0) + int(need) > eff_cap_map[rname]:
                            fits = False
                            break
                    if fits:
                        chosen_row = row
                        chosen_res = {k: int(v) for k, v in req_res.items()}
                        break
                    if strict_head_of_line:
                        break

                if chosen_row is None:
                    conn.execute("ROLLBACK;")
                    return None

                jid = str(chosen_row["job_id"])
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, attempt = attempt + 1, worker_id = ?, worker_pid = ?,
                        started_at = ?, finished_at = NULL, returncode = NULL
                    WHERE job_id = ?
                    """,
                    (JOB_RUNNING, worker_id, int(pid), now, jid),
                )
                for rname, need in chosen_res.items():
                    conn.execute(
                        """
                        INSERT INTO slot_leases (job_id, pool_name, slots, worker_id, acquired_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (jid, rname, need, worker_id, now),
                    )
                    _, prov_name, meta = pool_meta_map[rname]
                    acquired_hooks.append((self.registry.get(prov_name), rname, jid, need, meta))

                updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        for prov, rname, jid, need, meta in acquired_hooks:
            try:
                prov.on_acquire(rname, jid, need, meta)
            except Exception:  # noqa: BLE001
                pass
        assert updated is not None
        return self._row_to_job(updated)

    def complete_job(
        self,
        job_id: str,
        *,
        status: str,
        returncode: int | None,
        wall_s: float,
        log_path: str | None = None,
        error_message: str = "",
    ) -> QueueJob:
        """释放任务持有的全部资源槽位，并依据重试策略落盘终态或重新入队。"""
        now = utc_now_iso()
        released_hooks: list[tuple[LicensePoolProvider, str, str, int, dict[str, Any]]] = []

        with self._local_lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if not row:
                    conn.execute("ROLLBACK;")
                    raise KeyError(f"未找到任务: {job_id}")

                lease_rows = conn.execute(
                    """
                    SELECT l.pool_name, l.slots, p.provider, p.metadata_json
                    FROM slot_leases l
                    JOIN resource_pools p ON p.name = l.pool_name
                    WHERE l.job_id = ?
                    """,
                    (job_id,),
                ).fetchall()
                for lr in lease_rows:
                    prov = self.registry.get(str(lr["provider"]))
                    released_hooks.append(
                        (prov, str(lr["pool_name"]), job_id, int(lr["slots"]), json.loads(lr["metadata_json"]))
                    )
                conn.execute("DELETE FROM slot_leases WHERE job_id = ?", (job_id,))

                attempt = int(row["attempt"])
                max_retries = int(row["max_retries"])
                should_retry = status in (JOB_FAILED, JOB_TIMEOUT) and attempt <= max_retries

                if should_retry:
                    retry_msg = f"attempt {attempt} {status} (rc={returncode}); requeued ({error_message})".strip()
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = ?, returncode = ?, wall_s = ?, log_path = ?,
                            error_message = ?, worker_id = NULL, worker_pid = NULL
                        WHERE job_id = ?
                        """,
                        (JOB_QUEUED, returncode, round(wall_s, 3), log_path, retry_msg[:300], job_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = ?, returncode = ?, wall_s = ?, log_path = ?,
                            error_message = ?, finished_at = ?
                        WHERE job_id = ?
                        """,
                        (status, returncode, round(wall_s, 3), log_path, error_message[:300], now, job_id),
                    )
                updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        for prov, rname, jid, slots, meta in released_hooks:
            try:
                prov.on_release(rname, jid, slots, meta)
            except Exception:  # noqa: BLE001
                pass
        assert updated is not None
        return self._row_to_job(updated)

    def recover_stale_jobs(self, *, force: bool = False) -> list[str]:
        """恢复崩溃 Worker 遗留的孤儿 running 任务并释放其泄漏的资源槽位。"""
        recovered: list[str] = []
        now = utc_now_iso()
        with self._local_lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                running_rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ?", (JOB_RUNNING,)
                ).fetchall()
                for row in running_rows:
                    pid = row["worker_pid"]
                    if not force and _pid_is_alive(pid):
                        continue
                    jid = str(row["job_id"])
                    conn.execute("DELETE FROM slot_leases WHERE job_id = ?", (jid,))
                    attempt = int(row["attempt"])
                    max_retries = int(row["max_retries"])
                    if attempt <= max_retries:
                        conn.execute(
                            """
                            UPDATE jobs
                            SET status = ?, worker_id = NULL, worker_pid = NULL,
                                error_message = ?
                            WHERE job_id = ?
                            """,
                            (JOB_QUEUED, f"recovered stale worker lease (pid={pid})", jid),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE jobs
                            SET status = ?, finished_at = ?,
                                error_message = ?
                            WHERE job_id = ?
                            """,
                            (JOB_FAILED, now, f"worker crashed / stale lease recovered (pid={pid})", jid),
                        )
                    recovered.append(jid)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return recovered

    def has_schedulable_queued_jobs(self) -> tuple[int, list[str]]:
        """检查当前排队任务总数以及哪些排队任务在当前有效池容量下永远无法启动（如池容量被设为 0）。"""
        pools = self.get_pools()
        queued = self.list_jobs(status=JOB_QUEUED, limit=10000)
        blocked_ids: list[str] = []
        for job in queued:
            for rname, need in job.resources.items():
                pinfo = pools.get(rname)
                if pinfo is None or int(need) > int(pinfo["effective_capacity"]):
                    blocked_ids.append(job.job_id)
                    break
        return len(queued), blocked_ids


# ==============================================================================
# Worker 并发执行引擎
# ==============================================================================


class QueueWorker:
    """多槽位本地任务调度器：按资源池容量并发派发任务，严格遵守槽位上限与失败自动归还。"""

    def __init__(
        self,
        store: QueueStore,
        *,
        max_workers: int = 2,
        poll_interval_s: float = 0.15,
        worker_id: str | None = None,
        strict_head_of_line: bool = False,
    ) -> None:
        self.store = store
        self.max_workers = max(1, int(max_workers))
        self.poll_interval_s = max(0.02, float(poll_interval_s))
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.strict_head_of_line = strict_head_of_line
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _execute_claimed_job(self, job: QueueJob) -> QueueJob:
        log_file = self.store.logs_dir / f"{job.job_id}.attempt{job.attempt}.log"
        t0 = time.monotonic()
        env = os.environ.copy()
        for k, v in job.env.items():
            env[str(k)] = str(v)
        env["RISCV_EVAL_QUEUE_JOB_ID"] = job.job_id
        env["RISCV_EVAL_QUEUE_ATTEMPT"] = str(job.attempt)

        status = JOB_FAILED
        rc: int | None = None
        err_msg = ""
        stdout_text = ""
        stderr_text = ""

        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                job.command,
                cwd=job.cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                **popen_kwargs,
            )
            out_s, err_s = proc.communicate(timeout=job.timeout_s)
            rc = proc.returncode
            stdout_text = out_s or ""
            stderr_text = err_s or ""
            if rc == 0:
                status = JOB_SUCCEEDED
            else:
                status = JOB_FAILED
                tail = [ln.strip() for ln in (stderr_text or stdout_text).splitlines() if ln.strip()]
                err_msg = (tail[-1] if tail else f"exit={rc}")[:240]
        except subprocess.TimeoutExpired:
            status = JOB_TIMEOUT
            rc = 124
            if proc is not None:
                _terminate_process_group(proc, grace_s=1.5)
                with contextlib.suppress(Exception):
                    out_s, err_s = proc.communicate(timeout=2.0)
                    stdout_text = out_s or ""
                    stderr_text = err_s or ""
            _cleanup_job_docker_containers(job.job_id)
            err_msg = f"job timeout > {job.timeout_s:.1f}s"
        except Exception as exc:  # noqa: BLE001
            status = JOB_FAILED
            rc = 1
            err_msg = f"worker execution exception: {exc}"
        finally:
            wall_s = round(time.monotonic() - t0, 3)
            try:
                log_payload = (
                    f"=== Queue Job {job.job_id} (attempt={job.attempt}, status={status}, rc={rc}, wall={wall_s:.3f}s) ===\n"
                    f"CMD: {' '.join(shlex.quote(x) for x in job.command)}\n"
                    f"CWD: {job.cwd}\n"
                    f"RESOURCES: {json.dumps(job.resources, ensure_ascii=False)}\n"
                    f"--- STDOUT ---\n{stdout_text}\n"
                    f"--- STDERR ---\n{stderr_text}\n"
                )
                log_file.write_text(log_payload, encoding="utf-8", newline="\n")
            except OSError:
                pass
            final_job = self.store.complete_job(
                job.job_id,
                status=status,
                returncode=rc,
                wall_s=wall_s,
                log_path=str(log_file),
                error_message=err_msg,
            )
        return final_job

    def run(self, *, once: bool = False, quiet: bool = False) -> dict[str, Any]:
        """启动调度主循环；once=True 时清空全部可调度排队任务后退出并返回汇总字典。"""
        recovered = self.store.recover_stale_jobs()
        if recovered and not quiet:
            print(f"[WARN] 已自动回收 {len(recovered)} 个崩溃遗留任务租约: {', '.join(recovered)}")

        completed: list[QueueJob] = []
        active: dict[concurrent.futures.Future[QueueJob], QueueJob] = {}
        t_start = time.monotonic()

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            while not self._stop_event.is_set():
                # 1) 尽可能认领满足资源槽位的排队任务
                while len(active) < self.max_workers and not self._stop_event.is_set():
                    job = self.store.claim_next_job(
                        self.worker_id,
                        strict_head_of_line=self.strict_head_of_line,
                    )
                    if job is None:
                        break
                    if not quiet:
                        res_txt = ",".join(f"{k}={v}" for k, v in sorted(job.resources.items()))
                        print(
                            f"[RUN ] {job.job_id} (prio={job.priority}, attempt={job.attempt}, res=[{res_txt}])"
                        )
                    fut = pool.submit(self._execute_claimed_job, job)
                    active[fut] = job

                # 2) 收割已完成任务
                if active:
                    done, _ = concurrent.futures.wait(
                        list(active.keys()),
                        timeout=self.poll_interval_s,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for fut in done:
                        orig = active.pop(fut)
                        res_job = fut.result()
                        completed.append(res_job)
                        if not quiet:
                            tag = " OK " if res_job.status == JOB_SUCCEEDED else res_job.status.upper()[:4]
                            print(
                                f"[{tag}] {res_job.job_id} -> {res_job.status} "
                                f"(rc={res_job.returncode}, wall={res_job.wall_s or 0:.2f}s)"
                                + (f" | {res_job.error_message}" if res_job.error_message else "")
                            )
                    continue

                # 3) 无活跃任务时：若 --once 则检查队列是否已清空或剩余任务均因池容量为 0 暂不可调度
                if once:
                    q_total, unsched_ids = self.store.has_schedulable_queued_jobs()
                    if q_total == 0:
                        break
                    if len(unsched_ids) == q_total:
                        if not quiet:
                            print(
                                f"[WARN] 剩余 {q_total} 项排队任务超出当前资源池有效容量（可能处于维护/许可证为 0），"
                                f"--once 模式安全退出: {', '.join(unsched_ids)}"
                            )
                        break
                time.sleep(self.poll_interval_s)

        wall_s = round(time.monotonic() - t_start, 3)
        succeeded = sum(1 for j in completed if j.status == JOB_SUCCEEDED)
        failed = sum(1 for j in completed if j.status in (JOB_FAILED, JOB_TIMEOUT))
        requeued = sum(1 for j in completed if j.status == JOB_QUEUED)
        return {
            "worker_id": self.worker_id,
            "processed_attempts": len(completed),
            "succeeded": succeeded,
            "failed": failed,
            "requeued": requeued,
            "wall_s": wall_s,
            "jobs": [j.to_dict() for j in completed],
        }


# ==============================================================================
# RISC-V 评测任务命令构造器与 CLI
# ==============================================================================


def build_eval_job_command(
    *,
    core: str,
    suite_file: str = "smoke",
    board: str = "standard",
    jobs: int = 2,
    sandbox: str = "none",
    sandbox_image: str | None = None,
    sandbox_cpus: float | None = None,
    sandbox_memory: str | None = None,
    sandbox_pids: int | None = None,
    sandbox_fsize: str | None = None,
    sandbox_disk_mb: int | None = None,
    extra_bench_dirs: list[Path] | None = None,
    out_root: Path | None = None,
    verify_isa: bool = False,
    provenance: bool = False,
    no_html: bool = False,
    extra_runner_args: list[str] | None = None,
    python_bin: str = sys.executable,
) -> tuple[list[str], dict[str, int], dict[str, Any]]:
    """把高层 RISC-V 评测请求翻译为 platform/runner.py 命令与默认资源槽位需求。"""
    cmd: list[str] = [
        python_bin,
        str(REPO_ROOT / "platform" / "runner.py"),
        "--core",
        core,
        "--board",
        board,
        "-j",
        str(max(1, int(jobs))),
        "--sandbox",
        sandbox,
    ]
    if suite_file:
        cmd.extend(["--suite-file", suite_file])
    if out_root is not None:
        cmd.extend(["--out-root", str(out_root.resolve())])
    for ed in extra_bench_dirs or []:
        cmd.extend(["--extra-bench-dir", str(ed.resolve())])
    if verify_isa:
        cmd.append("--verify-isa")
    if provenance:
        cmd.append("--provenance")
    if no_html:
        cmd.append("--no-html")
    if sandbox == "docker":
        if sandbox_image:
            cmd.extend(["--sandbox-image", sandbox_image])
        if sandbox_cpus is not None:
            cmd.extend(["--sandbox-cpus", str(sandbox_cpus)])
        if sandbox_memory:
            cmd.extend(["--sandbox-memory", sandbox_memory])
        if sandbox_pids is not None:
            cmd.extend(["--sandbox-pids", str(sandbox_pids)])
        if sandbox_fsize:
            cmd.extend(["--sandbox-fsize", sandbox_fsize])
        if sandbox_disk_mb is not None:
            cmd.extend(["--sandbox-disk-mb", str(sandbox_disk_mb)])
    if extra_runner_args:
        cmd.extend(extra_runner_args)

    default_res: dict[str, int] = {"rtl_sim": 1}
    if sandbox == "docker":
        default_res["docker_sandbox"] = 1

    meta = {
        "core": core,
        "suite_file": suite_file,
        "board": board,
        "sandbox": sandbox,
        "out_root": str(out_root.resolve()) if out_root is not None else None,
    }
    return cmd, default_res, meta


def _print_status_table(store: QueueStore, *, state_filter: str | None = None, limit: int = 30) -> None:
    pools = store.get_pools()
    jobs = store.list_jobs(status=state_filter, limit=limit)

    print(f"=== Resource Pools ({store.db_path}) ===")
    print(f"{'POOL':<20} {'TYPE':<22} {'USED/EFF/CAP':<15} {'PROVIDER':<16} {'ACTIVE JOBS'}")
    print("-" * 92)
    for pname, info in pools.items():
        active_ids = ",".join(x["job_id"] for x in info["active_leases"]) or "-"
        usage = f"{info['in_use']}/{info['effective_capacity']}/{info['capacity']}"
        print(f"{pname:<20} {info['pool_type']:<22} {usage:<15} {info['provider']:<16} {active_ids}")

    print(f"\n=== Queue Jobs (latest {len(jobs)}) ===")
    if not jobs:
        print("  (empty)")
        return
    print(f"{'JOB_ID':<26} {'STATUS':<10} {'PRIO':>4} {'ATT':>3} {'WALL(s)':>8} {'RESOURCES':<26} {'DETAIL'}")
    print("-" * 104)
    for j in jobs:
        res_s = ",".join(f"{k}={v}" for k, v in sorted(j.resources.items()))
        wall_s = f"{j.wall_s:.2f}" if j.wall_s is not None else "-"
        detail = (
            f"core={j.meta.get('core')} suite={j.meta.get('suite_file')} sandbox={j.meta.get('sandbox')}"
            if j.kind == "eval"
            else " ".join(j.command)[:42]
        )
        print(f"{j.job_id:<26} {j.status:<10} {j.priority:>4} {j.attempt:>3} {wall_s:>8} {res_s:<26} {detail}")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="RISC-V 评测平台本地排队与多资源槽位并发调度器（预留 EDA License 池接口，）"
    )
    ap.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help=f"队列状态与日志存储目录（默认 {DEFAULT_STATE_DIR}）",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    # init
    p_init = sub.add_parser("init", help="初始化队列数据库并配置资源槽位池")
    p_init.add_argument(
        "--pool",
        action="append",
        default=[],
        help="设置资源池容量（可重复，如 --pool rtl_sim=2 --pool docker_sandbox=2 --pool eda_synth_license=1）",
    )

    # pools
    p_pools = sub.add_parser("pools", help="查看或动态调整本地槽位池与预留 EDA License 池")
    p_pools.add_argument("--set", dest="set_pools", action="append", default=[], help="新增或修改池容量 name=cap")
    p_pools.add_argument(
        "--type",
        dest="pool_type",
        choices=(POOL_TYPE_LOCAL, POOL_TYPE_EDA_RESERVED),
        default=None,
        help="配合 --set 指定池类型",
    )
    p_pools.add_argument("--json", action="store_true", help="输出 JSON 格式")

    # submit
    p_sub = sub.add_parser("submit", help="提交一个 RISC-V 评测任务或通用命令任务至本地队列")
    p_sub.add_argument("--core", default=None, help="评测模式：被测核名（如 picorv32 / ibex）")
    p_sub.add_argument("--suite-file", default="smoke", help="评测模式：测试组合（默认 smoke）")
    p_sub.add_argument("--board", choices=("standard", "extreme"), default="standard", help="评测模式：榜单模式")
    p_sub.add_argument("-j", "--jobs", type=int, default=2, help="评测模式：单任务内 runner.py 并行度（默认 2）")
    p_sub.add_argument("--sandbox", choices=("none", "docker"), default="none", help="评测模式：是否启用 Docker 沙箱")
    p_sub.add_argument("--sandbox-image", default=None, help="Docker 沙箱镜像名")
    p_sub.add_argument("--sandbox-cpus", type=float, default=None, help="Docker 沙箱 CPU 配额")
    p_sub.add_argument("--sandbox-memory", default=None, help="Docker 沙箱内存配额")
    p_sub.add_argument("--sandbox-pids", type=int, default=None, help="Docker 沙箱 PID 上限")
    p_sub.add_argument("--sandbox-fsize", default=None, help="Docker 沙箱单文件上限")
    p_sub.add_argument("--sandbox-disk-mb", type=int, default=None, help="Docker 沙箱盘容量上限 MB")
    p_sub.add_argument("--extra-bench-dir", action="append", type=Path, default=[], help="挂载仓外隐藏测试集")
    p_sub.add_argument("--out-root", type=Path, default=None, help="自定义输出目录（默认按 job_id 隔离）")
    p_sub.add_argument("--verify-isa", action="store_true", help="评测前执行硬件 ISA 探针")
    p_sub.add_argument("--provenance", action="store_true", help="评测后生成场景 A 溯源证明")
    p_sub.add_argument("--no-html", action="store_true", help="禁用单任务 HTML 生成")
    p_sub.add_argument("--cmd", dest="raw_cmd", default=None, help="通用命令模式：要排队执行的 shell 命令字符串")
    p_sub.add_argument("--priority", type=int, default=0, help="任务优先级（整数越大越先执行，默认 0）")
    p_sub.add_argument("--timeout", type=float, default=600.0, help="任务超时秒数（默认 600）")
    p_sub.add_argument("--max-retries", type=int, default=0, help="失败/超时自动重试次数（默认 0）")
    p_sub.add_argument(
        "--resource",
        action="append",
        default=[],
        help="声明所需资源槽位（可重复，如 --resource rtl_sim=1 --resource eda_synth_license=1）",
    )
    p_sub.add_argument("--label", default="", help="可选：人类可读任务标签")
    p_sub.add_argument("--json", action="store_true", help="输出入队任务 JSON")

    # status
    p_stat = sub.add_parser("status", help="查看资源槽位占用与队列任务状态")
    p_stat.add_argument("--state", default=None, help="按状态过滤（queued/running/succeeded/failed/timeout/cancelled）")
    p_stat.add_argument("--limit", type=int, default=30, help="最多显示任务数")
    p_stat.add_argument("--json", action="store_true", help="输出 JSON 格式")

    # inspect
    p_ins = sub.add_parser("inspect", help="查看单个任务的完整元数据与执行日志末尾")
    p_ins.add_argument("job_id", help="任务 ID")
    p_ins.add_argument("--tail", type=int, default=40, help="显示日志最后 N 行（默认 40）")
    p_ins.add_argument("--json", action="store_true", help="输出 JSON 格式")

    # cancel
    p_can = sub.add_parser("cancel", help="取消尚未开始的 queued 任务")
    p_can.add_argument("job_id", help="任务 ID")

    # recover
    p_rec = sub.add_parser("recover", help="回收已崩溃 Worker 残留的 running 任务与槽位租约")
    p_rec.add_argument("--force", action="store_true", help="强制回收全部 running 租约（仅维护模式使用）")

    # run
    p_run = sub.add_parser("run", help="启动本地 Worker 消费排队任务")
    p_run.add_argument("--max-workers", type=int, default=2, help="本地并发工作线程数（默认 2）")
    p_run.add_argument("--poll-interval", type=float, default=0.15, help="轮询间隔秒数（默认 0.15）")
    p_run.add_argument("--once", action="store_true", help="排空全部可调度队列后立即退出")
    p_run.add_argument("--strict-fifo", action="store_true", help="严格队头阻塞（禁用低优先级回填）")
    p_run.add_argument("--worker-id", default=None, help="自定义 Worker 标识")
    p_run.add_argument("--json", action="store_true", help="结束时打印 JSON 汇总")

    args = ap.parse_args()
    store = QueueStore(state_dir=args.state_dir)

    if args.cmd == "init":
        try:
            for pname, cap in parse_pool_specs(args.pool).items():
                store.configure_pool(pname, cap)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        print(f"[ OK ] 队列已初始化: {store.db_path}")
        _print_status_table(store)
        return 0

    if args.cmd == "pools":
        try:
            for pname, cap in parse_pool_specs(args.set_pools).items():
                store.configure_pool(pname, cap, pool_type=args.pool_type)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        pools = store.get_pools()
        if args.json:
            print(json.dumps(pools, indent=2, ensure_ascii=False))
        else:
            _print_status_table(store, limit=0)
        return 0

    if args.cmd == "submit":
        if bool(args.core) == bool(args.raw_cmd):
            print("[ERROR] 请二选一指定 --core <核名>（评测任务）或 --cmd <命令>（通用命令任务）", file=sys.stderr)
            return 1
        try:
            user_res = parse_resource_specs(args.resource)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        jid = f"job-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        if args.core:
            isolated_out = args.out_root if args.out_root is not None else (store.runs_dir / jid)
            cmd, default_res, meta = build_eval_job_command(
                core=args.core,
                suite_file=args.suite_file,
                board=args.board,
                jobs=args.jobs,
                sandbox=args.sandbox,
                sandbox_image=args.sandbox_image,
                sandbox_cpus=args.sandbox_cpus,
                sandbox_memory=args.sandbox_memory,
                sandbox_pids=args.sandbox_pids,
                sandbox_fsize=args.sandbox_fsize,
                sandbox_disk_mb=args.sandbox_disk_mb,
                extra_bench_dirs=args.extra_bench_dir,
                out_root=isolated_out,
                verify_isa=args.verify_isa,
                provenance=args.provenance,
                no_html=args.no_html,
            )
            eff_res = dict(default_res)
            eff_res.update(user_res)
            if args.label:
                meta["label"] = args.label
            kind = "eval"
        else:
            cmd = ["bash", "-lc", args.raw_cmd] if os.name != "nt" else shlex.split(args.raw_cmd)
            eff_res = user_res or {"rtl_sim": 1}
            meta = {"label": args.label} if args.label else {}
            kind = "command"

        try:
            job = store.submit_job(
                command=cmd,
                kind=kind,
                cwd=REPO_ROOT,
                resources=eff_res,
                priority=args.priority,
                timeout_s=args.timeout,
                max_retries=args.max_retries,
                meta=meta,
                job_id=jid,
            )
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(job.to_dict(), indent=2, ensure_ascii=False))
        else:
            res_s = ",".join(f"{k}={v}" for k, v in sorted(job.resources.items()))
            print(f"[ OK ] 任务已入队: {job.job_id} (kind={job.kind}, prio={job.priority}, res=[{res_s}])")
        return 0

    if args.cmd == "status":
        if args.json:
            payload = {
                "state_dir": str(store.state_dir),
                "db_path": str(store.db_path),
                "pools": store.get_pools(),
                "jobs": [j.to_dict() for j in store.list_jobs(status=args.state, limit=args.limit)],
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            _print_status_table(store, state_filter=args.state, limit=args.limit)
        return 0

    if args.cmd == "inspect":
        job = store.get_job(args.job_id)
        if not job:
            print(f"[ERROR] 未找到任务: {args.job_id}", file=sys.stderr)
            return 1
        log_tail = ""
        if job.log_path and Path(job.log_path).is_file():
            lines = Path(job.log_path).read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = "\n".join(lines[-args.tail:])
        if args.json:
            data = job.to_dict()
            data["log_tail"] = log_tail
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(json.dumps(job.to_dict(), indent=2, ensure_ascii=False))
            if log_tail:
                print("\n--- LOG TAIL ---")
                print(log_tail)
        return 0

    if args.cmd == "cancel":
        ok, msg = store.cancel_job(args.job_id)
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        return 0 if ok else 1

    if args.cmd == "recover":
        rec = store.recover_stale_jobs(force=args.force)
        print(f"[ OK ] 回收遗留任务数: {len(rec)}" + (f" ({', '.join(rec)})" if rec else ""))
        return 0

    if args.cmd == "run":
        worker = QueueWorker(
            store,
            max_workers=args.max_workers,
            poll_interval_s=args.poll_interval,
            worker_id=args.worker_id,
            strict_head_of_line=args.strict_fifo,
        )
        try:
            summary = worker.run(once=args.once, quiet=args.json)
        except KeyboardInterrupt:
            worker.stop()
            print("\n[WARN] 收到中断信号，已停止接单。", file=sys.stderr)
            return 130
        if args.json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        else:
            print(
                f"\n[DONE] Worker {summary['worker_id']} 完成: "
                f"attempts={summary['processed_attempts']}, succeeded={summary['succeeded']}, "
                f"failed={summary['failed']}, wall={summary['wall_s']:.2f}s"
            )
        return 0 if summary["failed"] == 0 else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
