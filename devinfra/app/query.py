"""查询类用例：urls / ps / versions / env / diff。

核心约束：urls / ps 对运行中容器展示「容器真实绑定的宿主机端口」，
而非当前 .env 中尚未生效的期望端口；未创建服务才回退期望端口。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..domain.diff import ServiceDrift, compute_diff
from ..domain.models import ComposeModel, ServiceModel, SettingsSnapshot
from ..domain.selection import expand_targets
from ..domain.settings import SENSITIVE_NAME, mask, validate_host_value
from ..domain.specs import Spec
from ..domain.values import VarKind
from ..errors import DevError, UsageError
from .context import AppContext, try_model


@dataclass(frozen=True)
class UrlRow:
    service: str
    kind: str
    address: str


@dataclass(frozen=True)
class PsRow:
    service: str
    group: str
    state: str
    health: str
    memory: str
    endpoint: str
    config_synced: bool | None = None


@dataclass(frozen=True)
class VersionRow:
    service: str
    image: str
    memory: str
    group: str


@dataclass(frozen=True)
class EnvVarRow:
    name: str
    type: str
    default: str
    current: str
    source: str


def _expand_targets(model: ComposeModel, targets: list[str] | tuple[str, ...]) -> list[str]:
    try:
        return expand_targets(model, tuple(targets))
    except ValueError as exc:
        raise UsageError(str(exc)) from None


def resolve_host(settings: SettingsSnapshot | None) -> str:
    host = (settings.get("INFRA_HOST") if settings else "") or "localhost"
    err = validate_host_value("INFRA_HOST", host)
    if err:
        raise DevError(err)
    return host


def endpoints_for_service(
    spec: Spec, svc: ServiceModel, host: str, actual_ports: dict[int, int] | None = None
) -> list[tuple[str, str]]:
    """按容器端口索引生成 endpoint；actual_ports 非空时优先用容器实际绑定端口。"""
    sspec = spec.services.get(svc.name)
    out: list[tuple[str, str]] = []
    used: set[int] = set()

    def hp_for(container_port: int) -> int | None:
        if actual_ports is not None and container_port in actual_ports:
            return actual_ports[container_port]
        desired = svc.port_for_container(container_port)
        return desired.host_port if desired else None

    if sspec is not None:
        for ep in sspec.endpoints:
            hp = hp_for(ep.container_port)
            if hp is None:
                continue
            if ep.kind == "uri":
                out.append(("uri", f"{ep.scheme}{host}:{hp}"))
            elif ep.kind == "ui":
                path = "" if ep.path in ("", "/") else ep.path
                scheme = ep.scheme or "http://"
                out.append(("ui", f"{scheme}{host}:{hp}{path}"))
            else:
                out.append(("tcp", f"{host}:{hp}"))
            used.add(ep.container_port)

    for port in svc.ports:
        if port.container_port in used:
            continue
        hp = (
            actual_ports.get(port.container_port, port.host_port)
            if actual_ports is not None
            else port.host_port
        )
        out.append(("tcp", f"{host}:{hp}"))
        used.add(port.container_port)
    return out


def get_urls(
    ctx: AppContext, targets: list[str] | tuple[str, ...] = (), show_all: bool = False
) -> list[UrlRow]:
    model = ctx.compose.model()
    names = _expand_targets(model, targets) if targets else sorted(model.services)
    settings = ctx.compose.settings()
    host = resolve_host(settings)

    running_map = {
        c.service: c for c in ctx.probe.containers(model.project) if c.running
    }
    if not show_all:
        names = [n for n in names if n in running_map]

    rows: list[UrlRow] = []
    for name in sorted(names):
        container = running_map.get(name)
        actual = container.ports if container is not None else None
        for kind, addr in endpoints_for_service(ctx.spec, model.services[name], host, actual):
            rows.append(UrlRow(service=name, kind=kind, address=addr))
    return rows


def get_ps(ctx: AppContext) -> list[PsRow]:
    model = ctx.compose.model()
    settings = ctx.compose.settings()
    host = resolve_host(settings)
    containers = {c.service: c for c in ctx.probe.containers(model.project)}
    try:
        desired_hashes = ctx.compose.config_hashes()
    except DevError:
        desired_hashes = {}

    rows: list[PsRow] = []
    for name in sorted(model.services):
        svc = model.services[name]
        c = containers.get(name)
        state = c.state if c else "未创建"
        health = c.health if c else "—"
        actual = c.ports if (c is not None and c.running) else None
        eps = endpoints_for_service(ctx.spec, svc, host, actual)
        synced: bool | None = None
        if c is not None and desired_hashes.get(name) and c.config_hash:
            synced = desired_hashes[name] == c.config_hash
        rows.append(
            PsRow(
                service=name,
                group=svc.group,
                state=state,
                health=health,
                memory=svc.memory_label,
                endpoint=eps[0][1] if eps else "",
                config_synced=synced,
            )
        )
    return rows


def get_diff(ctx: AppContext, targets: list[str] | tuple[str, ...] = ()) -> list[ServiceDrift]:
    """三维漂移：配置（hash+端口）+ 镜像 ID + 健康状态；哈希读取错误显式透传给结果而非吞掉。"""
    model: ComposeModel = ctx.compose.model()
    selected: set[str] | None = None
    if targets:
        selected = set(_expand_targets(model, targets))
    hashes_error = ""
    try:
        desired_hashes = ctx.compose.config_hashes()
    except DevError as exc:
        desired_hashes = {}
        hashes_error = str(exc)
    containers = ctx.probe.containers(model.project)
    image_refs = [
        model.services[s].image for s in sorted(model.services) if model.services[s].image
    ]
    try:
        expected_image_ids = ctx.probe.image_ids(image_refs)
    except DevError:
        expected_image_ids = None
    rows = compute_diff(
        model,
        desired_hashes,
        containers,
        expected_image_ids=expected_image_ids,
        hashes_error=hashes_error,
    )
    if selected is not None:
        rows = [r for r in rows if r.service in selected]
    return rows


def get_versions(ctx: AppContext) -> list[VersionRow]:
    model: ComposeModel = ctx.compose.model()
    return [
        VersionRow(service=name, image=svc.image, memory=svc.memory_label, group=svc.group)
        for name, svc in sorted(model.services.items())
    ]


def get_env_vars(ctx: AppContext) -> list[EnvVarRow]:
    spec = ctx.spec
    settings = ctx.compose.settings()
    model = try_model(ctx.compose)
    port_defaults = {pv.var: pv.default_port for pv in model.port_vars} if model else {}
    rows: list[EnvVarRow] = []
    for name in sorted(spec.vars):
        var = spec.vars[name]
        sensitive = var.is_secret or bool(SENSITIVE_NAME.search(name))
        if var.is_secret:
            sec = settings.get_secret(name)
            current = mask(sec.expose() if sec is not None else "")
            default = "—"
        elif var.kind is VarKind.PORT:
            pv = port_defaults.get(name)
            default = str(pv) if pv is not None else (var.default or '""')
            current = settings.get(name, var.default) or default
        else:
            default = var.default or '""'
            value = settings.get(name, var.default)
            current = mask(value) if sensitive else (value or '""')
        typ = "密钥" if var.is_secret else ("端口" if var.kind is VarKind.PORT else "可覆盖")
        rows.append(
            EnvVarRow(
                name=name,
                type=typ,
                default=default,
                current=current,
                source=settings.source(name),
            )
        )
    return rows
