"""按需观测采集器（IO 边界，app 层）：按请求分片顺序采集 Slice -> Result 快照。"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import ParamSpec, TypeVar

from ..domain.models import (
    MIN_COMPOSE,
    MIN_PYTHON,
    ComposeModel,
    ContainerInfo,
    RuntimeInfo,
    SettingsSnapshot,
)
from ..domain.observation import (
    FileEnvMeta,
    NetworkSnapshot,
    Observation,
    Result,
    Slice,
)
from ..domain.policy import PolicyRequest, required_slices
from ..domain.settings import compose_version_ok
from ..errors import DevError
from ..ports import EnvStorePort
from .context import AppContext

P = ParamSpec("P")
T = TypeVar("T")

# 分片间的采集依赖（需要右侧分片时同时采集左侧分片）
_SLICE_DEPS: dict[Slice, frozenset[Slice]] = {
    Slice.NETWORK: frozenset({Slice.MODEL, Slice.SETTINGS}),
    Slice.CREDENTIALS: frozenset({Slice.CONTAINERS, Slice.SETTINGS}),
    Slice.VOLUMES: frozenset({Slice.MODEL}),
}


def files_fingerprint(root: Path, env_store: EnvStorePort) -> str:
    h = hashlib.sha256()
    for name in ("compose.yaml", "spec.toml"):
        path = root / name
        try:
            raw = path.read_bytes() if path.is_file() else b""
        except OSError:
            raw = b"<unreadable>"
        h.update(raw)
        h.update(b"\x00")
    h.update(str(env_store.dotenv_exists()).encode("ascii"))
    h.update(b"\x00")
    h.update(env_store.read_text().encode("utf-8", errors="replace"))
    return h.hexdigest()


def _files_meta(ctx: AppContext) -> FileEnvMeta:
    return FileEnvMeta(
        dotenv_exists=ctx.env_store.dotenv_exists(),
        dotenv_mode=ctx.env_store.dotenv_mode(),
        example_exists=ctx.env_store.example_exists(),
        example_keys=ctx.env_store.example_keys(),
        process_env_keys=frozenset({"COMPOSE_PROJECT_NAME"} & set(ctx.process_env)),
    )


def _safe_call(fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> Result[T]:
    try:
        return Result(value=fn(*args, **kwargs))
    except (DevError, OSError) as exc:
        return Result(error=str(exc))


def _collect_containers(ctx: AppContext) -> tuple[ContainerInfo, ...]:
    return tuple(ctx.probe.containers(ctx.compose.project_name))


def _probe_runtime(ctx: AppContext) -> RuntimeInfo:
    def safe_compose_version() -> str | None:
        try:
            return ctx.probe.compose_version()
        except DevError:
            return None

    def safe_mem_total() -> int | None:
        try:
            return ctx.probe.docker_mem_total()
        except DevError:
            return None

    cver = safe_compose_version()
    mem = safe_mem_total()
    rt_ver = sys.version.split()[0]
    return RuntimeInfo(
        python_version=rt_ver,
        python_ok=sys.version_info >= MIN_PYTHON,
        compose_version=cver,
        compose_version_ok=compose_version_ok(cver, MIN_COMPOSE),
        docker_mem_total=mem,
    )


def _build_network_tail(
    ctx: AppContext,
    model_res: Result[ComposeModel],
    settings_res: Result[SettingsSnapshot],
) -> NetworkSnapshot:
    listeners_res = _safe_call(ctx.probe.listeners)
    listeners = listeners_res.value if listeners_res.ok else None
    try:
        docker_owners = ctx.probe.docker_port_owners()
    except DevError:
        docker_owners = {}

    extra_busy: set[int] = set()
    if listeners is None and model_res.ok:
        # lsof 不可用时的兜底：并发 socket 探测期望端口是否被占用
        ports = [p.host_port for s in model_res.value.services.values() for p in s.ports]
        if ports:
            with ThreadPoolExecutor(max_workers=8, thread_name_prefix="dev-port-probe") as pool:
                busy = list(pool.map(ctx.probe.port_in_use, ports))
            extra_busy = {port for port, used in zip(ports, busy, strict=True) if used}

    spec_rmq = ctx.spec.vars.get("ROCKETMQ_HOST")
    spec_default = spec_rmq.default if spec_rmq is not None else ""
    rmq_host = "host.docker.internal"
    if settings_res.ok:
        rmq_host = settings_res.value.get("ROCKETMQ_HOST") or spec_default or rmq_host
    elif spec_default:
        rmq_host = spec_default
    try:
        resolvable = {rmq_host: ctx.probe.can_resolve(rmq_host)}
    except DevError:
        resolvable = {rmq_host: False}

    return NetworkSnapshot(
        listeners=listeners,
        docker_port_owners=docker_owners,
        extra_busy_ports=frozenset(extra_busy),
        resolvable_hosts=resolvable,
    )


def _probe_credentials(
    ctx: AppContext,
    containers: tuple[ContainerInfo, ...],
    settings: SettingsSnapshot,
) -> dict[str, bool]:
    """按 spec.services[*].credential_var 声明探测运行中服务的凭据一致性。"""
    checks: dict[str, bool] = {}
    for service_name, sspec in ctx.spec.services.items():
        if not sspec.credential_var:
            continue
        sec = settings.get_secret(sspec.credential_var)
        if sec is None or not sec.expose():
            continue
        container = next((c for c in containers if c.service == service_name and c.running), None)
        if container is None or not container.name:
            continue
        try:
            ok = ctx.probe.credential_auth_ok(service_name, container.name, sec.expose())
        except DevError:
            ok = None
        if ok is not None:
            checks[service_name] = bool(ok)
    return checks


def _expand_slices(wanted: set[Slice]) -> frozenset[Slice]:
    out = set(wanted)
    changed = True
    while changed:
        changed = False
        for sl in tuple(out):
            deps = _SLICE_DEPS.get(sl)
            if deps and not deps <= out:
                out.update(deps)
                changed = True
    return frozenset(out)


def collect_observation(
    ctx: AppContext,
    req: PolicyRequest | None = None,
    *,
    slices: frozenset[Slice] | None = None,
    fresh: bool = True,
) -> Observation:
    wanted = set(slices if slices is not None else (required_slices(req) if req else frozenset()))
    if fresh:
        ctx.compose.invalidate_cache()
    wanted = _expand_slices(wanted)

    model_res = (
        _safe_call(ctx.compose.model)
        if Slice.MODEL in wanted
        else Result[ComposeModel](error="未采集")
    )
    settings_res = (
        _safe_call(ctx.compose.settings)
        if Slice.SETTINGS in wanted
        else Result[SettingsSnapshot](error="未采集")
    )
    runtime_res = (
        _safe_call(_probe_runtime, ctx)
        if Slice.RUNTIME in wanted
        else Result[RuntimeInfo](error="未采集")
    )
    containers_res = (
        _safe_call(_collect_containers, ctx)
        if Slice.CONTAINERS in wanted
        else Result[tuple[ContainerInfo, ...]](error="未采集")
    )
    net_res = (
        _build_network_tail(ctx, model_res, settings_res)
        if Slice.NETWORK in wanted
        else NetworkSnapshot()
    )

    credential_checks: dict[str, bool] = {}
    if Slice.CREDENTIALS in wanted and containers_res.ok and settings_res.ok:
        cred_res = _safe_call(_probe_credentials, ctx, containers_res.value, settings_res.value)
        credential_checks = cred_res.value if cred_res.ok else {}

    image_volumes: dict[str, tuple[str, ...]] = {}
    image_volumes_error = ""
    if Slice.VOLUMES in wanted and model_res.ok:
        refs = sorted({s.image for s in model_res.value.services.values() if s.image})
        vr = _safe_call(ctx.probe.image_volumes, refs)
        if vr.ok:
            image_volumes = vr.value
        else:
            image_volumes_error = vr.error

    return Observation(
        spec=ctx.spec,
        model=model_res,
        settings=settings_res,
        containers=containers_res,
        runtime=runtime_res,
        network=net_res,
        credential_checks=credential_checks,
        files=_files_meta(ctx),
        image_volumes=image_volumes,
        image_volumes_error=image_volumes_error,
    )
