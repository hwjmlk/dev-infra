"""策略类型定义：模式、作用域、请求、规则视图与规则元数据（零 IO）。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from .models import ComposeModel, ContainerInfo, Finding, RuntimeInfo, SettingsSnapshot
from .observation import FileEnvMeta, NetworkSnapshot, Slice
from .specs import Spec


class PolicyMode(StrEnum):
    DOCTOR = "doctor"
    PREFLIGHT = "preflight"


@dataclass(frozen=True)
class PolicyRequest:
    mode: PolicyMode
    services: tuple[str, ...] = ()
    force: bool = False

    @property
    def is_preflight(self) -> bool:
        return self.mode is PolicyMode.PREFLIGHT


@dataclass(frozen=True)
class RuleView:
    """引擎提供给单条规则的收窄视图（所需严格分片已由引擎保证成功）。"""

    spec: Spec
    is_preflight: bool
    targets: tuple[str, ...]
    model: ComposeModel
    model_error: str
    settings: SettingsSnapshot
    containers: tuple[ContainerInfo, ...]
    runtime: RuntimeInfo
    network: NetworkSnapshot
    credential_checks: dict[str, bool]
    files: FileEnvMeta
    image_volumes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    image_volumes_error: str = ""

    @property
    def running_services(self) -> list[str]:
        return sorted({c.service for c in self.containers if c.running})

    @property
    def project_owned_ports(self) -> dict[int, str]:
        owned: dict[int, str] = {}
        for c in self.containers:
            if c.running:
                for hp in c.ports.values():
                    _ = owned.setdefault(hp, c.service)
        return owned


ALL_MODES = frozenset({PolicyMode.DOCTOR, PolicyMode.PREFLIGHT})
DOCTOR_ONLY = frozenset({PolicyMode.DOCTOR})


@dataclass(frozen=True)
class Rule:
    check: Callable[[RuleView], list[Finding]]
    modes: frozenset[PolicyMode] = ALL_MODES
    per_target: bool = False  # True=preflight 仅看 req.services；doctor 均看全量
    requires: frozenset[Slice] = field(default_factory=frozenset)
    force_waiver: Finding | None = None  # --force 时的 INFO 提示


