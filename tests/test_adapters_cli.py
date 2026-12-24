"""适配器与端口契约测试：零自动重试、流式四态与脱敏、共享/排他文件锁、派生端口注入。"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import cast, final

from devinfra.adapters.compose_cli import SubprocessCompose
from devinfra.adapters.env_store import FileEnvStore
from devinfra.adapters.lock import FileLockPort
from devinfra.adapters.runtime_probe import classify_mysql_auth, parse_lsof, parse_port_map
from devinfra.domain.planner import (
    ExecutionEvent,
    ExecutionPlan,
    OutputLine,
    Step,
    StepFinished,
    StepStarted,
    build_clean_plan,
)
from devinfra.domain.specs import Spec, load_spec
from devinfra.domain.values import Secret
from devinfra.errors import DaemonError, ProjectLockError
from devinfra.ports import ComposePort
from tests.helpers import REPO_ROOT, FakeCompose, make_model

RunnerFn = Callable[
    [list[str], float | None, dict[str, str] | None],
    subprocess.CompletedProcess[str],
]


class RecordingCompose(SubprocessCompose):
    """通过重写 _exec 注入只读 config 脚本，记录每次调用的 argv/timeout/env。"""

    def __init__(
        self, root: Path, spec: Spec, handler: RunnerFn, process_env: dict[str, str] | None = None
    ) -> None:
        super().__init__(root, spec, process_env=process_env)
        self.handler: RunnerFn = handler
        self.calls: list[tuple[list[str], float | None, dict[str, str] | None]] = []

    def _exec(
        self,
        argv: list[str],
        *,
        capture: bool = True,
        extra_env: dict[str, str] | None = None,
        timeout: float | None = 60.0,
        include_derived: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        _ = (capture, include_derived)
        self.calls.append((list(argv), timeout, dict(extra_env) if extra_env else None))
        return self.handler(argv, timeout, extra_env)


@final
class ScriptedStreamCompose(SubprocessCompose):
    """测试 execute 编排（四态/首错即停/事件顺序）时注入 _run_streamed 脚本。"""

    def __init__(self, root: Path, spec: Spec, script: list[tuple[int, bool, str]]) -> None:
        super().__init__(root, spec, process_env={"PATH": os.environ.get("PATH", "")})
        self.script: list[tuple[int, bool, str]] = script
        self.stream_calls: list[int] = []

    def run_real_stream(
        self, argv: list[str], timeout: float | None
    ) -> tuple[int, bool, str, list[ExecutionEvent]]:
        events: list[ExecutionEvent] = []
        rc, timed_out, tail = super()._run_streamed(0, argv, timeout, events.append)
        return rc, timed_out, tail, events

    def _run_streamed(
        self,
        idx: int,
        argv: list[str],
        timeout: float | None,
        on_event: Callable[[ExecutionEvent], None] | None,
    ) -> tuple[int, bool, str]:
        _ = (argv, timeout)
        self.stream_calls.append(idx)
        rc, timed_out, tail = self.script[min(idx, len(self.script) - 1)]
        if on_event is not None and tail:
            on_event(OutputLine(index=idx, stream="stderr", line=tail))
        return rc, timed_out, tail


def _cp(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


class EscapeHatchRegressionTests(unittest.TestCase):
    def _make(self, root: Path, rc: int) -> RecordingCompose:
        def handler(
            _argv: list[str], _t: float | None, _e: dict[str, str] | None
        ) -> subprocess.CompletedProcess[str]:
            return _cp(rc=rc, stderr="exit failure")

        return RecordingCompose(root, load_spec(REPO_ROOT / "spec.toml"), handler)

    def test_exec_nonzero_runs_exactly_once_without_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            c = self._make(Path(d), rc=7)
            res = c.exec_container("mysql", ["sh", "-c", "echo hi > /tmp/x"], tty=False)
            self.assertEqual(res.returncode, 7)
            self.assertEqual(len(c.calls), 1, "非幂等 exec 失败后绝不可自动重试")
            self.assertIsNone(c.calls[0][1])
            self.assertIn("exec", c.calls[0][0])

    def test_logs_follow_and_passthrough_no_timeout_no_retry(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            c = self._make(Path(d), rc=1)
            self.assertEqual(c.logs("kafka", follow=True, tail=10).returncode, 1)
            self.assertEqual(c.passthrough(["events"]).returncode, 1)
            self.assertEqual(len(c.calls), 2)
            for _argv, timeout, _env in c.calls:
                self.assertIsNone(timeout)

    def test_missing_docker_binary_raises_daemon_error_exit4(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            c = SubprocessCompose(
                Path(d),
                load_spec(REPO_ROOT / "spec.toml"),
                process_env={"PATH": "/nonexistent-dir-xyz"},
            )
            with self.assertRaises(DaemonError) as cm:
                c.exec_container("mysql", ["true"], tty=False)
            self.assertEqual(cm.exception.exit_code, 4)


class StreamExecutionTests(unittest.TestCase):
    def test_first_step_failure_status_failed_and_events_emitted(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            c = ScriptedStreamCompose(
                Path(d),
                load_spec(REPO_ROOT / "spec.toml"),
                [(1, False, "port already allocated"), (0, False, "")],
            )
            plan = ExecutionPlan(
                steps=(
                    Step("stop -t 20", ["docker", "compose", "stop", "-t", "20"], 80.0),
                    Step("rm", ["docker", "compose", "rm", "-f", "mysql"], 120.0),
                )
            )
            events: list[ExecutionEvent] = []
            rep = c.execute(plan, on_event=events.append)
            self.assertFalse(rep.ok)
            self.assertEqual(rep.status, "failed")
            self.assertEqual(len(rep.steps), 1)
            self.assertEqual(rep.steps[0].status, "failed")
            self.assertIn("port already allocated", rep.steps[0].stderr_tail)
            self.assertEqual(c.stream_calls, [0])
            self.assertTrue(any(isinstance(e, StepStarted) for e in events))
            self.assertTrue(
                any(isinstance(e, StepFinished) and e.status == "failed" for e in events)
            )

    def test_second_step_failure_status_partially_applied(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            c = ScriptedStreamCompose(
                Path(d),
                load_spec(REPO_ROOT / "spec.toml"),
                [(0, False, ""), (3, False, "rm failed")],
            )
            plan = ExecutionPlan(
                steps=(
                    Step("stop -t 20", ["docker", "compose", "stop", "-t", "20", "mysql"], 80.0),
                    Step("rm", ["docker", "compose", "rm", "-f", "mysql"], 120.0),
                )
            )
            rep = c.execute(plan)
            self.assertFalse(rep.ok)
            self.assertEqual(rep.status, "partially_applied")
            self.assertEqual([s.status for s in rep.steps], ["succeeded", "failed"])
            self.assertEqual(c.stream_calls, [0, 1])

    def test_timeout_status_unknown_not_lying_not_applied(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            c = ScriptedStreamCompose(
                Path(d),
                load_spec(REPO_ROOT / "spec.toml"),
                [(0, True, "still pulling...")],
            )
            plan = build_clean_plan(Path(d))
            dry = c.execute(plan, dry_run=True)
            self.assertTrue(dry.ok and dry.dry_run)
            self.assertEqual(c.stream_calls, [])

            rep = c.execute(plan)
            self.assertFalse(rep.ok)
            self.assertEqual(rep.status, "unknown")
            self.assertEqual(rep.steps[0].status, "unknown")
            self.assertEqual(rep.steps[0].returncode, 124)

    def test_real_stream_subprocess_lines_and_timeout_kill(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            c = ScriptedStreamCompose(Path(d), load_spec(REPO_ROOT / "spec.toml"), [(0, False, "")])
            rc, timed_out, tail, events = c.run_real_stream(
                ["/bin/sh", "-c", "printf 'hello-line\\n'; printf 'err-line\\n' >&2"], 5.0
            )
            self.assertEqual((rc, timed_out), (0, False))
            lines = [e.line for e in events if isinstance(e, OutputLine)]
            self.assertIn("hello-line", lines)
            self.assertIn("err-line", lines)
            self.assertIn("err-line", tail)

            t0 = time.monotonic()
            rc2, timed_out2, _tail2, _ev = c.run_real_stream(
                ["/bin/sh", "-c", "echo started; sleep 5"], 0.4
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(rc2, 124)
            self.assertTrue(timed_out2)
            self.assertLess(elapsed, 3.5, f"超时强杀后应及时返回，实际耗时 {elapsed:.2f}s")

    def test_real_stream_output_redacts_dotenv_secrets(self) -> None:
        raw_pw = "StreamSecretPass123456"
        interp = json.dumps({"name": "x", "services": {}})

        def handler(
            argv: list[str], _t: float | None, _e: dict[str, str] | None
        ) -> subprocess.CompletedProcess[str]:
            if "--environment" in argv:
                return _cp(0, f"MYSQL_ROOT_PASSWORD={raw_pw}\n")
            return _cp(0, interp)

        class SecretStreamCompose(RecordingCompose):
            def run_stream(self, argv: list[str]) -> tuple[str, str]:
                evs: list[ExecutionEvent] = []
                _rc, _to, tail = super()._run_streamed(0, argv, 5.0, evs.append)
                lines = [e.line for e in evs if isinstance(e, OutputLine)]
                return "\n".join(lines), tail

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".env").write_text(f"MYSQL_ROOT_PASSWORD={raw_pw}\n", encoding="utf-8")
            c = SecretStreamCompose(root, load_spec(REPO_ROOT / "spec.toml"), handler)
            ev_lines, tail = c.run_stream(["/bin/sh", "-c", f"printf 'pw={raw_pw}\\n'"])
            self.assertNotIn(raw_pw, ev_lines + tail)
            self.assertIn("********", ev_lines + tail)


class DerivedPortTests(unittest.TestCase):
    """真实 docker compose config（不启动任何容器）验证 NACOS_GRPC_PORT 派生一致性。"""

    def _write_stack(self, root: Path, env_text: str) -> None:
        (root / "compose.yaml").write_text(
            "name: derived-port-test\n"
            + "services:\n"
            + "  nacos:\n"
            + "    image: nacos/nacos-server:v3.3.1\n"
            + "    ports:\n"
            + '      - "${BIND_ADDR:-127.0.0.1}:${NACOS_PORT:-8848}:8848"\n'
            + '      - "${BIND_ADDR:-127.0.0.1}:${NACOS_GRPC_PORT:-9848}:9848"\n',
            encoding="utf-8",
        )
        (root / ".env").write_text(env_text, encoding="utf-8")

    def test_nacos_grpc_derived_when_omitted_and_respected_when_explicit(self) -> None:
        env = dict(os.environ)
        env.pop("NACOS_PORT", None)
        env.pop("NACOS_GRPC_PORT", None)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self._write_stack(root, "NACOS_PORT=43384\n")
            c = SubprocessCompose(root, load_spec(REPO_ROOT / "spec.toml"), process_env=env)
            svc = c.model().services["nacos"]
            pb0 = svc.port_for_container(8848)
            pb1 = svc.port_for_container(9848)
            assert pb0 is not None and pb1 is not None
            self.assertEqual(pb0.host_port, 43384)
            self.assertEqual(pb1.host_port, 44384)
            st = c.settings()
            self.assertEqual(st.get("NACOS_GRPC_PORT"), "44384")
            self.assertEqual(st.source("NACOS_GRPC_PORT"), "派生（port_offsets）")
            self.assertTrue(c.config_hashes().get("nacos"))

            # 显式指定 NACOS_GRPC_PORT 时不自动覆盖
            self._write_stack(root, "NACOS_PORT=43384\nNACOS_GRPC_PORT=45555\n")
            c.invalidate_cache()
            svc2 = c.model().services["nacos"]
            assert svc2 is not None
            pb2 = svc2.port_for_container(9848)
            assert pb2 is not None
            self.assertEqual(pb2.host_port, 45555)

            # `.env` 中空串 `NACOS_GRPC_PORT=` 对齐 Compose `:-` 语义视为未显式设置，仍自动派生
            self._write_stack(root, "NACOS_PORT=43384\nNACOS_GRPC_PORT=\n")
            c.invalidate_cache()
            self.assertEqual(c.settings().get("NACOS_GRPC_PORT"), "44384")

    def test_model_and_settings_secret_splitting(self) -> None:
        interp = json.dumps(
            {
                "name": "x",
                "services": {
                    "mysql": {
                        "image": "mysql:8.4.13",
                        "mem_limit": 1073741824,
                        "ports": [{"target": 3306, "published": 3306}],
                    },
                },
            }
        )
        raw = json.dumps(
            {
                "services": {
                    "mysql": {
                        "image": "mysql:8.4.13",
                        "ports": ["${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306"],
                    },
                },
            }
        )

        def handler(
            argv: list[str], _t: float | None, extra_env: dict[str, str] | None
        ) -> subprocess.CompletedProcess[str]:
            _ = extra_env
            if "--no-interpolate" in argv:
                return _cp(0, raw)
            if "--environment" in argv:
                return _cp(
                    0,
                    "MYSQL_ROOT_PASSWORD=plainpw1234567890\nMYSQL_PORT=3306\nBIND_ADDR=127.0.0.1\n",
                )
            if "--hash" in argv:
                return _cp(0, "mysql abc123hash\n")
            return _cp(0, interp)

        with tempfile.TemporaryDirectory() as d:
            c = RecordingCompose(Path(d), load_spec(REPO_ROOT / "spec.toml"), handler)
            m = c.model()
            self.assertEqual(m.services["mysql"].image, "mysql:8.4.13")
            self.assertEqual(m.port_vars[0].var, "MYSQL_PORT")
            self.assertEqual(c.config_hashes(), {"mysql": "abc123hash"})
            snap = c.settings()
            sec = snap.get_secret("MYSQL_ROOT_PASSWORD")
            assert isinstance(sec, Secret)
            self.assertEqual(sec.expose(), "plainpw1234567890")
            self.assertNotIn("plainpw1234567890", repr(snap))
            self.assertEqual(snap.get("MYSQL_PORT"), "3306")
            self.assertNotIn("MYSQL_ROOT_PASSWORD", snap.values)

    def test_model_and_derived_env_share_single_no_interpolate_call(self) -> None:
        interp = json.dumps(
            {
                "name": "x",
                "services": {
                    "nacos": {
                        "image": "nacos/nacos-server:v3.3.1",
                        "mem_limit": 1073741824,
                        "ports": [
                            {"target": 8848, "published": 14384},
                            {"target": 9848, "published": 15384},
                        ],
                    }
                },
            }
        )
        raw = json.dumps(
            {
                "services": {
                    "nacos": {
                        "image": "nacos/nacos-server:v3.3.1",
                        "ports": [
                            "${BIND_ADDR:-127.0.0.1}:${NACOS_PORT:-8848}:8848",
                            "${BIND_ADDR:-127.0.0.1}:${NACOS_GRPC_PORT:-9848}:9848",
                        ],
                    }
                },
            }
        )
        calls: list[list[str]] = []

        def handler(
            argv: list[str], _t: float | None, extra_env: dict[str, str] | None
        ) -> subprocess.CompletedProcess[str]:
            _ = extra_env
            calls.append(list(argv))
            if "--no-interpolate" in argv:
                return _cp(0, raw)
            if "--environment" in argv:
                return _cp(0, "NACOS_PORT=14384\nNACOS_GRPC_PORT=15384\nBIND_ADDR=127.0.0.1\n")
            return _cp(0, interp)

        def no_interp_count() -> int:
            return sum(1 for argv in calls if "--no-interpolate" in argv)

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".env").write_text("NACOS_PORT=14384\n", encoding="utf-8")
            c = RecordingCompose(
                root,
                load_spec(REPO_ROOT / "spec.toml"),
                handler,
                process_env={"PATH": os.environ.get("PATH", "")},
            )
            snap = c.settings()
            self.assertEqual(snap.get("NACOS_GRPC_PORT"), "15384")
            self.assertEqual(no_interp_count(), 1)
            m = c.model()
            self.assertEqual(m.port_vars[0].var, "NACOS_PORT")
            self.assertEqual(no_interp_count(), 1, "model() 应复用已缓存的未插值配置")

            c.invalidate_cache()
            _ = c.model()
            self.assertEqual(no_interp_count(), 2)
            _ = c.settings()
            self.assertEqual(no_interp_count(), 2, "settings 派生端口应复用 model 已取的未插值配置")

    def test_raw_config_single_flight_under_concurrent_model_and_settings(self) -> None:
        interp = json.dumps(
            {
                "name": "x",
                "services": {
                    "nacos": {
                        "image": "nacos/nacos-server:v3.3.1",
                        "mem_limit": 1073741824,
                        "ports": [
                            {"target": 8848, "published": 14384},
                            {"target": 9848, "published": 15384},
                        ],
                    }
                },
            }
        )
        raw = json.dumps(
            {
                "services": {
                    "nacos": {
                        "image": "nacos/nacos-server:v3.3.1",
                        "ports": [
                            "${BIND_ADDR:-127.0.0.1}:${NACOS_PORT:-8848}:8848",
                            "${BIND_ADDR:-127.0.0.1}:${NACOS_GRPC_PORT:-9848}:9848",
                        ],
                    }
                }
            }
        )
        calls: list[list[str]] = []

        def handler(
            argv: list[str], _t: float | None, extra_env: dict[str, str] | None
        ) -> subprocess.CompletedProcess[str]:
            _ = extra_env
            calls.append(list(argv))
            if "--no-interpolate" in argv:
                time.sleep(0.15)
                return _cp(0, raw)
            if "--environment" in argv:
                return _cp(0, "NACOS_PORT=14384\nNACOS_GRPC_PORT=15384\nBIND_ADDR=127.0.0.1\n")
            return _cp(0, interp)

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".env").write_text("NACOS_PORT=14384\n", encoding="utf-8")
            c = RecordingCompose(
                root,
                load_spec(REPO_ROOT / "spec.toml"),
                handler,
                process_env={"PATH": os.environ.get("PATH", "")},
            )
            barrier = threading.Barrier(2)

            def worker(fn: Callable[[], object]) -> object:
                barrier.wait(timeout=3.0)
                return fn()

            t1 = threading.Thread(target=worker, args=(c.model,))
            t2 = threading.Thread(target=worker, args=(c.settings,))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())
            self.assertEqual(
                sum(1 for argv in calls if "--no-interpolate" in argv),
                1,
                "并行 model/settings 只应触发一次 --no-interpolate",
            )


class FileLockAndEnvStoreTests(unittest.TestCase):
    def test_file_lock_excludes_second_holder_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            l1, l2 = FileLockPort(root), FileLockPort(root)
            with l1.lock("up"):
                lock_file = root / ".dev-infra.lock"
                self.assertTrue(lock_file.is_file())
                meta = cast("dict[str, object]", json.loads(lock_file.read_text(encoding="utf-8")))
                self.assertEqual(meta["pid"], os.getpid())
                self.assertEqual(meta["command"], "up")
                with self.assertRaises(ProjectLockError) as cm:
                    with l2.lock("down"):
                        pass
                self.assertEqual(cm.exception.exit_code, 6)
            with l2.lock("down"):
                pass

    def test_shared_locks_coexist_but_block_and_blocked_by_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            l1, l2, l3 = FileLockPort(root), FileLockPort(root), FileLockPort(root)
            with l1.lock("dry-a", shared=True):
                with l2.lock("dry-b", shared=True):
                    with self.assertRaises(ProjectLockError):
                        with l3.lock("up"):
                            pass
            # 释放共享锁后排他锁可立即获取，且写锁期间共享锁不可进入
            with l3.lock("up"):
                with self.assertRaises(ProjectLockError):
                    with l1.lock("dry-c", shared=True):
                        pass

    def test_env_store_atomic_0600_and_keys(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            store = FileEnvStore(Path(d))
            store.write_env_atomic("A=1\nexport B=2 # comment\n")
            self.assertEqual(stat.S_IMODE(store.dotenv_mode() or 0), 0o600)
            self.assertIn("A=1", store.read_text())


class PortContractTests(unittest.TestCase):
    def _assert_compose_contract(self, p: ComposePort) -> None:
        model = p.model()
        self.assertTrue(model.services)
        self.assertTrue(model.project)
        hashes = p.config_hashes()
        for svc in model.services:
            if svc in hashes:
                self.assertTrue(hashes[svc])

    def test_fake_compose_satisfies_read_contract(self) -> None:
        fc = FakeCompose(Path("/tmp/fake"), model=make_model(["mysql"]), hashes={"mysql": "h"})
        self._assert_compose_contract(fc)

    def test_real_subprocess_compose_config_readonly(self) -> None:
        spec = load_spec(REPO_ROOT / "spec.toml")
        # 复制到临时目录执行，避免依赖开发机根目录是否已有 .env（真实使用中很常见）
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _ = shutil.copy2(REPO_ROOT / "compose.yaml", root / "compose.yaml")
            shutil.copytree(REPO_ROOT / "config", root / "config")
            c = SubprocessCompose(root, spec, process_env={"PATH": os.environ.get("PATH", "")})
            self._assert_compose_contract(c)
            model = c.model()
            self.assertEqual(len(model.services), 23)
            self.assertEqual(len(model.port_vars), 27)
            self.assertFalse(set(spec.vars) - model.referenced_vars)
            hashes = c.config_hashes()
            self.assertEqual(len(hashes), 23)
            self.assertFalse((root / ".env").exists())


class RuntimeProbeParseTests(unittest.TestCase):
    def test_classify_mysql_auth_distinguishes_denied_from_unreachable(self) -> None:
        self.assertIs(classify_mysql_auth(0, ""), True)
        self.assertIs(classify_mysql_auth(1, "ERROR 1045 (28000): Access denied for user"), False)
        self.assertIs(
            classify_mysql_auth(1, "Error response from daemon: No such container: x"), None
        )
        self.assertIs(
            classify_mysql_auth(1, "ERROR 2003 (HY000): Can't connect to MySQL server"), None
        )
        self.assertIs(classify_mysql_auth(1, "unexpected client failure"), None)
        self.assertIs(
            classify_mysql_auth(1, "Error response from daemon: No such container: x"), None
        )

    def test_parse_port_map_and_lsof(self) -> None:
        pm = parse_port_map("0.0.0.0:3306->3306/tcp, :::3306->3306/tcp, 127.0.0.1:9000->9000/tcp")
        self.assertEqual(pm, {3306: 3306, 9000: 9000})
        ls = parse_lsof("p123\ncjava\nnTCP *:8080 (LISTEN)\n")
        self.assertEqual(ls[8080], ("java", "123"))


if __name__ == "__main__":
    unittest.main()
