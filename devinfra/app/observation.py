"""按需并行观测采集器（IO 边界，app 层）：Slice -> Result 分片快照。

单波并行：所有需要的分片任务一次性提交到线程池，任务间的依赖（如 containers 依赖
model 的项目名、network 依赖 model/settings/listeners）由工作线程消费前置 Future 完成，
主线程不再分批等待，避免慢子进程阻塞其他独立探测。
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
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

# 分片间的采集依赖（声明式闭包：需要右侧分片时同时采集左侧分片）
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


def _listeners_result(
    fut: Future[Result[dict[int, tuple[str, str]] | None]] | None,
) -> Result[dict[int, tuple[str, str]] | None]:
    return fut.result() if fut is not None else Result(value=None)


def _probe_runtime(ctx: AppContext) -> RuntimeInfo:
    rt_ver = sys.version.split()[0]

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

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="dev-runtime") as pool:
        f_ver = pool.submit(safe_compose_version)
        f_mem = pool.submit(safe_mem_total)
        cver = f_ver.result()
        mem = f_mem.result()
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
    listeners: dict[int, tuple[str, str]] | None,
) -> NetworkSnapshot:
    try:
        docker_owners = ctx.probe.docker_port_owners()
    except DevError:
        docker_owners = {}

    extra_busy: set[int] = set()
    if listeners is None and model_res.ok:
        # lsof 不可用时的兜底：并发 socket 探测期望端口是否被占用（避免逐端口串行超时）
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
        container = next(
            (c for c in containers if c.service == service_name and c.running), None
        )
        if container is None or not container.name:
            continue
        try:
            ok = ctx.probe.credential_auth_ok(
                service_name, container.name, sec.expose()
            )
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
    return _collect_once(ctx, _expand_slices(wanted))


def _containers_project(ctx: AppContext, project: str) -> tuple[ContainerInfo, ...]:
    return tuple(ctx.probe.containers(project))


def _collect_once(ctx: AppContext, wanted: frozenset[Slice]) -> Observation:
    model_res: Result[ComposeModel] = Result(error="未采集")
    settings_res: Result[SettingsSnapshot] = Result(error="未采集")
    runtime_res: Result[RuntimeInfo] = Result(error="未采集")
    containers_res: Result[tuple[ContainerInfo, ...]] = Result(error="未采集")
    net_res = NetworkSnapshot()
    credential_checks: dict[str, bool] = {}
    image_volumes: dict[str, tuple[str, ...]] = {}
    image_volumes_error = ""

    worker_count = max(8, len(wanted) + 2)
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="dev-observe") as pool:
        f_model: Future[Result[ComposeModel]] | None = (
            pool.submit(_safe_call, ctx.compose.model) if Slice.MODEL in wanted else None
        )
        f_settings: Future[Result[SettingsSnapshot]] | None = (
            pool.submit(_safe_call, ctx.compose.settings) if Slice.SETTINGS in wanted else None
        )
        f_runtime: Future[Result[RuntimeInfo]] | None = (
            pool.submit(_safe_call, _probe_runtime, ctx) if Slice.RUNTIME in wanted else None
        )
        f_listeners: Future[Result[dict[int, tuple[str, str]] | None]] | None = (
            pool.submit(_safe_call, ctx.probe.listeners) if Slice.NETWORK in wanted else None
        )

        def containers_task() -> Result[tuple[ContainerInfo, ...]]:
            # 项目名读取不依赖 model() 子进程结果，容器探测与 compose config 可真正并发
            return _safe_call(_containers_project, ctx, ctx.compose.project_name)

        def network_task() -> Result[NetworkSnapshot]:
            mr: Result[ComposeModel] = (
                f_model.result() if f_model is not None else Result(error="未采集")
            )
            sr: Result[SettingsSnapshot] = (
                f_settings.result() if f_settings is not None else Result(error="未采集")
            )
            lr = _listeners_result(f_listeners)
            listeners = lr.value if lr.ok else None
            return _safe_call(_build_network_tail, ctx, mr, sr, listeners)

        f_containers: Future[Result[tuple[ContainerInfo, ...]]] | None = (
            pool.submit(containers_task) if Slice.CONTAINERS in wanted else None
        )

        def credentials_task() -> Result[dict[str, bool]]:
            cr: Result[tuple[ContainerInfo, ...]] = (
                f_containers.result() if f_containers is not None else Result(error="未采集")
            )
            sr: Result[SettingsSnapshot] = (
                f_settings.result() if f_settings is not None else Result(error="未采集")
            )
            if not (cr.ok and sr.ok):
                return Result(value={})
            return _safe_call(_probe_credentials, ctx, cr.value, sr.value)

        def volumes_task() -> Result[dict[str, tuple[str, ...]]]:
            mr: Result[ComposeModel] = (
                f_model.result() if f_model is not None else Result(error="未采集")
            )
            if not mr.ok:
                return Result(error="未采集")
            refs = sorted({s.image for s in mr.value.services.values() if s.image})
            return _safe_call(ctx.probe.image_volumes, refs)

        f_net: Future[Result[NetworkSnapshot]] | None = (
            pool.submit(network_task) if Slice.NETWORK in wanted else None
        )
        f_credentials: Future[Result[dict[str, bool]]] | None = (
            pool.submit(credentials_task) if Slice.CREDENTIALS in wanted else None
        )
        f_volumes: Future[Result[dict[str, tuple[str, ...]]]] | None = (
            pool.submit(volumes_task) if Slice.VOLUMES in wanted else None
        )

        if f_model is not None:
            model_res = f_model.result()
        if f_settings is not None:
            settings_res = f_settings.result()
        if f_runtime is not None:
            runtime_res = f_runtime.result()
        if f_containers is not None:
            containers_res = f_containers.result()
        if f_net is not None:
            nr = f_net.result()
            if nr.ok:
                net_res = nr.value
            else:
                lr = _listeners_result(f_listeners)
                net_res = NetworkSnapshot(listeners=lr.value if lr.ok else None)
        if f_credentials is not None:
            cr = f_credentials.result()
            credential_checks = cr.value if cr.ok else {}
        if f_volumes is not None:
            vr = f_volumes.result()
            image_volumes = vr.value if vr.ok else {}
            image_volumes_error = "" if vr.ok else vr.error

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
