"""SubprocessCompose：ComposePort 的门面实现，组合配置读取器与执行器。

执行约束：
- 绝不自动重试变更/逃生命令（非零只执行一次）；只有只读读取在非法 host 失败时降级重读一次。
- timeout=None 原样传给 subprocess（永不超时）；流式执行超时杀子进程后状态标 unknown（不谎称未生效）。
- 密钥放 Secret；派生端口环境（如 NACOS_GRPC_PORT 按 port_offsets 自动派生）对 model/settings/hash/execute 一致注入。
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

from ..domain.models import ComposeModel, SettingsSnapshot
from ..domain.planner import ExecutionEvent, ExecutionPlan, ExecutionReport
from ..domain.specs import Spec
from ..errors import DaemonError, DevError
from ..ports import CmdResult
from .compose_config import (
    DEFAULT_PROJECT_NAME,
    SAFE_HOST_OVERRIDES,
    ComposeConfigReader,
)
from .compose_exec import ComposeExecutor


class SubprocessCompose:
    def __init__(self, root: Path, spec: Spec, process_env: dict[str, str] | None = None) -> None:
        self.root: Path = Path(root).resolve()
        self._process_env: dict[str, str] = (
            dict(os.environ) if process_env is None else dict(process_env)
        )
        self._reader: ComposeConfigReader = ComposeConfigReader(
            self.root, spec, self._process_env, exec_fn=self._exec
        )
        self._executor: ComposeExecutor = ComposeExecutor(
            self.root,
            self._reader,
            exec_fn=self._exec,
            stream_fn=self._run_streamed,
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
        return self._executor.execute(plan, dry_run=dry_run, on_event=on_event)

    def _run_streamed(
        self,
        idx: int,
        argv: list[str],
        timeout: float | None,
        on_event: Callable[[ExecutionEvent], None] | None,
    ) -> tuple[int, bool, str]:
        return self._executor.run_streamed(idx, argv, timeout, on_event)

    # ==================== 容器内命令与逃生透传 ====================

    def exec_container(self, service: str, cmd: list[str], *, tty: bool) -> CmdResult:
        return self._executor.exec_container(service, cmd, tty=tty)

    def logs(self, service: str, *, follow: bool, tail: int | None) -> CmdResult:
        return self._executor.logs(service, follow=follow, tail=tail)

    def passthrough(self, args: list[str]) -> CmdResult:
        return self._executor.passthrough(args)


__all__ = [
    "DEFAULT_PROJECT_NAME",
    "SAFE_HOST_OVERRIDES",
    "SubprocessCompose",
]
