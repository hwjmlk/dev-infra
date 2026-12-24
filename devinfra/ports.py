"""外部依赖端口 Protocol：app 层只依赖这些接口，测试用内存 Fake 实现。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .domain.models import ComposeModel, ContainerInfo, SettingsSnapshot
from .domain.planner import ExecutionEvent, ExecutionPlan, ExecutionReport


@dataclass(frozen=True)
class CmdResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class ComposePort(Protocol):
    """Compose 门面：配置读取、计划执行与子进程透传。"""

    @property
    def project_name(self) -> str: ...

    def model(self) -> ComposeModel: ...

    def settings(self) -> SettingsSnapshot: ...

    def config_hashes(self) -> dict[str, str]: ...

    def invalidate_cache(self) -> None: ...

    def execute(
        self,
        plan: ExecutionPlan,
        *,
        dry_run: bool = False,
        on_event: Callable[[ExecutionEvent], None] | None = None,
    ) -> ExecutionReport: ...

    def exec_container(self, service: str, cmd: list[str], *, tty: bool) -> CmdResult: ...

    def logs(self, service: str, *, follow: bool, tail: int | None) -> CmdResult: ...

    def passthrough(self, args: list[str]) -> CmdResult: ...


class LockPort(Protocol):
    """项目锁：变更用排他锁（shared=False），dry-run 决策用共享锁（shared=True）。"""

    def lock(self, command: str, *, shared: bool = False) -> AbstractContextManager[None]: ...


class RuntimeProbePort(Protocol):
    """宿主机/容器运行态探测与容器内管理操作。"""

    def containers(self, project: str) -> list[ContainerInfo]: ...

    def docker_mem_total(self) -> int | None: ...

    def compose_version(self) -> str | None: ...

    def image_ids(self, refs: list[str]) -> dict[str, str]: ...

    def image_volumes(self, refs: list[str]) -> dict[str, tuple[str, ...]]:
        """镜像声明的 VOLUME 路径（仅返回成功 inspect 的镜像；未 pull 的镜像省略）。"""
        ...

    def recent_logs(self, container_name: str, tail: int = 30) -> str: ...

    def listeners(self) -> dict[int, tuple[str, str]] | None: ...

    def docker_port_owners(self) -> dict[int, str]: ...

    def port_in_use(self, port: int) -> bool: ...

    def can_resolve(self, host: str) -> bool: ...

    def mysql_auth_ok(self, container_name: str, password: str) -> bool | None:
        """True=登录成功，False=认证失败，None=无法完成探测。"""
        ...

    def credential_auth_ok(
        self, service: str, container_name: str, password: str
    ) -> bool | None:
        """按服务类型验证凭据；未知服务返回 None。"""
        ...

    def exec_in_container(
        self,
        container_name: str,
        cmd: list[str],
        *,
        env: dict[str, str] | None = None,
        stdin_text: str = "",
        timeout: float = 30.0,
    ) -> CmdResult: ...


class EnvStorePort(Protocol):
    @property
    def dotenv_path(self) -> Path: ...

    @property
    def example_path(self) -> Path: ...

    def dotenv_exists(self) -> bool: ...

    def dotenv_mode(self) -> int | None: ...

    def example_exists(self) -> bool: ...

    def example_keys(self) -> frozenset[str]: ...

    def read_text(self) -> str: ...

    def write_env_atomic(self, content: str) -> None: ...

    def write_example(self, content: str) -> None: ...
