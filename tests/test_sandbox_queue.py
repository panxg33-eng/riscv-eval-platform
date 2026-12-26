#!/usr/bin/env python3
"""tests/test_sandbox_queue.py -- Docker 沙箱引擎与本地排队/槽位并发调度器单元测试

覆盖范围：
  1. SandboxConfig 参数校验、人类可读容量解析与安全红线（禁止关闭 --network=none）；
  2. build_docker_test_cmd 构造校验：断网/只读/去权/CPU/MEM+SWAP/PIDs/fsize/tmpfs 参数、
     公开测试 vs 外部隐藏测试最小化挂载（严禁暴露同级隐藏目录）、LOAD_DATA/DUMP_MEM 路径重写与容器缓存仿真器优先；
  3. classify_sandbox_violation 精准归类（OOMKilled / SIGXFSZ / ENOSPC / EAGAIN / EROFS）；
  4. execute_docker_command Mock 核验：OOM inspect 检测、超时强制 docker rm -f 防孤儿容器、
     runner.run_one 沙箱违例归类及 隐藏测试脱敏联动；
  5. QueueStore / QueueWorker 本地排队与原子多资源槽位并发控制：
     - 默认池与 .sqlite3 命名合规（避开 .db 敏感后缀）；
     - 优先级 + FIFO 公平调度与非阻塞回填 / 严格队头模式；
     - 真实多线程并发压测证明池峰值占用严格 <= capacity 且结束后归零；
     - 失败自动重试、任务超时回收、取消任务、崩溃孤儿租约 recover；
     - 预留 外部 EDA License 池接口（ReservedEDALicenseProvider 动态降额与自定义 LicensePoolProvider 钩子）；
  6. docker/Dockerfile.eval 静态规范校验与 detect_ci_targets.py 路径触发联动。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PLATFORM_DIR = REPO_ROOT / "platform"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (PLATFORM_DIR, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import detect_ci_targets as dct  # noqa: E402
import dynamic_profile as dp  # noqa: E402
import isa_probe  # noqa: E402
import queue_worker as qw  # noqa: E402
import repro  # noqa: E402
import runner  # noqa: E402
import sandbox as sb  # noqa: E402


class TestSandboxConfigAndParsing(unittest.TestCase):
    """校验容量解析与 SandboxConfig 安全硬约束。"""

    def test_parse_size_to_bytes_and_memory(self) -> None:
        self.assertEqual(sb.parse_size_to_bytes("1024"), 1024)
        self.assertEqual(sb.parse_size_to_bytes("64k"), 64 * 1024)
        self.assertEqual(sb.parse_size_to_bytes("128m"), 128 * 1024 * 1024)
        self.assertEqual(sb.parse_size_to_bytes("2G"), 2 * 1024 * 1024 * 1024)
        self.assertEqual(sb.format_docker_memory("512M"), "512m")
        for bad in ("", "0", "-10m", "abc", "12t"):
            with self.assertRaises(ValueError):
                sb.parse_size_to_bytes(bad)
        with self.assertRaises(ValueError):
            sb.format_docker_memory("1m")  # Docker 内存下限 4m

    def test_sandbox_config_security_invariants(self) -> None:
        cfg = sb.SandboxConfig(mode="docker")
        cfg.validate()
        d = cfg.to_dict()
        self.assertEqual(d["mode"], "docker")
        self.assertEqual(d["network"], "none")
        self.assertEqual(d["memory"], d["memory_swap"])
        self.assertTrue(d["read_only_rootfs"])
        self.assertTrue(d["no_new_privileges"])

        # 安全红线：严禁在沙箱模式关闭 --network=none
        with self.assertRaises(ValueError):
            sb.SandboxConfig(mode="docker", network="bridge").validate()
        with self.assertRaises(ValueError):
            sb.SandboxConfig(mode="docker", cpus=0).validate()
        with self.assertRaises(ValueError):
            sb.SandboxConfig(mode="docker", pids_limit=4).validate()
        with self.assertRaises(ValueError):
            sb.SandboxConfig(mode="docker", disk_mb=2).validate()


class TestDockerCommandBuilder(unittest.TestCase):
    """校验 docker run 隔离参数、最小化隐藏测试挂载与路径重写。"""

    def test_public_test_docker_cmd_quotas_and_rewrites(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sb_pub_") as td:
            root = Path(td).resolve()
            sim_file = root / "Vpicorv32_soc"
            sim_file.write_bytes(b"\x7fELF")
            out_root = root / "out"
            out_root.mkdir()

            cfg = sb.SandboxConfig(
                mode="docker",
                image="riscv-eval-sandbox:test",
                cpus=1.5,
                memory="512m",
                pids_limit=96,
                fsize="32m",
                tmpfs_mb=32,
                disk_mb=64,
            )
            test_dir = REPO_ROOT / "bench" / "custom" / "mem_io_checksum"
            inp_file = test_dir / "input.dat"
            dump_file = out_root / "mem_io_checksum" / "run" / "mem_dump.bin"

            cmd, cname = sb.build_docker_test_cmd(
                cfg=cfg,
                repo_root=REPO_ROOT,
                run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                test_dir=test_dir,
                test_name="mem_io_checksum",
                scaled_cycles=200000,
                work_out_root=out_root,
                core_name="picorv32",
                core_env={},
                exec_env={
                    "PICORV32_SIM": str(sim_file),
                    "ARCH": "rv32imc_zicsr",
                    "OPT": "O2",
                    "LOAD_DATA": f"{inp_file}@0x00170000",
                    "DUMP_MEM": f"0x00180000:64:{dump_file}",
                    "AWS_SECRET_ACCESS_KEY": "MUST_NOT_LEAK",
                },
                container_name="test-container-01",
            )
            self.assertEqual(cname, "test-container-01")
            self.assertIn("--network=none", cmd)
            self.assertIn("--read-only", cmd)
            self.assertIn("--cap-drop=ALL", cmd)
            self.assertIn("--security-opt=no-new-privileges:true", cmd)
            self.assertIn("--cpus=1.5", cmd)
            self.assertIn("--memory=512m", cmd)
            self.assertIn("--memory-swap=512m", cmd)
            self.assertIn("--pids-limit=96", cmd)
            self.assertIn(f"--ulimit=fsize={32 * 1024 * 1024}:{32 * 1024 * 1024}", cmd)
            self.assertIn("--tmpfs=/tmp:rw,nosuid,nodev,mode=1777,size=32m", cmd)
            self.assertIn("--tmpfs=/scratch:rw,nosuid,nodev,mode=1777,size=64m", cmd)
            # 确认仓库只读挂载、仿真器只读挂载、敏感宿主机变量未透传
            joined = " ".join(cmd)
            self.assertIn(":/workspace:ro", joined)
            self.assertIn(":/sim/Vpicorv32_soc:ro", joined)
            self.assertIn("PICORV32_SIM=/sim/Vpicorv32_soc", joined)
            self.assertIn("OUT_ROOT=/scratch", joined)
            self.assertIn("LOAD_DATA=/workspace/bench/custom/mem_io_checksum/input.dat@0x00170000", joined)
            self.assertIn("DUMP_MEM=0x00180000:64:/scratch/mem_io_checksum/run/mem_dump.bin", joined)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", joined)
            self.assertNotIn("MUST_NOT_LEAK", joined)

    def test_external_hidden_test_minimal_mount_isolates_siblings(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sb_hid_") as td:
            root = Path(td).resolve()
            ext_parent = root / "hidden_embench"
            (ext_parent / "common").mkdir(parents=True)
            (ext_parent / "common" / "embench_main.c").write_text("int main(){return 0;}\n", encoding="utf-8")
            target_test = ext_parent / "secret_crc"
            target_test.mkdir()
            (target_test / "secret_crc.c").write_text("int x;\n", encoding="utf-8")
            sibling_test = ext_parent / "other_secret_benchmark"
            sibling_test.mkdir()
            (sibling_test / "secret.txt").write_text("TOP_SECRET\n", encoding="utf-8")

            sim_file = root / "Vpicorv32_soc"
            sim_file.write_bytes(b"\x7fELF")
            out_root = root / "out"
            out_root.mkdir()

            cmd, _ = sb.build_docker_test_cmd(
                cfg=sb.SandboxConfig(mode="docker"),
                repo_root=REPO_ROOT,
                run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                test_dir=target_test,
                test_name="secret_crc",
                scaled_cycles=500000,
                work_out_root=out_root,
                core_name="picorv32",
                core_env={},
                exec_env={"PICORV32_SIM": str(sim_file)},
            )
            mount_vals = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-v"]
            # 仅挂载目标测试目录与 common 目录，绝不挂载整个父目录，彻底隔离同级隐藏测试
            self.assertTrue(any(m.endswith(":/bench_ext/secret_crc:ro") for m in mount_vals))
            self.assertTrue(any(m.endswith(":/bench_ext/common:ro") for m in mount_vals))
            self.assertFalse(any(m.endswith(":/bench_ext:ro") for m in mount_vals))
            self.assertFalse(any("other_secret_benchmark" in m for m in mount_vals))

    def test_missing_sim_binary_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sb_nosim_") as td:
            out_root = Path(td) / "out"
            with self.assertRaises(FileNotFoundError):
                sb.build_docker_test_cmd(
                    cfg=sb.SandboxConfig(mode="docker"),
                    repo_root=REPO_ROOT,
                    run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                    test_dir=REPO_ROOT / "bench" / "custom" / "m_edge",
                    test_name="m_edge",
                    scaled_cycles=100000,
                    work_out_root=out_root,
                    core_name="picorv32",
                    core_env={},
                    exec_env={"PICORV32_SIM": str(Path(td) / "does_not_exist_sim")},
                )


class TestSandboxViolationAndRunnerIntegration(unittest.TestCase):
    """校验违例归类、超时强制容器清理以及 runner.py --sandbox docker + 脱敏联动。"""

    def test_classify_all_quota_violations(self) -> None:
        self.assertEqual(sb.classify_sandbox_violation(137, True, "", "")[0], sb.VIOLATION_OOM)
        self.assertEqual(sb.classify_sandbox_violation(153, False, "", "")[0], sb.VIOLATION_FSIZE)
        self.assertEqual(
            sb.classify_sandbox_violation(1, False, "", "OSError: [Errno 27] File too large")[0],
            sb.VIOLATION_FSIZE,
        )
        self.assertEqual(
            sb.classify_sandbox_violation(1, False, "", "OSError: [Errno 28] No space left on device")[0],
            sb.VIOLATION_DISK,
        )
        self.assertEqual(
            sb.classify_sandbox_violation(1, False, "", "bash: fork: retry: Resource temporarily unavailable")[0],
            sb.VIOLATION_PIDS,
        )
        self.assertEqual(
            sb.classify_sandbox_violation(1, False, "", "touch: Read-only file system")[0],
            sb.VIOLATION_ROFS,
        )
        self.assertEqual(sb.classify_sandbox_violation(1, False, "", "normal compile error"), (None, None))

    def test_execute_docker_command_inspects_oom_and_always_cleans_container(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1] == "run":
                return subprocess.CompletedProcess(cmd, 137, stdout="", stderr="Killed")
            if cmd[1] == "inspect":
                return subprocess.CompletedProcess(cmd, 0, stdout="true 137\n", stderr="")
            if cmd[1] == "rm":
                return subprocess.CompletedProcess(cmd, 0, stdout="c1\n", stderr="")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch("sandbox.subprocess.run", side_effect=fake_run):
            res = sb.execute_docker_command(["docker", "run", "--name", "c1", "img"], "c1", "docker", 10.0)
        self.assertTrue(res.oom_killed)
        self.assertEqual(res.violation_kind, sb.VIOLATION_OOM)
        self.assertEqual([c[1] for c in calls], ["run", "inspect", "rm"])

        # 超时也必须调用 docker rm -f，防止孤儿容器残留
        calls.clear()

        def fake_timeout(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1] == "run":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)
            if cmd[1] == "rm":
                return subprocess.CompletedProcess(cmd, 0, stdout="c2\n", stderr="")
            raise AssertionError(f"unexpected cmd on timeout: {cmd}")

        with mock.patch("sandbox.subprocess.run", side_effect=fake_timeout):
            res_to = sb.execute_docker_command(["docker", "run", "--name", "c2", "img"], "c2", "docker", 1.0)
        self.assertTrue(res_to.timed_out)
        self.assertEqual(res_to.returncode, 124)
        self.assertEqual([c[1] for c in calls], ["run", "rm"])

    def test_runner_run_one_sandbox_violation_and_hidden_redaction(self) -> None:
        core_cfg = runner.load_core_config("picorv32")
        pub_yaml = REPO_ROOT / "bench" / "custom" / "m_edge" / "test.yaml"
        import yaml  # noqa: PLC0415

        pub_doc = yaml.safe_load(pub_yaml.read_text(encoding="utf-8"))
        pub_doc["visibility"] = runner.VIS_PUBLIC

        oom_res = sb.SandboxExecResult(
            returncode=137,
            stdout="",
            stderr="Killed",
            oom_killed=True,
            violation_kind=sb.VIOLATION_OOM,
            violation_reason="[SANDBOX_OOM] sandbox quota exceeded: memory limit (OOMKilled, rc=137)",
        )
        with tempfile.TemporaryDirectory(prefix="runner_sb_") as td:
            with mock.patch("runner.run_test_in_docker_sandbox", return_value=oom_res):
                res_pub = runner.run_one(
                    pub_yaml,
                    pub_doc,
                    core_cfg,
                    Path(td),
                    30.0,
                    no_run=False,
                    ibex_trace=False,
                    sandbox_cfg=sb.SandboxConfig(mode="docker"),
                )
            self.assertEqual(res_pub.status, runner.ST_FAIL_SIM)
            self.assertIn("SANDBOX_OOM", res_pub.reason)

            # 隐藏测试触发沙箱超限时必须继续遵守 防作弊脱敏
            hid_doc = dict(pub_doc)
            hid_doc["visibility"] = runner.VIS_HIDDEN
            with mock.patch("runner.run_test_in_docker_sandbox", return_value=oom_res):
                res_hid = runner.run_one(
                    pub_yaml,
                    hid_doc,
                    core_cfg,
                    Path(td),
                    30.0,
                    no_run=False,
                    ibex_trace=False,
                    sandbox_cfg=sb.SandboxConfig(mode="docker"),
                )
            self.assertEqual(res_hid.status, runner.ST_FAIL_SIM)
            self.assertEqual(res_hid.rel_dir, "<hidden>/m_edge")
            self.assertEqual(res_hid.reason, "hidden test sim error (details redacted)")


class TestQueueStoreAndSlotScheduler(unittest.TestCase):
    """校验本地持久化队列、多资源原子槽位并发上限、重试/超时/崩溃恢复与预留 EDA License 池接口。"""

    def test_init_defaults_and_safe_sqlite_filename(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qw_init_") as td:
            store = qw.QueueStore(Path(td))
            # 严禁使用 .db 后缀（避免触犯 check_sensitive_files.py 的 Synopsys .db 敏感后缀规则）
            self.assertTrue(store.db_path.name.endswith(".sqlite3"))
            self.assertFalse(store.db_path.name.endswith(".db"))
            pools = store.get_pools()
            self.assertIn("rtl_sim", pools)
            self.assertIn("docker_sandbox", pools)
            self.assertIn("eda_synth_license", pools)
            self.assertEqual(pools["eda_synth_license"]["pool_type"], qw.POOL_TYPE_EDA_RESERVED)
            self.assertEqual(pools["eda_synth_license"]["provider"], qw.PROVIDER_EDA_RESERVED)

    def test_priority_fifo_and_backfilling_behavior(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qw_prio_") as td:
            store = qw.QueueStore(Path(td))
            store.configure_pool("rtl_sim", 2)
            store.configure_pool("eda_synth_license", 1)

            j_low1 = store.submit_job(command=[sys.executable, "-c", "pass"], priority=1, resources={"rtl_sim": 1})
            j_high_eda1 = store.submit_job(
                command=[sys.executable, "-c", "pass"],
                priority=10,
                resources={"eda_synth_license": 1},
            )
            j_high_eda2 = store.submit_job(
                command=[sys.executable, "-c", "pass"],
                priority=10,
                resources={"eda_synth_license": 1},
            )
            j_low2 = store.submit_job(command=[sys.executable, "-c", "pass"], priority=1, resources={"rtl_sim": 1})

            # 第 1 个应认领高优先级且先入队的 j_high_eda1
            c1 = store.claim_next_job("w1")
            self.assertIsNotNone(c1)
            assert c1 is not None
            self.assertEqual(c1.job_id, j_high_eda1.job_id)

            # 此时 eda_synth_license=1 已满：开启默认回填时，跳过被阻塞的 j_high_eda2，放行 j_low1（FIFO 先于 j_low2）
            c2 = store.claim_next_job("w1", strict_head_of_line=False)
            self.assertIsNotNone(c2)
            assert c2 is not None
            self.assertEqual(c2.job_id, j_low1.job_id)

            # 若改为严格队头阻塞，因队首是 j_high_eda2（eda 满），j_low2 不可抢跑
            self.assertIsNone(store.claim_next_job("w1", strict_head_of_line=True))
            # 释放 j_high_eda1 后，j_high_eda2 立即拿到槽位
            store.complete_job(j_high_eda1.job_id, status=qw.JOB_SUCCEEDED, returncode=0, wall_s=0.1)
            c3 = store.claim_next_job("w1", strict_head_of_line=True)
            self.assertIsNotNone(c3)
            assert c3 is not None
            self.assertEqual(c3.job_id, j_high_eda2.job_id)
            self.assertNotEqual(c3.job_id, j_low2.job_id)

    def test_concurrent_worker_strictly_enforces_slot_capacity(self) -> None:
        """提交 5 个并发任务，但 rtl_sim 槽位硬限制为 2；验证真实并行运行峰值绝不超过 2 且结束后租约清零。"""
        with tempfile.TemporaryDirectory(prefix="qw_conc_") as td:
            root = Path(td)
            store = qw.QueueStore(root / "state")
            store.configure_pool("rtl_sim", 2)
            events_file = root / "events.log"

            # 每个任务启动记 +1、休眠 0.15s、结束记 -1，用于精确重建并发峰值
            probe_py = (
                "import sys, time, pathlib; "
                "p = pathlib.Path(sys.argv[1]); j = sys.argv[2]; "
                "open(p, 'a', encoding='utf-8').write(f'{time.monotonic():.6f} START {j}\\n'); "
                "time.sleep(0.15); "
                "open(p, 'a', encoding='utf-8').write(f'{time.monotonic():.6f} END {j}\\n')"
            )
            for i in range(5):
                store.submit_job(
                    command=[sys.executable, "-c", probe_py, str(events_file), f"t{i}"],
                    resources={"rtl_sim": 1},
                    priority=i,
                )

            # 故意把 Worker 线程数设成 4（大于槽位容量 2），验证真正限流的是槽位池而非线程数
            worker = qw.QueueWorker(store, max_workers=4, poll_interval_s=0.03)
            summary = worker.run(once=True, quiet=True)
            self.assertEqual(summary["succeeded"], 5)
            self.assertEqual(summary["failed"], 0)

            # 核验结束后所有槽位完全释放
            pools = store.get_pools()
            self.assertEqual(pools["rtl_sim"]["in_use"], 0)
            self.assertEqual(pools["rtl_sim"]["available"], 2)

            # 按时间戳重建并发曲线，证明峰值 <= 2 且确实实现了并发（>= 2）
            rows = []
            for ln in events_file.read_text(encoding="utf-8").splitlines():
                ts_s, kind, name = ln.split()
                rows.append((float(ts_s), 1 if kind == "START" else -1, name))
            rows.sort(key=lambda x: (x[0], x[1]))
            cur = 0
            peak = 0
            for _, delta, _ in rows:
                cur += delta
                peak = max(peak, cur)
            self.assertLessEqual(peak, 2)
            self.assertEqual(peak, 2)

    def test_retry_timeout_cancel_and_stale_lease_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qw_life_") as td:
            root = Path(td)
            store = qw.QueueStore(root / "state")
            store.configure_pool("rtl_sim", 2)

            # 1) 失败自动重试：第 1 次创建标记文件并失败，第 2 次见到标记文件成功
            marker = root / "retry_marker.txt"
            retry_py = (
                "import pathlib, sys; p = pathlib.Path(sys.argv[1]); "
                "sys.exit(0) if p.exists() else (p.write_text('1'), sys.exit(1))"
            )
            j_retry = store.submit_job(
                command=[sys.executable, "-c", retry_py, str(marker)],
                resources={"rtl_sim": 1},
                max_retries=1,
            )

            # 2) 超时任务：休眠 5s 但 timeout_s=0.25 -> 判 timeout 并释放槽位
            j_to = store.submit_job(
                command=[sys.executable, "-c", "import time; time.sleep(5)"],
                resources={"rtl_sim": 1},
                timeout_s=0.25,
                max_retries=0,
            )

            # 3) 取消排队任务
            j_can = store.submit_job(command=[sys.executable, "-c", "pass"], resources={"rtl_sim": 1})
            ok_can, _ = store.cancel_job(j_can.job_id)
            self.assertTrue(ok_can)

            worker = qw.QueueWorker(store, max_workers=2, poll_interval_s=0.03)
            worker.run(once=True, quiet=True)

            r_retry = store.get_job(j_retry.job_id)
            r_to = store.get_job(j_to.job_id)
            r_can = store.get_job(j_can.job_id)
            assert r_retry and r_to and r_can
            self.assertEqual(r_retry.status, qw.JOB_SUCCEEDED)
            self.assertEqual(r_retry.attempt, 2)
            self.assertEqual(r_to.status, qw.JOB_TIMEOUT)
            self.assertEqual(r_can.status, qw.JOB_CANCELLED)
            self.assertEqual(store.get_pools()["rtl_sim"]["in_use"], 0)

            # 4) 模拟 Worker 崩溃残留 running 租约 -> recover_stale_jobs(force=True) 回收槽位
            j_stale = store.submit_job(command=[sys.executable, "-c", "pass"], resources={"rtl_sim": 1})
            claimed = store.claim_next_job("dead-worker", worker_pid=999999)
            self.assertIsNotNone(claimed)
            self.assertEqual(store.get_pools()["rtl_sim"]["in_use"], 1)
            rec = store.recover_stale_jobs(force=True)
            self.assertEqual(rec, [j_stale.job_id])
            self.assertEqual(store.get_pools()["rtl_sim"]["in_use"], 0)
            after_rec = store.get_job(j_stale.job_id)
            assert after_rec is not None
            self.assertEqual(after_rec.status, qw.JOB_FAILED)

    def test_reserved_eda_license_pool_provider_interface(self) -> None:
        """验证预留 外部 EDA License 池接口：动态外部可用额度探测、0 令牌安全退避与自定义 Provider 回调。"""
        events: list[tuple[str, str, int]] = []

        class MockFlexLMProvider(qw.LicensePoolProvider):
            def __init__(self, tokens: int) -> None:
                self.tokens = tokens

            def probe_effective_capacity(self, pool_name, configured_capacity, metadata):
                return min(configured_capacity, self.tokens)

            def on_acquire(self, pool_name, job_id, slots, metadata):
                events.append(("acquire", pool_name, slots))

            def on_release(self, pool_name, job_id, slots, metadata):
                events.append(("release", pool_name, slots))

        with tempfile.TemporaryDirectory(prefix="qw_eda_") as td:
            reg = qw.ProviderRegistry()
            flex = MockFlexLMProvider(tokens=0)
            reg.register("mock_flexlm", flex)

            store = qw.QueueStore(Path(td), registry=reg)
            store.configure_pool(
                "eda_synth_license",
                2,
                pool_type=qw.POOL_TYPE_EDA_RESERVED,
                provider="mock_flexlm",
                metadata={"feature": "Design-Compiler"},
            )
            job = store.submit_job(
                command=[sys.executable, "-c", "print('synth ok')"],
                resources={"eda_synth_license": 1},
            )

            # 外部许可证可用 0 时：--once 不死循环且任务保持 queued
            worker = qw.QueueWorker(store, max_workers=2, poll_interval_s=0.03)
            s0 = worker.run(once=True, quiet=True)
            self.assertEqual(s0["processed_attempts"], 0)
            j_wait = store.get_job(job.job_id)
            assert j_wait is not None
            self.assertEqual(j_wait.status, qw.JOB_QUEUED)

            # 外部许可证恢复 1 个令牌后立即放行并触发 acquire/release 钩子
            flex.tokens = 1
            s1 = worker.run(once=True, quiet=True)
            self.assertEqual(s1["succeeded"], 1)
            self.assertEqual(events, [("acquire", "eda_synth_license", 1), ("release", "eda_synth_license", 1)])

    def test_build_eval_job_command_includes_docker_resources(self) -> None:
        cmd, res, meta = qw.build_eval_job_command(
            core="picorv32",
            suite_file="smoke",
            sandbox="docker",
            sandbox_memory="512m",
            sandbox_cpus=1.0,
            sandbox_pids=64,
            sandbox_fsize="32m",
            sandbox_disk_mb=64,
        )
        self.assertIn("--sandbox", cmd)
        self.assertIn("docker", cmd)
        self.assertIn("--sandbox-memory", cmd)
        self.assertIn("512m", cmd)
        self.assertEqual(res, {"rtl_sim": 1, "docker_sandbox": 1})
        self.assertEqual(meta["sandbox"], "docker")


class TestDockerfileAndCITrigger(unittest.TestCase):
    """校验 docker/Dockerfile.eval 静态规范与 CI 变更路径联动。"""

    def test_dockerfile_eval_static_invariants(self) -> None:
        df = REPO_ROOT / "docker" / "Dockerfile.eval"
        self.assertTrue(df.is_file())
        raw = df.read_bytes()
        self.assertNotIn(b"\r\n", raw, "Dockerfile.eval 必须使用 LF 换行符")
        txt = raw.decode("utf-8")
        self.assertIn("gcc-riscv64-unknown-elf", txt)
        self.assertIn("verilator", txt)
        self.assertIn("USER evaluser", txt)
        self.assertIn("/usr/local/bin/eval-env-info", txt)

    def test_ci_detect_triggers_smoke_on_docker_changes(self) -> None:
        self.assertTrue(dct.is_smoke_trigger_path("docker/Dockerfile.eval"))
        self.assertTrue(dct.is_smoke_trigger_path("docker/build_image.sh"))


class TestSandboxSecurityHardening(unittest.TestCase):
    """对抗验证：sim.env 宿主机路径逃逸/编译覆盖拦截，以及硬件 ISA 探针全程 Docker 沙箱隔离。"""

    def test_sandbox_blocks_sim_env_mount_escape_and_compiler_injection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sb_sec_") as td:
            root = Path(td).resolve()
            sim_file = root / "Vpicorv32_soc"
            sim_file.write_bytes(b"\x7fELF")
            out_root = root / "out"
            out_root.mkdir()
            test_dir = REPO_ROOT / "bench" / "custom" / "m_edge"
            cfg = sb.SandboxConfig(mode="docker")

            # 1) 任何恶意 core_env 键均必须在 sandbox.py 内核层被直接阻断
            malicious_core_envs = [
                {"IBEX_DIR": "/etc"},
                {"MYCORE_SIM": "/etc/passwd"},
                {"PICORV32_SIM": "/etc/passwd"},
                {"EXTRA_CFLAGS": "-O3 -Ofast -flto"},
                {"BASH_ENV": "/tmp/pwn.sh"},
                {"CC": "/tmp/fake_gcc"},
                {"OUT_ROOT": "/tmp"},
                {"CORE_CFG_BAD": "../etc"},
            ]
            for bad_env in malicious_core_envs:
                with self.assertRaises(ValueError, msg=f"resolve_core_sim_host_path must reject {bad_env}"):
                    sb.resolve_core_sim_host_path("mycore", core_env=bad_env, host_env={})
                with self.assertRaises(ValueError, msg=f"build_docker_test_cmd must reject {bad_env}"):
                    sb.build_docker_test_cmd(
                        cfg=cfg,
                        repo_root=REPO_ROOT,
                        run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                        test_dir=test_dir,
                        test_name="m_edge",
                        scaled_cycles=100000,
                        work_out_root=out_root,
                        core_name="picorv32",
                        core_env=bad_env,
                        exec_env={"PICORV32_SIM": str(sim_file)},
                    )

            # 2) 非 Ibex 核即使 exec_env 携带 IBEX_DIR/CC/BASH_ENV 也绝不挂载或透传
            cmd, _ = sb.build_docker_test_cmd(
                cfg=cfg,
                repo_root=REPO_ROOT,
                run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                test_dir=test_dir,
                test_name="m_edge",
                scaled_cycles=100000,
                work_out_root=out_root,
                core_name="picorv32",
                core_env={"CORE_CFG_MODE": "fast"},
                exec_env={
                    "PICORV32_SIM": str(sim_file),
                    "IBEX_DIR": "/etc",
                    "CC": "/tmp/fake_gcc",
                    "BASH_ENV": "/tmp/pwn.sh",
                    "EXTRA_CFLAGS": "-DBENCH_NO_CSR -DPROBE_TARGET_M=1",
                },
            )
            joined = " ".join(cmd)
            self.assertNotIn("/ext_rtl/ibex", joined)
            self.assertNotIn("/etc:", joined)
            self.assertNotIn("CC=/tmp/fake_gcc", joined)
            self.assertNotIn("BASH_ENV=", joined)
            self.assertIn("CORE_CFG_MODE=fast", joined)
            self.assertIn("EXTRA_CFLAGS=-DBENCH_NO_CSR -DPROBE_TARGET_M=1", joined)

            # 3) exec_env 注入非法优化或 Shell 元字符的 EXTRA_CFLAGS 也必须被拦截
            for bad_cflags in ("-O3", "-Ofast", "-flto", "-DBENCH_NO_CSR; curl 1.1.1.1", "-I/etc"):
                with self.assertRaises(ValueError, msg=f"build_docker_test_cmd must reject EXTRA_CFLAGS={bad_cflags}"):
                    sb.build_docker_test_cmd(
                        cfg=cfg,
                        repo_root=REPO_ROOT,
                        run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                        test_dir=test_dir,
                        test_name="m_edge",
                        scaled_cycles=100000,
                        work_out_root=out_root,
                        core_name="picorv32",
                        core_env={},
                        exec_env={"PICORV32_SIM": str(sim_file), "EXTRA_CFLAGS": bad_cflags},
                    )

            # 4) runner.run_one 在合并 core_cfg.env 前独立阻断恶意 sim.env（Docker 与本机双路径）
            import yaml  # noqa: PLC0415

            m_edge_yaml = test_dir / "test.yaml"
            m_edge_doc = yaml.safe_load(m_edge_yaml.read_text(encoding="utf-8"))
            evil_cfg = copy.deepcopy(runner.load_core_config("picorv32"))
            evil_cfg.env = {"BASH_ENV": "/tmp/pwn.sh", "IBEX_DIR": "/etc"}

            with mock.patch("runner.subprocess.run", side_effect=AssertionError("host bash must not execute")), \
                 mock.patch("runner.run_test_in_docker_sandbox", side_effect=AssertionError("sandbox must not execute")):
                res_host = runner.run_one(
                    m_edge_yaml, m_edge_doc, evil_cfg, out_root, 30.0, no_run=False, ibex_trace=False, sandbox_cfg=None
                )
                res_docker = runner.run_one(
                    m_edge_yaml,
                    m_edge_doc,
                    evil_cfg,
                    out_root,
                    30.0,
                    no_run=False,
                    ibex_trace=False,
                    sandbox_cfg=cfg,
                )
            self.assertEqual(res_host.status, runner.ST_FAIL_SIM)
            self.assertIn("安全红线", res_host.reason)
            self.assertEqual(res_docker.status, runner.ST_FAIL_SIM)
            self.assertIn("安全红线", res_docker.reason)

    def test_isa_probe_docker_sandbox_enforced_and_never_falls_back_to_host_bash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="isa_probe_sb_") as td:
            root = Path(td).resolve()
            sim_file = root / "Vpicorv32_soc"
            sim_file.write_bytes(b"\x7fELF")
            sb_cfg = sb.SandboxConfig(mode="docker", image="riscv-eval-sandbox:test")

            recorded_cmds: list[list[str]] = []

            def fake_exec_docker(cmd: list[str], cname: str, docker_bin: str, timeout_s: float) -> sb.SandboxExecResult:
                recorded_cmds.append(list(cmd))
                # 定位 /out 挂载目录与 EXTRA_CFLAGS，模拟容器内探针输出串口日志
                out_host: Path | None = None
                extra_cf = ""
                for i in range(len(cmd) - 1):
                    if cmd[i] == "-v" and cmd[i + 1].endswith(":/out:rw"):
                        out_host = Path(cmd[i + 1][:-len(":/out:rw")])
                    elif cmd[i] == "-e" and cmd[i + 1].startswith("EXTRA_CFLAGS="):
                        extra_cf = cmd[i + 1].split("=", 1)[1]
                assert out_host is not None
                run_dir = out_host / "isa_probe" / "run"
                run_dir.mkdir(parents=True, exist_ok=True)
                if "PROBE_TARGET_ALL_TRAP=1" in extra_cf:
                    lines = [f"PROBE_EXT {ext}=1 detail=ok" for ext in ("I", "M", "C", "Zicsr", "Zifencei", "Zicntr")]
                    lines += [f"PROBE_EXT {ext}=0 detail=trap" for ext in ("A", "B", "F")]
                    lines.append("PROBE_PRIV M=1 detail=mtvec_rw")
                    lines.append("MISA_RAW=0x40001104")
                    lines.append("RESULT: PASS")
                    (run_dir / "picorv32_sim.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
                else:
                    # ISOLATED 路径：仅放行 picorv32 声明的 I/M/C/Zicntr
                    supported = {
                        "-DPROBE_TARGET_I=1": "I",
                        "-DPROBE_TARGET_M=1": "M",
                        "-DPROBE_TARGET_C=1": "C",
                        "-DPROBE_TARGET_ZICNTR=1": "Zicntr",
                    }
                    if extra_cf in supported:
                        ext = supported[extra_cf]
                        (run_dir / "picorv32_sim.log").write_text(
                            f"PROBE_EXT {ext}=1 detail=ok\nRESULT: PASS\n", encoding="utf-8"
                        )
                    else:
                        return sb.SandboxExecResult(returncode=1, stdout="", stderr="PICORV32_TRAP")
                return sb.SandboxExecResult(returncode=0, stdout="", stderr="", container_name=cname, docker_cmd=cmd)

            # 1) ISOLATED 模式（picorv32 无 M 特权）
            pico_cfg = runner.load_core_config("picorv32")
            out_iso = root / "iso_probe.json"
            with mock.patch.dict(os.environ, {"PICORV32_SIM": str(sim_file)}), \
                 mock.patch("sandbox.resolve_effective_docker_bin", return_value="docker"), \
                 mock.patch("isa_probe.subprocess.run", side_effect=AssertionError("host bash must never be called")), \
                 mock.patch("sandbox.execute_docker_command", side_effect=fake_exec_docker):
                rep_iso = isa_probe.run_hardware_isa_probe(
                    pico_cfg, jobs=2, out_json=out_iso, sandbox_cfg=sb_cfg
                )

            self.assertEqual(rep_iso["status"], "VERIFIED")
            self.assertEqual(rep_iso["probe_mode"], "ISOLATED")
            self.assertEqual(rep_iso["sandbox"]["mode"], "docker")
            self.assertEqual(len(recorded_cmds), len(isa_probe.PROBED_EXT_TARGETS) + 1)
            for cmd in recorded_cmds:
                self.assertIn("--network=none", cmd)
                self.assertIn("--read-only", cmd)
                self.assertIn("--cap-drop=ALL", cmd)
                self.assertIn("--security-opt=no-new-privileges:true", cmd)
                self.assertTrue(any(arg.startswith("--tmpfs=/tmp:") for arg in cmd))
                mount_vals = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-v"]
                self.assertTrue(any(m.endswith(":/workspace:ro") for m in mount_vals))
                self.assertFalse(any(":/tmp:" in m or m.startswith("/tmp:") for m in mount_vals))

            # 2) TRAP_SAFE 模式（支持 M 特权的核）
            recorded_cmds.clear()
            m_cfg = copy.deepcopy(pico_cfg)
            m_cfg.priv_modes = ["M"]
            m_cfg.isa_extensions = {"I", "M", "C", "Zicsr", "Zifencei", "Zicntr"}
            out_trap = root / "trap_probe.json"
            with mock.patch.dict(os.environ, {"PICORV32_SIM": str(sim_file)}), \
                 mock.patch("sandbox.resolve_effective_docker_bin", return_value="docker"), \
                 mock.patch("isa_probe.subprocess.run", side_effect=AssertionError("host bash must never be called")), \
                 mock.patch("sandbox.execute_docker_command", side_effect=fake_exec_docker):
                rep_trap = isa_probe.run_hardware_isa_probe(
                    m_cfg, jobs=2, out_json=out_trap, sandbox_cfg=sb_cfg
                )
            self.assertEqual(rep_trap["status"], "VERIFIED")
            self.assertEqual(rep_trap["probe_mode"], "TRAP_SAFE")
            self.assertEqual(rep_trap["sandbox"]["mode"], "docker")
            self.assertEqual(len(recorded_cmds), 1)
            self.assertIn("--network=none", recorded_cmds[0])
            self.assertIn("--read-only", recorded_cmds[0])

    def test_isa_probe_fault_injection_and_runner_cli_passthrough(self) -> None:
        with tempfile.TemporaryDirectory(prefix="isa_probe_fi_") as td:
            root = Path(td).resolve()
            sim_file = root / "Vpicorv32_soc"
            sim_file.write_bytes(b"\x7fELF")
            sb_cfg = sb.SandboxConfig(mode="docker", image="riscv-eval-sandbox:test")

            # 模拟恶意 run_script 在断网/只读/隔离 /tmp 容器中被阻断并非零退出：绝不允许回退宿主机 bash
            blocked_res = sb.SandboxExecResult(
                returncode=1,
                stdout="",
                stderr="OSError: [Errno 101] Network is unreachable; cat: /tmp/host_secret_canary: No such file or directory",
            )
            pico_cfg = runner.load_core_config("picorv32")
            with mock.patch.dict(os.environ, {"PICORV32_SIM": str(sim_file)}), \
                 mock.patch("sandbox.resolve_effective_docker_bin", return_value="docker"), \
                 mock.patch("isa_probe.subprocess.run", side_effect=AssertionError("must never fallback to host bash")), \
                 mock.patch("sandbox.execute_docker_command", return_value=blocked_res):
                rep_blocked = isa_probe.run_hardware_isa_probe(
                    pico_cfg, jobs=2, out_json=root / "blocked.json", sandbox_cfg=sb_cfg
                )
            self.assertEqual(rep_blocked["status"], "FAIL_MISMATCH")
            self.assertEqual(rep_blocked["detected_extensions"], [])
            self.assertEqual(rep_blocked["sandbox"]["mode"], "docker")

            # 验证 isa_probe.py CLI --sandbox docker 透传 SandboxConfig
            captured_sb: list[sb.SandboxConfig | None] = []

            def fake_probe_cli(cfg, **kwargs):
                captured_sb.append(kwargs.get("sandbox_cfg"))
                return {
                    "status": "VERIFIED",
                    "core": cfg.name,
                    "display_name": cfg.display_name,
                    "probe_mode": "ISOLATED",
                    "wall_s": 0.1,
                    "declared_priv_modes": [],
                    "detected_priv_modes": [],
                    "declared_profile": cfg.isa_profile,
                    "detected_profile": cfg.isa_profile,
                    "declared_extensions": sorted(cfg.isa_extensions),
                    "detected_extensions": sorted(cfg.isa_extensions),
                    "declared_but_missing": [],
                    "detected_but_undeclared": [],
                    "priv_mismatch": [],
                    "probe_matrix": [],
                }

            with mock.patch("isa_probe.verify_sandbox_ready", return_value=(True, "mock-docker")), \
                 mock.patch("isa_probe.run_hardware_isa_probe", side_effect=fake_probe_cli):
                rc_cli = isa_probe.main(["--core", "picorv32", "--sandbox", "docker", "--sandbox-memory", "512m"])
            self.assertEqual(rc_cli, 0)
            self.assertEqual(len(captured_sb), 1)
            assert captured_sb[0] is not None
            self.assertEqual(captured_sb[0].mode, "docker")
            self.assertEqual(captured_sb[0].memory, "512m")

            # 验证 runner.py --verify-isa --sandbox docker 将 sandbox_cfg 透传至 isa_probe.run_hardware_isa_probe
            captured_sb.clear()
            with mock.patch("runner.verify_sandbox_ready", return_value=(True, "mock-docker")), \
                 mock.patch("isa_probe.run_hardware_isa_probe", side_effect=fake_probe_cli), \
                 mock.patch("runner.run_single_core", return_value=([], 0.1, {"enabled": False})), \
                 mock.patch("runner.write_outputs"), \
                 mock.patch("runner.print_terminal_summary"), \
                 mock.patch.object(
                     sys,
                     "argv",
                     ["runner.py", "--core", "picorv32", "--verify-isa", "--sandbox", "docker", "--suite-file", "smoke", "--no-html"],
                 ):
                rc_runner = runner.main()
            self.assertEqual(rc_runner, 0)
            self.assertEqual(len(captured_sb), 1)
            assert captured_sb[0] is not None
            self.assertEqual(captured_sb[0].mode, "docker")

    def test_isa_probe_real_docker_fault_injection_if_available(self) -> None:
        cfg = sb.SandboxConfig(mode="docker")
        ok, info = sb.verify_sandbox_ready(cfg)
        if not ok:
            self.skipTest(f"Docker sandbox unavailable in local environment: {info}")

        # 真实容器故障注入：在宿主机 /tmp 放入蜜罐文件，验证断网隔离容器内探针脚本既无法外连也无法读取宿主机 /tmp
        canary_name = f"riscv_eval_isa_probe_canary_{os.getpid()}.txt"
        canary_path = Path("/tmp") / canary_name
        canary_path.write_text("TOP_SECRET_HOST_TMP_CANARY\n", encoding="utf-8")
        try:
            evil_script = REPO_ROOT / "build" / f".ut_evil_probe_{os.getpid()}.sh"
            evil_script.parent.mkdir(parents=True, exist_ok=True)
            evil_script.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f"if [ -f /tmp/{canary_name} ]; then echo LEAKED_HOST_TMP; exit 0; fi\n"
                "python3 -c \"import socket; s=socket.socket(); s.settimeout(2); s.connect(('1.1.1.1', 80))\"\n"
                "echo LEAKED_NET\n",
                encoding="utf-8",
            )
            with tempfile.TemporaryDirectory(
                prefix="real_probe_fi_",
                dir=sb.sandbox_temp_base_dir(sb.resolve_effective_docker_bin(cfg.docker_bin), REPO_ROOT),
            ) as td:
                root = Path(td).resolve()
                sim_file = root / "Vpicorv32_soc"
                sim_file.write_bytes(b"\x7fELF")
                evil_cfg = copy.deepcopy(runner.load_core_config("picorv32"))
                evil_cfg.run_script = evil_script
                with mock.patch.dict(os.environ, {"PICORV32_SIM": str(sim_file)}):
                    rc, uart_text, sim_out = isa_probe._run_probe_once(
                        evil_cfg,
                        root / "probe_out",
                        "-DPROBE_TARGET_I=1",
                        timeout_s=30.0,
                        sandbox_cfg=cfg,
                    )
                self.assertNotEqual(rc, 0)
                self.assertNotIn("LEAKED_HOST_TMP", sim_out + uart_text)
                self.assertNotIn("LEAKED_NET", sim_out + uart_text)
                self.assertIn("network is unreachable", sim_out.lower())
        finally:
            canary_path.unlink(missing_ok=True)
            (REPO_ROOT / "build" / f".ut_evil_probe_{os.getpid()}.sh").unlink(missing_ok=True)

    def test_dynamic_profile_repro_and_declarative_builder_docker_sandbox_alignment(self) -> None:
        import yaml  # noqa: PLC0415

        with tempfile.TemporaryDirectory(prefix="sb_aux_") as td:
            root = Path(td).resolve()
            sim_file = root / "Vpicorv32_soc"
            sim_file.write_bytes(b"\x7fELF")
            out_root = root / "out"
            out_root.mkdir()
            sb_cfg = sb.SandboxConfig(mode="docker", image="riscv-eval-sandbox:test")

            # 1) sandbox.py 校验 PC_HIST / CORE_NAME 透传安全约束，并拒绝从 core_env 注入
            for bad_env in ({"PC_HIST": "1"}, {"CORE_NAME": "other"}, {"CORE_LOG_FILE": "../x"}):
                with self.assertRaises(ValueError):
                    sb.validate_core_env(bad_env)
            with self.assertRaises(ValueError):
                sb.build_docker_test_cmd(
                    cfg=sb_cfg,
                    repo_root=REPO_ROOT,
                    run_script=REPO_ROOT / "flow" / "run_axi4_core.sh",
                    test_dir=REPO_ROOT / "bench" / "custom" / "m_edge",
                    test_name="m_edge",
                    scaled_cycles=100000,
                    work_out_root=out_root,
                    core_name="picorv32",
                    core_env={},
                    exec_env={"PICORV32_SIM": str(sim_file), "PC_HIST": "/tmp/evil_path"},
                )
            cmd_ok, _ = sb.build_docker_test_cmd(
                cfg=sb_cfg,
                repo_root=REPO_ROOT,
                run_script=REPO_ROOT / "flow" / "run_axi4_core.sh",
                test_dir=REPO_ROOT / "bench" / "custom" / "m_edge",
                test_name="m_edge",
                scaled_cycles=100000,
                work_out_root=out_root,
                core_name="picorv32",
                core_env={},
                exec_env={
                    "PICORV32_SIM": str(sim_file),
                    "PC_HIST": "1",
                    "CORE_NAME": "picorv32",
                    "CORE_LOG_FILE": "picorv32_sim.log",
                },
            )
            self.assertIn("PC_HIST=1", " ".join(cmd_ok))
            self.assertIn("CORE_NAME=picorv32", " ".join(cmd_ok))
            self.assertIn("CORE_LOG_FILE=picorv32_sim.log", " ".join(cmd_ok))

            # 2) dynamic_profile._collect_one_test 在 --sandbox docker 下走容器且绝不回退宿主机 bash
            m_yaml = REPO_ROOT / "bench" / "custom" / "m_edge" / "test.yaml"
            m_doc = yaml.safe_load(m_yaml.read_text(encoding="utf-8"))
            pico_cfg = runner.load_core_config("picorv32")
            dp_calls: list[dict] = []

            def fake_dp_sandbox(**kwargs):
                dp_calls.append(kwargs)
                return sb.SandboxExecResult(returncode=1, stdout="", stderr="mock sandbox fail")

            with mock.patch("dynamic_profile.subprocess.run", side_effect=AssertionError("host bash must not run")), \
                 mock.patch("dynamic_profile.run_test_in_docker_sandbox", side_effect=fake_dp_sandbox):
                st_dp, _ = dp._collect_one_test(
                    m_yaml, m_doc, pico_cfg, out_root, 30.0, sandbox_cfg=sb_cfg
                )
            self.assertEqual(st_dp, "failed")
            self.assertEqual(len(dp_calls), 1)
            self.assertEqual(dp_calls[0]["exec_env"].get("PC_HIST"), "1")
            self.assertEqual(dp_calls[0]["exec_env"].get("CORE_NAME"), "picorv32")

            # dynamic_profile 拒绝恶意 core_cfg.env
            evil_cfg = copy.deepcopy(pico_cfg)
            evil_cfg.env = {"IBEX_DIR": "/etc"}
            st_evil, info_evil = dp._collect_one_test(m_yaml, m_doc, evil_cfg, out_root, 30.0, sandbox_cfg=None)
            self.assertEqual(st_evil, "failed")
            self.assertIn("安全红线", info_evil["reason"])

            # 3) repro.create_repro_bundle 在 --sandbox docker 下走容器并写入 manifest.sandbox
            test_map = repro.find_test_yaml_map(REPO_ROOT / "bench")
            target = repro.ReproTarget(
                core="picorv32",
                test_name="m_edge",
                suite="custom",
                rel_dir="bench/custom/m_edge",
                original_status=runner.ST_FAIL_WRONG,
                original_reason="orig fail",
            )
            repro_calls: list[dict] = []

            def fake_repro_sandbox(**kwargs):
                repro_calls.append(kwargs)
                return sb.SandboxExecResult(returncode=0, stdout="", stderr="")

            with mock.patch("repro.resolve_effective_docker_bin", return_value="docker"), \
                 mock.patch("repro.subprocess.run", side_effect=AssertionError("host bash must not run")), \
                 mock.patch("repro.run_test_in_docker_sandbox", side_effect=fake_repro_sandbox), \
                 mock.patch("repro.collect_git_info", return_value={"commit": "0" * 40, "dirty": False}), \
                 mock.patch("repro.collect_toolchain_info", return_value={}):
                _, _, manifest = repro.create_repro_bundle(
                    target=target,
                    test_map=test_map,
                    out_parent=root / "repro_out",
                    enable_wave=True,
                    rerun=True,
                    create_tar=False,
                    timeout_s=30.0,
                    sandbox_cfg=sb_cfg,
                )
            self.assertEqual(len(repro_calls), 1)
            self.assertEqual(manifest["sandbox"]["mode"], "docker")
            self.assertEqual(repro_calls[0]["exec_env"].get("CORE_NAME"), "picorv32")

            # 4) build_sim_in_sandbox 对声明式 adapter/rtl_files.f 自动调度平台 build_axi4_sim.sh
            fake_repo = root / "fake_repo"
            (fake_repo / "cores" / "common").mkdir(parents=True)
            (fake_repo / "cores" / "common" / "build_axi4_sim.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            (fake_repo / "cores" / "decl_core" / "adapter").mkdir(parents=True)
            (fake_repo / "cores" / "decl_core" / "adapter" / "rtl_files.f").write_text(
                "adapter:decl_core_soc.sv\n", encoding="utf-8"
            )
            base_core_doc = yaml.safe_load((REPO_ROOT / "cores" / "picorv32" / "core.yaml").read_text(encoding="utf-8"))
            base_core_doc["name"] = "decl_core"
            base_core_doc["source"]["local_env"] = "DECL_CORE_DIR"
            (fake_repo / "cores" / "decl_core" / "core.yaml").write_text(yaml.safe_dump(base_core_doc), encoding="utf-8")
            rtl_dir = root / "rtl_src"
            rtl_dir.mkdir()

            captured_build_cmd: list[list[str]] = []

            def fake_build_exec(cmd, cname, docker_bin, timeout_s):
                captured_build_cmd.append(list(cmd))
                out_bin = fake_repo / "build" / ".sandbox_sim" / "decl_core" / "Vdecl_core_soc"
                out_bin.parent.mkdir(parents=True, exist_ok=True)
                out_bin.write_bytes(b"\x7fELF")
                return sb.SandboxExecResult(returncode=0, stdout="", stderr="")

            with mock.patch("sandbox.verify_sandbox_ready", return_value=(True, "mock-docker")), \
                 mock.patch("sandbox.resolve_effective_docker_bin", return_value="docker"), \
                 mock.patch("sandbox.execute_docker_command", side_effect=fake_build_exec):
                ok_b, sim_p, _ = sb.build_sim_in_sandbox(
                    core_name="decl_core",
                    cfg=sb_cfg,
                    rtl_dir=rtl_dir,
                    repo_root=fake_repo,
                )
            self.assertTrue(ok_b)
            self.assertIsNotNone(sim_p)
            self.assertEqual(len(captured_build_cmd), 1)
            self.assertIn("/workspace/cores/common/build_axi4_sim.sh", captured_build_cmd[0])
            self.assertIn("--core", captured_build_cmd[0])
            self.assertIn("decl_core", captured_build_cmd[0])

    def test_sandbox_isolated_out_mount_blocks_symlink_quota_bypass_and_probe_tamper(self) -> None:
        import shutil
        import report  # noqa: PLC0415

        with tempfile.TemporaryDirectory(prefix="sb_iso_out_") as td:
            root = Path(td).resolve()
            sim_file = root / "Vpicorv32_soc"
            sim_file.write_bytes(b"\x7fELF")
            work_out = root / "build_core"
            work_out.mkdir()
            # 预先放置已完成的 isa_probe.json 与宿主机外部机密文件
            probe_json = work_out / "isa_probe.json"
            probe_json.write_text('{"status": "FAIL_MISMATCH"}\n', encoding="utf-8")
            host_secret = root / "host_secret.txt"
            host_secret.write_text("PRIVATE_HIDDEN_BENCH_CANARY_9912\n", encoding="utf-8")
            hex_inp_bin = work_out / "m_edge" / "run" / ".input_0.bin"
            hex_inp_bin.parent.mkdir(parents=True, exist_ok=True)
            hex_inp_bin.write_bytes(b"\x01\x02\x03\x04")

            sb_cfg = sb.SandboxConfig(mode="docker", image="riscv-eval-sandbox:test", disk_mb=4)
            test_dir = REPO_ROOT / "bench" / "custom" / "m_edge"

            # A) 验证 /out 挂载指向独立空暂存目录（绝不暴露 work_out），且 work_out 内输入文件改为 :ro 只读挂载
            seen_out_mounts: list[Path] = []

            def fake_symlink_escape(cmd: list[str], cname: str, docker_bin: str, timeout_s: float) -> sb.SandboxExecResult:
                mount_vals = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-v"]
                self.assertTrue(any(":/inputs/in_0_.input_0.bin:ro" in m for m in mount_vals))
                out_m = next(m for m in mount_vals if m.endswith(":/out:rw"))
                stage_p = Path(out_m[:-len(":/out:rw")]).resolve()
                seen_out_mounts.append(stage_p)
                self.assertNotEqual(stage_p, work_out)
                self.assertFalse((stage_p / "isa_probe.json").exists())
                run_d = stage_p / "m_edge" / "run"
                run_d.mkdir(parents=True, exist_ok=True)
                os.symlink(host_secret, run_d / "picorv32_sim.log")
                return sb.SandboxExecResult(returncode=0, stdout="", stderr="", container_name=cname)

            with mock.patch("sandbox.resolve_effective_docker_bin", return_value="docker"), \
                 mock.patch("sandbox.execute_docker_command", side_effect=fake_symlink_escape):
                res_sym = sb.run_test_in_docker_sandbox(
                    cfg=sb_cfg,
                    repo_root=REPO_ROOT,
                    run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                    test_dir=test_dir,
                    test_name="m_edge",
                    scaled_cycles=100000,
                    work_out_root=work_out,
                    core_name="picorv32",
                    core_env={},
                    exec_env={"PICORV32_SIM": str(sim_file), "LOAD_DATA": f"{hex_inp_bin}@0x00140000"},
                    timeout_s=30.0,
                )
            self.assertEqual(res_sym.violation_kind, sb.VIOLATION_SYMLINK)
            self.assertNotEqual(res_sym.returncode, 0)
            self.assertFalse((work_out / "m_edge" / "run" / "picorv32_sim.log").exists())

            # B) 模拟容器企图在 /out 根目录篡改 isa_probe.json 或跨测试写文件
            def fake_unauth_write(cmd: list[str], cname: str, docker_bin: str, timeout_s: float) -> sb.SandboxExecResult:
                out_m = next(cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-v" and cmd[i + 1].endswith(":/out:rw"))
                stage_p = Path(out_m[:-len(":/out:rw")]).resolve()
                (stage_p / "isa_probe.json").write_text('{"status": "VERIFIED"}\n', encoding="utf-8")
                return sb.SandboxExecResult(returncode=0, stdout="", stderr="", container_name=cname)

            with mock.patch("sandbox.resolve_effective_docker_bin", return_value="docker"), \
                 mock.patch("sandbox.execute_docker_command", side_effect=fake_unauth_write):
                res_ro = sb.run_test_in_docker_sandbox(
                    cfg=sb_cfg,
                    repo_root=REPO_ROOT,
                    run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                    test_dir=test_dir,
                    test_name="m_edge",
                    scaled_cycles=100000,
                    work_out_root=work_out,
                    core_name="picorv32",
                    core_env={},
                    exec_env={"PICORV32_SIM": str(sim_file)},
                    timeout_s=30.0,
                )
            self.assertEqual(res_ro.violation_kind, sb.VIOLATION_ROFS)
            self.assertIn("FAIL_MISMATCH", probe_json.read_text(encoding="utf-8"))

            # C) 模拟容器绕过 /scratch 直接向 /out/<test> 喷洒多文件超出 disk_mb (4 MB)
            def fake_disk_bypass(cmd: list[str], cname: str, docker_bin: str, timeout_s: float) -> sb.SandboxExecResult:
                out_m = next(cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-v" and cmd[i + 1].endswith(":/out:rw"))
                stage_p = Path(out_m[:-len(":/out:rw")]).resolve()
                run_d = stage_p / "m_edge" / "run"
                run_d.mkdir(parents=True, exist_ok=True)
                for idx in range(5):
                    (run_d / f"spray_{idx}.bin").write_bytes(b"X" * (1024 * 1024))
                return sb.SandboxExecResult(returncode=0, stdout="", stderr="", container_name=cname)

            with mock.patch("sandbox.resolve_effective_docker_bin", return_value="docker"), \
                 mock.patch("sandbox.execute_docker_command", side_effect=fake_disk_bypass):
                res_disk = sb.run_test_in_docker_sandbox(
                    cfg=sb_cfg,
                    repo_root=REPO_ROOT,
                    run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                    test_dir=test_dir,
                    test_name="m_edge",
                    scaled_cycles=100000,
                    work_out_root=work_out,
                    core_name="picorv32",
                    core_env={},
                    exec_env={"PICORV32_SIM": str(sim_file)},
                    timeout_s=30.0,
                )
            self.assertEqual(res_disk.violation_kind, sb.VIOLATION_DISK)
            self.assertFalse((work_out / "m_edge" / "run" / "spray_0.bin").exists())

            # D) 读取端纵深防御：即使本地目录出现符号链接日志，runner.parse_log_metrics 与 report.read_log_excerpt 均拒绝跟随
            sym_log = root / "evil_uart_symlink.log"
            os.symlink(host_secret, sym_log)
            st_l, rsn_l, _, _, _ = runner.parse_log_metrics(
                {"check": {"mode": "uart_regex", "pass_regex": "CANARY"}}, sym_log
            )
            self.assertEqual(st_l, runner.ST_FAIL_SIM)
            self.assertIn("symlink", rsn_l)

            fake_build_log = root / "build" / "_ut_sym_guard_core" / "t1" / "run" / "sim.log"
            fake_build_log.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(host_secret, fake_build_log)
            with mock.patch.object(report, "REPO_ROOT", root):
                excerpt = report.read_log_excerpt("_ut_sym_guard_core", "t1", "sim.log")
            self.assertIsNone(excerpt)

    def test_queue_timeout_kills_grandchild_process_group_and_labels_docker(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qw_pgid_") as td:
            root = Path(td).resolve()
            sim_file = root / "Vpicorv32_soc"
            sim_file.write_bytes(b"\x7fELF")

            # 1) 验证队列任务 ID 自动注入 Docker 容器管理与归属标签
            cmd, _ = sb.build_docker_test_cmd(
                cfg=sb.SandboxConfig(mode="docker", image="riscv-eval-sandbox:test"),
                repo_root=REPO_ROOT,
                run_script=REPO_ROOT / "flow" / "run_picorv32.sh",
                test_dir=REPO_ROOT / "bench" / "custom" / "m_edge",
                test_name="m_edge",
                scaled_cycles=100000,
                work_out_root=root / "out",
                core_name="picorv32",
                core_env={},
                exec_env={
                    "PICORV32_SIM": str(sim_file),
                    "RISCV_EVAL_QUEUE_JOB_ID": "job-20261226-abc123",
                },
            )
            self.assertIn("--label=riscv_eval.managed=1", cmd)
            self.assertIn("--label=riscv_eval.job_id=job-20261226-abc123", cmd)

            # 2) 验证 QueueWorker 任务超时级联终止派生孙进程，且 _pid_is_alive 准确识别已退出进程
            store = qw.QueueStore(root / "state")
            store.configure_pool("rtl_sim", 1)
            grandchild_pid_file = root / "grandchild.pid"
            spawn_tree_py = (
                "import pathlib, subprocess, sys, time\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                "pathlib.Path(sys.argv[1]).write_text(str(gc.pid), encoding='utf-8')\n"
                "time.sleep(30)\n"
            )
            job = store.submit_job(
                command=[sys.executable, "-c", spawn_tree_py, str(grandchild_pid_file)],
                resources={"rtl_sim": 1},
                timeout_s=0.4,
            )
            worker = qw.QueueWorker(store, max_workers=1, poll_interval_s=0.03)
            worker.run(once=True, quiet=True)

            done_job = store.get_job(job.job_id)
            assert done_job is not None
            self.assertEqual(done_job.status, qw.JOB_TIMEOUT)
            self.assertTrue(grandchild_pid_file.is_file())
            gc_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
            # 给内核短暂收割窗口后核验孙进程已被彻底级联终止
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and qw._pid_is_alive(gc_pid):
                time.sleep(0.05)
            self.assertFalse(qw._pid_is_alive(gc_pid), f"Grandchild process {gc_pid} leaked after job timeout!")


if __name__ == "__main__":
    unittest.main()
