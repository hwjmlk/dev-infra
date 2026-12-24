"""Compose 变更执行器：流式执行、超时进程组清理、输出脱敏与逃生透传命令。"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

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
