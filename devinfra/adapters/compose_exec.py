"""Compose 变更执行器：流式执行、超时进程组清理、输出脱敏与逃生透传命令。"""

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
from ..errors import DaemonError, DevError
from ..ports import CmdResult
from .compose_config import ComposeConfigReader

ExecFn = Callable[..., subprocess.CompletedProcess[str]]
StreamFn = Callable[
    [int, list[str], float | None, Callable[[ExecutionEvent], None] | None],
    tuple[int, bool, str],
]


class ComposeExecutor:
    """执行 Compose 计划与透传命令；读写配置委托给 ComposeConfigReader。"""

    def __init__(
        self,
        root: Path,
        reader: ComposeConfigReader,
        *,
        exec_fn: ExecFn,
        stream_fn: StreamFn,
    ) -> None:
        self.root: Path = Path(root).resolve()
        self._reader: ComposeConfigReader = reader
        self._exec_fn: ExecFn = exec_fn
        self._stream_fn: StreamFn = stream_fn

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
                rc, timed_out, err_tail = self._stream_fn(idx, argv, step.timeout, on_event)
                duration_ms = int((time.monotonic() - start) * 1000)
                if timed_out:
                    st = "unknown"
                    final_status = "unknown"
                    rc = 124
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

    def run_streamed(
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
        proc = self._exec_fn(argv, capture=False, timeout=None)
        return CmdResult(returncode=proc.returncode)

    def logs(self, service: str, *, follow: bool, tail: int | None) -> CmdResult:
        log_args = ["logs"]
        if follow:
            log_args.append("-f")
        if tail is not None:
            log_args += ["--tail", str(tail)]
        log_args.append(service)
        argv = compose_base_argv(self.root, ("*",), progress=False) + log_args
        proc = self._exec_fn(argv, capture=False, timeout=None)
        return CmdResult(returncode=proc.returncode)

    def passthrough(self, args: list[str]) -> CmdResult:
        argv = compose_base_argv(self.root, (), progress=False) + list(args)
        try:
            proc = self._exec_fn(argv, capture=False, timeout=None)
        finally:
            self._reader.invalidate_cache()
        return CmdResult(returncode=proc.returncode)
