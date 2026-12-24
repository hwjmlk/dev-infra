"""观测快照分片与 Result 容器（纯数据结构，零 IO）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import ClassVar, Generic, TypeVar, final

from .models import ComposeModel, ContainerInfo, RuntimeInfo, SettingsSnapshot
from .specs import Spec

T = TypeVar("T")


class Slice(StrEnum):
    MODEL = "model"
    SETTINGS = "settings"
    CONTAINERS = "containers"
    RUNTIME = "runtime"
    NETWORK = "network"
    CREDENTIALS = "credentials"
    VOLUMES = "volumes"


@final
class Result(Generic[T]):
    """显式结果容器：ok=True 时取 value；ok=False 时通过 error 给出原因。"""

    __slots__: ClassVar[tuple[str, ...]] = ("_value", "_error")

    def __init__(self, value: T | None = None, error: str | None = None) -> None:
        self._value: T | None = value
        self._error: str | None = error

    @property
    def ok(self) -> bool:
        return self._error is None and self._value is not None

    @property
    def error(self) -> str:
        return self._error or ""

    @property
    def value(self) -> T:
        if not self.ok or self._value is None:
            raise ValueError(f"观测分片不可用：{self._error or '未知错误'}")
        return self._value

    def __repr__(self) -> str:
        return f"Result.ok({self._value!r})" if self.ok else f"Result.error({self._error!r})"


@dataclass(frozen=True)
class FileEnvMeta:
    """本地 .env / .env.example 元数据（os.stat 级别开销，无需子进程）。"""

    dotenv_exists: bool = False
    dotenv_mode: int | None = None
    example_exists: bool = True
    example_keys: frozenset[str] = field(default_factory=frozenset)
    process_env_keys: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class NetworkSnapshot:
    """端口监听与候选可用性网络分片数据。"""

    listeners: dict[int, tuple[str, str]] | None = None
    docker_port_owners: dict[int, str] = field(default_factory=dict)
    extra_busy_ports: frozenset[int] = field(default_factory=frozenset)
    resolvable_hosts: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True)
class Observation:
    """一次策略求值所需的观测快照。"""

    spec: Spec
    model: Result[ComposeModel]
    settings: Result[SettingsSnapshot]
    containers: Result[tuple[ContainerInfo, ...]]
    runtime: Result[RuntimeInfo]
    network: NetworkSnapshot = field(default_factory=NetworkSnapshot)
    credential_checks: dict[str, bool] = field(default_factory=dict)
    files: FileEnvMeta = field(default_factory=FileEnvMeta)
    image_volumes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    image_volumes_error: str = ""
