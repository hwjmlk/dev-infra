"""领域不可变数据模型与 Compose 配置投影（纯函数，零 subprocess / 零环境读取）。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import cast

from .values import CORE_GROUP, Secret, Severity

MIN_PYTHON = (3, 11)
MIN_COMPOSE = (2, 20)
MEMORY_RATIO = 0.9

# 原始 compose 端口字符串尾部的 :${VAR:-1234}:容器端口 片段（避免 :- 内冒号干扰 rsplit）
_PORT_MAP_RE = re.compile(r":\$\{([A-Za-z_][A-Za-z0-9_]*):-(\d+)\}:(\d+)(?:/[^\s]+)?$")
_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)")


def format_memory(num_bytes: int) -> str:
    gb = num_bytes / (1024**3)
    if gb >= 1:
        return f"{gb:.2f}".rstrip("0").rstrip(".") + "g"
    return f"{round(num_bytes / (1024**2))}m"


@dataclass(frozen=True)
class PortBinding:
    """compose.yaml 插值后的期望端口映射。"""

    container_port: int
    host_port: int


@dataclass(frozen=True)
class PortVarSpec:
    """从 compose.yaml 原始端口声明自动推导出的宿主机端口变量绑定。"""

    var: str
    service: str
    container_port: int
    default_port: int


@dataclass(frozen=True)
class ServiceModel:
    name: str
    image: str
    memory: int
    ports: tuple[PortBinding, ...] = ()
    depends: tuple[str, ...] = ()
    profiles: tuple[str, ...] = ()
    has_healthcheck: bool = True
    has_logging: bool = True
    stop_grace_period: int = 20
    referenced_vars: frozenset[str] = frozenset()
    # 已显式覆盖的容器挂载目标（命名卷 / bind / tmpfs），用于判断镜像 VOLUME 是否被覆盖
    mount_targets: frozenset[str] = frozenset()
    # compose 中声明的匿名卷挂载目标（短语法 /path 或长语法缺 source）
    anonymous_volumes: tuple[str, ...] = ()

    @property
    def group(self) -> str:
        return self.profiles[0] if self.profiles else CORE_GROUP

    @property
    def memory_label(self) -> str:
        return format_memory(self.memory) if self.memory else "—"

    def port_for_container(self, container_port: int) -> PortBinding | None:
        for port in self.ports:
            if port.container_port == container_port:
                return port
        return None


@dataclass(frozen=True)
class ComposeModel:
    """Compose 期望模型：插值结果 + 原始声明推导出的端口变量与变量引用集合。"""

    project: str
    services: dict[str, ServiceModel]
    port_vars: tuple[PortVarSpec, ...] = ()
    referenced_vars: frozenset[str] = frozenset()

    def port_var_for(self, service: str, container_port: int) -> PortVarSpec | None:
        # 必须精确匹配 (service, container_port)：不同服务常复用同一容器端口
        # （如 8080/9000/9001），跨服务回退会把别的服务端口变量推荐给用户。
        for pv in self.port_vars:
            if pv.service == service and pv.container_port == container_port:
                return pv
        return None


# ==================== JSON 投影辅助（全部先转 object 再收窄，无 Any 泄漏） ====================


def _as_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in cast("dict[object, object]", value).items()}


def _as_list(value: object) -> list[object]:
    return list(cast("list[object]", value)) if isinstance(value, list) else []


def _as_str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _duration_seconds(value: object, default: int = 20) -> int:
    """Compose config JSON 的 duration 为纳秒整数；原始字符串可能为 '30s'/'1m'。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return default
        # Compose JSON 序列化 duration 为纳秒（如 30s -> 30000000000）
        secs = num / 1_000_000_000 if num >= 1_000_000 else num
        return max(1, int(secs))
    if isinstance(value, str) and value.strip():
        raw = value.strip().lower()
        mult = 1.0
        if raw.endswith("ms"):
            mult, raw = 0.001, raw[:-2]
        elif raw.endswith("h"):
            mult, raw = 3600.0, raw[:-1]
        elif raw.endswith("m"):
            mult, raw = 60.0, raw[:-1]
        elif raw.endswith("s"):
            raw = raw[:-1]
        try:
            num = float(raw) * mult
            return max(1, int(num)) if num > 0 else default
        except (ValueError, OverflowError):
            return default
    return default


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def derive_port_vars(raw_services: Mapping[str, object]) -> tuple[PortVarSpec, ...]:
    """从原始未插值 ports 字符串（如 ${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306）推导端口变量。"""
    result: list[PortVarSpec] = []
    seen: set[str] = set()
    for svc_name, raw in sorted(raw_services.items()):
        svc = _as_dict(raw)
        for entry in _as_list(svc.get("ports")):
            m = _PORT_MAP_RE.search(str(entry).strip())
            if not m:
                continue
            var_name, default_s, cont_token = m.group(1), m.group(2), m.group(3)
            if var_name not in seen:
                seen.add(var_name)
                result.append(
                    PortVarSpec(
                        var=var_name,
                        service=svc_name,
                        container_port=int(cont_token),
                        default_port=int(default_s),
                    )
                )
    return tuple(result)


def _iter_strings(node: object) -> list[str]:
    out: list[str] = []
    stack: list[object] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            out.append(cur)
        elif isinstance(cur, dict):
            stack.extend(cast("dict[object, object]", cur).values())
        elif isinstance(cur, list):
            stack.extend(cast("list[object]", cur))
    return out


def _collect_refs_in(node: object) -> frozenset[str]:
    names: set[str] = set()
    for leaf in _iter_strings(node):
        for m in _VAR_REF_RE.finditer(leaf):
            names.add(m.group(1))
    return frozenset(names)


def collect_referenced_vars(raw: Mapping[str, object]) -> frozenset[str]:
    """收集 compose.yaml 中所有 ${VAR...} 引用名（仅识别名字，不做插值求值）。"""
    return _collect_refs_in(raw.get("services"))


def build_compose_model(
    interpolated: Mapping[str, object], raw: Mapping[str, object] | None = None
) -> ComposeModel:
    """由 config --format json（插值）与 config --no-interpolate --format json（原始）构建模型。"""
    project = _as_str(interpolated.get("name"), "dev-infra")
    services_raw = _as_dict(interpolated.get("services"))
    raw_services = _as_dict(raw.get("services")) if raw is not None else None
    services: dict[str, ServiceModel] = {}
    for name, item_raw in sorted(services_raw.items()):
        svc = _as_dict(item_raw)
        ports: list[PortBinding] = []
        for p_raw in _as_list(svc.get("ports")):
            p = _as_dict(p_raw)
            target = _as_int(p.get("target"))
            published = _as_int(p.get("published"), target)
            if target > 0:
                ports.append(
                    PortBinding(
                        container_port=target,
                        host_port=published,
                    )
                )
        profiles = tuple(s for s in _as_list(svc.get("profiles")) if isinstance(s, str))
        depends_raw = svc.get("depends_on")
        if isinstance(depends_raw, dict):
            dep_map = _as_dict(cast("object", depends_raw))
            depends = tuple(
                sorted(
                    k
                    for k, v in dep_map.items()
                    if not isinstance(v, dict)
                    or _as_dict(cast("object", v)).get("required", True) is not False
                )
            )
        else:
            depends = tuple(sorted(s for s in _as_list(depends_raw) if isinstance(s, str)))
        raw_svc = _as_dict(raw_services.get(name)) if raw_services is not None else None
        mount_targets: set[str] = set()
        anonymous_volumes: list[str] = []
        for v_raw in _as_list(svc.get("volumes")):
            v = _as_dict(v_raw)
            vtype = _as_str(v.get("type"), "volume")
            source = _as_str(v.get("source"))
            target = _as_str(v.get("target"))
            if not target:
                continue
            if vtype == "volume" and not source:
                anonymous_volumes.append(target)
            else:
                mount_targets.add(target)
        for t_raw in _as_list(svc.get("tmpfs")):
            if isinstance(t_raw, str) and t_raw:
                mount_targets.add(t_raw.split(":", 1)[0])
        services[name] = ServiceModel(
            name=name,
            image=_as_str(svc.get("image")),
            memory=_as_int(svc.get("mem_limit")),
            ports=tuple(ports),
            depends=depends,
            profiles=profiles,
            has_healthcheck="healthcheck" in svc,
            has_logging="logging" in svc,
            stop_grace_period=_duration_seconds(svc.get("stop_grace_period"), 20),
            referenced_vars=_collect_refs_in(raw_svc) if raw_svc is not None else frozenset(),
            mount_targets=frozenset(mount_targets),
            anonymous_volumes=tuple(sorted(set(anonymous_volumes))),
        )
    return ComposeModel(
        project=project,
        services=services,
        port_vars=derive_port_vars(raw_services) if raw_services is not None else (),
        referenced_vars=collect_referenced_vars(raw) if raw is not None else frozenset(),
    )


# ==================== 运行态与配置快照 ====================


@dataclass(frozen=True)
class ContainerInfo:
    service: str
    state: str
    status: str
    name: str = ""
    ports: dict[int, int] = field(default_factory=dict)
    config_hash: str = ""  # Compose 标准标签 com.docker.compose.config-hash（可能为空）
    image_id: str = ""  # 容器实际运行的镜像 ID（docker inspect .Image）
    anonymous_volumes: tuple[str, ...] = ()  # 运行容器实际挂载的匿名卷目标路径

    @property
    def running(self) -> bool:
        return self.state == "running"

    @property
    def health(self) -> str:
        if not self.running:
            return "—"
        if "(healthy)" in self.status:
            return "healthy"
        if "(unhealthy)" in self.status:
            return "unhealthy"
        if "(health:" in self.status:
            return "starting"
        return "—"


@dataclass(frozen=True)
class SettingsSnapshot:
    """由 Compose 原生解析得到的有效配置：非密钥放 values，密钥放 secrets（脱敏类型）。"""

    values: dict[str, str]
    secrets: dict[str, Secret]
    sources: dict[str, str]
    env_file_keys: frozenset[str]

    def get(self, key: str, default: str = "") -> str:
        return self.values.get(key, default)

    def get_secret(self, key: str) -> Secret | None:
        return self.secrets.get(key)

    def source(self, key: str) -> str:
        return self.sources.get(key, "默认值")


@dataclass(frozen=True)
class RuntimeInfo:
    python_version: str
    python_ok: bool
    compose_version: str | None
    compose_version_ok: bool
    docker_mem_total: int | None


# ==================== 结构化策略发现 ====================


@dataclass(frozen=True)
class Finding:
    """策略发现：文案已由 domain/findings.make_finding 填充，to_dict() 即对外 JSON 契约。"""

    code: str
    severity: Severity
    title: str
    message: str
    subject: str = ""
    fix: str = ""

    @property
    def blocking(self) -> bool:
        return self.severity is Severity.FAIL

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity.value,
            "subject": self.subject,
            "title": self.title,
            "message": self.message,
            "fix": self.fix,
        }
