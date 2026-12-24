"""SubprocessCompose：ComposePort 实现，组合只读配置读取与流式变更执行。

执行约束：
- 绝不自动重试变更/逃生命令（非零只执行一次）；只有只读读取在非法 host 失败时降级重读一次。
- timeout=None 原样传给 subprocess（永不超时）；流式执行超时杀子进程后状态标 unknown（不谎称未生效）。
- 密钥放 Secret；派生端口环境（如 NACOS_GRPC_PORT 按 port_offsets 自动派生）对 model/settings/hash/execute 一致注入。
"""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from ..domain.models import ComposeModel, SettingsSnapshot
from ..domain.planner import (
    ExecutionEvent,
    ExecutionPlan,
    ExecutionReport,
    OutputLine,
    StepFinished,
    StepReport,
    StepStarted,
    compose_base_argv,
)
from ..domain.settings import redact_secrets
from ..domain.specs import Spec
from ..errors import DaemonError, DevError
from ..ports import CmdResult
from .compose_config import ComposeConfigReader


class SubprocessCompose:
    def __init__(self, root: Path, spec: Spec, process_env: dict[str, str] | None = None) -> None:
        self.root: Path = Path(root).resolve()
        self._process_env: dict[str, str] = (
            dict(os.environ) if process_env is None else dict(process_env)
        )
        self._reader: ComposeConfigReader = ComposeConfigReader(
            self.root, spec, self._process_env, exec_fn=self._exec
        )

    @property
    def project_name(self) -> str:
        return self._reader.project_name

    def invalidate_cache(self) -> None:
        self._reader.invalidate_cache()

    def _exec(
        self,
        argv: list[str],
        *,
        capture: bool = True,
        extra_env: dict[str, str] | None = None,
        timeout: float | None = 60.0,
        include_derived: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        env = self._reader.build_env(extra_env, include_derived)
        try:
            return subprocess.run(
                argv,
                cwd=str(self.root),
                text=True,
                capture_output=capture,
                env=env,
                timeout=timeout,
            )
        except FileNotFoundError:
            raise DaemonError(
                "未找到 docker 命令；请确认 Docker Desktop / Kiri 已安装并加入 PATH"
            ) from None
        except PermissionError:
            raise DaemonError("无权限执行 docker 命令") from None
        except subprocess.TimeoutExpired:
            raise DevError(
                f"命令超时（{timeout:g}s）：{' '.join(argv[:8])}...",
                code="exec_timeout",
                exit_code=5,
            ) from None
        except OSError as exc:
            raise DevError(f"执行命令失败：{exc}", code="os_error") from None

    # ==================== 只读模型 / 设置 / 哈希 ====================

    def model(self) -> ComposeModel:
        return self._reader.model()

    def config_hashes(self) -> dict[str, str]:
        return self._reader.config_hashes()

    def settings(self) -> SettingsSnapshot:
        return self._reader.settings()

    # ==================== 流式计划执行 ====================

    def execute(
        self,
        plan: ExecutionPlan,
        *,
        dry_run: bool = False,
        on_event: Callable[[ExecutionEvent], None] | None = None,
    ) -> ExecutionReport:
        if dry_run:
            steps = [
                StepReport(
                    action=s.action,
                    argv=list(s.argv),
                    returncode=0,
                    duration_ms=0,
                    status="succeeded",
                )
                for s in plan.steps
            ]
            return ExecutionReport(status="succeeded", steps=steps, dry_run=True)

        steps: list[StepReport] = []
        final_status = "succeeded"
        total = len(plan.steps)
        try:
            for idx, step in enumerate(plan.steps):
                argv = list(step.argv)
                if on_event is not None:
                    on_event(StepStarted(index=idx, total=total, action=step.action, argv=argv))
                start = time.monotonic()
                rc, timed_out, err_tail = self._run_streamed(idx, argv, step.timeout, on_event)
                duration_ms = int((time.monotonic() - start) * 1000)
                if timed_out:
                    st, final_status, rc = "unknown", "unknown", 124
                elif rc != 0:
                    st = "failed"
                    final_status = "failed" if idx == 0 else "partially_applied"
                else:
                    st = "succeeded"
                steps.append(
                    StepReport(
                        action=step.action,
                        argv=argv,
                        returncode=rc,
                        duration_ms=duration_ms,
                        stderr_tail=err_tail,
                        status=st,
                    )
                )
                if on_event is not None:
                    on_event(
                        StepFinished(
                            index=idx,
                            action=step.action,
                            returncode=rc,
                            status=st,
                            duration_ms=duration_ms,
                        )
                    )
                if st != "succeeded":
                    break
        finally:
            self._reader.invalidate_cache()
        return ExecutionReport(status=final_status, steps=steps, dry_run=False)

    def _run_streamed(
        self,
        idx: int,
        argv: list[str],
        timeout: float | None,
        on_event: Callable[[ExecutionEvent], None] | None,
    ) -> tuple[int, bool, str]:
        """Popen 双流按行读取并推入队列：主线程汇总尾部日志、强制超时与事件回调。"""
        env = self._reader.build_env()
        secret_vals: list[str] = []
        try:
            secret_vals = [s.expose() for s in self._reader.settings().secrets.values()]
        except DevError:
            secret_vals = []
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(self.root),
                env=env,
                text=True,
                bufsize=1,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=(os.name == "posix"),
            )
        except FileNotFoundError:
            raise DaemonError("未找到 docker 命令") from None
        except PermissionError:
            raise DaemonError("无权限执行 docker 命令") from None
        except OSError as exc:
            raise DevError(f"启动命令失败：{exc}", code="os_error") from None

        q: queue.Queue[tuple[str, str | None]] = queue.Queue()
        streams = [("stdout", proc.stdout), ("stderr", proc.stderr)]

        def reader(name: str, pipe: TextIO | None) -> None:
            try:
                if pipe is None:
                    return
                for raw in iter(pipe.readline, ""):
                    q.put((name, raw.rstrip("\n")))
            except (ValueError, OSError):
                pass
            finally:
                q.put((name, None))

        threads = [threading.Thread(target=reader, args=(n, p), daemon=True) for n, p in streams]
        for t in threads:
            t.start()

        tail: deque[str] = deque(maxlen=80)

        def emit_line(name: str, line: str) -> None:
            safe_line = redact_secrets(line, secret_vals)
            tail.append(f"[{name}] {safe_line}" if name == "stderr" else safe_line)
            if on_event is not None:
                on_event(OutputLine(index=idx, stream=name, line=safe_line))

        deadline = None if timeout is None else time.monotonic() + timeout
        closed = 0
        timed_out = False
        while closed < len(streams):
            wait_s = 0.1
            if deadline is not None:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    timed_out = True
                    # 杀掉整个进程组，避免子进程持有 stdout/stderr 管道导致超时返回被拖住
                    try:
                        if os.name == "posix":
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        else:
                            proc.kill()
                    except OSError:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                    break
                wait_s = min(0.2, max(0.05, remain))
            try:
                name, line = q.get(timeout=wait_s)
            except queue.Empty:
                continue
            if line is None:
                closed += 1
                continue
            emit_line(name, line)

        if timed_out:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        rc = proc.wait() if not timed_out else 124
        # 排空 reader 残留行，避免丢失退出瞬间最后几行错误
        end_drain = time.monotonic() + 1.0
        while time.monotonic() < end_drain:
            try:
                name, line = q.get(timeout=0.05)
            except queue.Empty:
                if proc.poll() is not None and not any(t.is_alive() for t in threads):
                    break
                continue
            if line is None:
                continue
            emit_line(name, line)

        for t in threads:
            t.join(timeout=0.5)
        for _name, pipe in streams:
            if pipe is not None:
                pipe.close()
        err_text = "\n".join(x for x in tail if x)[-1500:].strip()
        return int(rc), timed_out, err_text

    # ==================== 容器内命令与逃生透传 ====================

    def exec_container(self, service: str, cmd: list[str], *, tty: bool) -> CmdResult:
        flags = "-it" if tty else "-T"
        argv = compose_base_argv(self.root, ("*",), progress=False) + [
            "exec",
            flags,
            service,
            *cmd,
        ]
        proc = self._exec(argv, capture=False, timeout=None)
        return CmdResult(returncode=proc.returncode)

    def logs(self, service: str, *, follow: bool, tail: int | None) -> CmdResult:
        log_args = ["logs"]
        if follow:
            log_args.append("-f")
        if tail is not None:
            log_args += ["--tail", str(tail)]
        log_args.append(service)
        argv = compose_base_argv(self.root, ("*",), progress=False) + log_args
        proc = self._exec(argv, capture=False, timeout=None)
        return CmdResult(returncode=proc.returncode)

    def passthrough(self, args: list[str]) -> CmdResult:
        argv = compose_base_argv(self.root, (), progress=False) + list(args)
        try:
            proc = self._exec(argv, capture=False, timeout=None)
        finally:
            self._reader.invalidate_cache()
        return CmdResult(returncode=proc.returncode)


__all__ = ["SubprocessCompose"]
