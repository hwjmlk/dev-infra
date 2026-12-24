"""应用上下文：纯依赖装配容器（观测采集见 app.observation.collect_observation）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..domain.models import ComposeModel
from ..domain.specs import Spec
from ..errors import DevError
from ..ports import ComposePort, EnvStorePort, LockPort, RuntimeProbePort


@dataclass
class AppContext:
    root: Path
    spec: Spec
    compose: ComposePort
    probe: RuntimeProbePort
    env_store: EnvStorePort
    lock: LockPort
    process_env: dict[str, str]


def try_model(compose: ComposePort) -> ComposeModel | None:
    try:
        return compose.model()
    except DevError:
        return None
