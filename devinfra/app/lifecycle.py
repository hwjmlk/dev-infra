"""生命周期用例：事务式锁边界（锁内观测+预检+前置守卫+执行+后置验证）与流式诊断。

并发安全约束：
- 非 dry-run 变更在排他写锁内完成「重新观测 → 计划 → 预检 → 前置守卫 → 执行 → 后置验证」，
  杜绝「锁外通过预检、排队拿锁后执行已过期决策」的 TOCTOU 竞态。
- dry-run 在共享锁（LOCK_SH）内观测与预检，不与写事务交错出撕裂快照。
- 禁止在已持有锁的用例内再次调用会获取同一文件锁的公共入口（flock 按打开文件描述隔离）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace

from ..domain.models import ComposeModel, ContainerInfo, Finding, SettingsSnapshot
from ..domain.planner import (
    DiagnosisEntry,
    ExecutionEvent,
    ExecutionPlan,
    ExecutionReport,
    build_clean_plan,
    build_pull_plan,
    build_restart_plan,
    build_teardown_plan,
    build_up_plan,
)
from ..domain.policy import (
    PolicyMode,
    PolicyRequest,
    blocking_findings,
    evaluate_policy,
)
from ..domain.settings import redact_secrets
from ..domain.values import Severity
from ..errors import ComposeExecError, DevError, PreflightError, UsageError
from .context import AppContext, try_model
from .observation import collect_observation, files_fingerprint
from .port_links import PortLinkFix, apply_port_fixes, compute_port_fixes
from .query import UrlRow, endpoints_for_service, resolve_host

EventCallback = Callable[[ExecutionEvent], None]


@dataclass(frozen=True)
class PlanResult:
    plan: ExecutionPlan
    report: ExecutionReport
    services: tuple[str, ...] = ()
    profiles: tuple[str, ...] = ()
    memory_bytes: int = 0
    endpoints: tuple[UrlRow, ...] = field(default=())
    auto_fixed_ports: tuple[str, ...] = ()

    @property
    def dry_run(self) -> bool:
        return self.report.dry_run


def _model_or_error(ctx: AppContext) -> ComposeModel:
    try:
        return ctx.compose.model()
    except DevError as exc:
        raise DevError(
            f"无法读取 compose 配置：{exc}", code=exc.code, exit_code=exc.exit_code
        ) from None


def _run_preflight_locked(ctx: AppContext, services: tuple[str, ...], force: bool) -> list[Finding]:
    """必须在已持有 ctx.lock 的前提下调用（复用锁内已读取的 compose 模型缓存）。"""
    req = PolicyRequest(mode=PolicyMode.PREFLIGHT, services=services, force=force)
    obs = collect_observation(ctx, req, fresh=False)
    return blocking_findings(evaluate_policy(obs, req))


def _verify_preconditions_locked(
    ctx: AppContext,
    project: str,
    digest: str,
    host_ports: tuple[int, ...],
) -> None:
    """执行前原子核验：配置内容指纹未变、目标端口未被外部抢占。"""
    if files_fingerprint(ctx.root, ctx.env_store) != digest:
        raise PreflightError(
            "执行前配置已变化，已中止",
            [
                Finding(
                    code="precondition.changed",
                    severity=Severity.FAIL,
                    title="执行前状态守卫",
                    message="计划基于的观测状态已失效：compose.yaml 或 .env 的内容指纹与观测时不同",
                    subject="files",
                    fix="直接重新运行刚才的命令（系统会在新锁内重新观测与预检）",
                )
            ],
        )
    if host_ports:
        containers = ctx.probe.containers(project)
        project_ports = {hp for c in containers if c.running for hp in c.ports.values()}
        busy = [hp for hp in host_ports if hp not in project_ports and ctx.probe.port_in_use(hp)]
        if busy:
            raise PreflightError(
                "执行前目标宿主机端口被外部占用，已中止",
                [
                    Finding(
                        code="precondition.changed",
                        severity=Severity.FAIL,
                        title="执行前状态守卫",
                        message=f"计划基于的观测状态已失效：端口 {', '.join(map(str, busy))} 在预检后被占用",
                        subject="ports",
                        fix="直接重新运行刚才的命令（系统会在新锁内重新观测与预检）",
                    )
                ],
            )


def _safe_settings(ctx: AppContext) -> SettingsSnapshot | None:
    try:
        return ctx.compose.settings()
    except DevError:
        return None


def verify_containers_healthy(
    ctx: AppContext,
    project: str,
    services: tuple[str, ...],
    *,
    containers: list[ContainerInfo] | None = None,
    settings: SettingsSnapshot | None = None,
) -> list[DiagnosisEntry]:
    """对启动类变更校验容器确实 running 且健康就绪，并采集脱敏日志。"""
    if containers is None:
        try:
            containers = ctx.probe.containers(project)
        except DevError as exc:
            return [DiagnosisEntry(service="*", issue=f"无法读取容器运行状态进行后置验证：{exc}")]
    by_service = {c.service: c for c in containers}
    st = settings if settings is not None else _safe_settings(ctx)
    secret_vals = [s.expose() for s in st.secrets.values()] if st else []

    def diag_entry(service: str, issue: str, tail: str) -> DiagnosisEntry:
        return DiagnosisEntry(
            service=service, issue=issue, log_tail=redact_secrets(tail, secret_vals)
        )

    diag: list[DiagnosisEntry] = []
    for name in services:
        c = by_service.get(name)
        if c is None or not c.running:
            state = c.state if c else "missing"
            tail = ctx.probe.recent_logs(c.name, 30) if (c and c.name) else ""
            diag.append(diag_entry(name, f"后置验证未通过：容器未在运行（state={state}）", tail))
        elif c.health in ("unhealthy", "starting"):
            tail = ctx.probe.recent_logs(c.name, 30) if c.name else ""
            if c.health == "unhealthy":
                hint = (
                    (
                        "（若刚修改 MYSQL_ROOT_PASSWORD，可能是数据卷内密码未同步，"
                        + "可执行 ./dev rotate-secret mysql --old-password <真实旧密码>）"
                    )
                    if name == "mysql"
                    else ""
                )
                issue = f"后置验证未通过：容器健康检查为 unhealthy{hint}"
            else:
                issue = "后置验证未通过：容器健康检查仍为 starting（尚未就绪）"
            diag.append(diag_entry(name, issue, tail))
    return diag


def _report_failure_message(report: ExecutionReport) -> str:
    if report.status == "unknown":
        return (
            "Compose 执行超时或中断，外部状态未知（容器可能仍在后台变更）；"
            "请运行 ./dev diff 与 ./dev ps 核实后再重试"
        )
    failed = next((s for s in report.steps if s.returncode != 0), None)
    lines: list[str] = []
    if failed:
        argv_text = " ".join(failed.argv[:10]) + ("..." if len(failed.argv) > 10 else "")
        lines.append(f"Compose 步骤失败：{argv_text}")
        if failed.stderr_tail:
            lines.append(failed.stderr_tail)
    for d in report.diagnosis:
        lines.append(f"[{d.service}] {d.issue}")
        if d.log_tail:
            lines.append(f"  最近日志（已脱敏）：\n{d.log_tail}")
    return "\n".join(lines) or "Compose 执行未完成"


def _up_endpoints(
    ctx: AppContext,
    model: ComposeModel,
    services: tuple[str, ...],
    containers: list[ContainerInfo],
    settings: SettingsSnapshot | None = None,
) -> tuple[UrlRow, ...]:
    snap = settings if settings is not None else ctx.compose.settings()
    host = resolve_host(snap)
    running = {c.service: c for c in containers if c.running}
    eps: list[UrlRow] = []
    for name in services:
        container = running.get(name)
        actual = container.ports if container else None
        for kind, addr in endpoints_for_service(ctx.spec, model.services[name], host, actual):
            eps.append(UrlRow(service=name, kind=kind, address=addr))
    return tuple(eps)


def _restore_env(ctx: AppContext, raw_before: str) -> None:
    if ctx.env_store.read_text() != raw_before:
        ctx.env_store.write_env_atomic(raw_before)
        ctx.compose.invalidate_cache()


def _transaction(
    ctx: AppContext,
    *,
    command_label: str,
    dry_run: bool,
    builder: Callable[[ComposeModel, list[str]], ExecutionPlan],
    preflight: bool = False,
    force: bool = False,
    auto_fix_ports: bool = False,
    on_event: EventCallback | None = None,
) -> PlanResult:
    """在锁内执行完整变更事务；builder(model, 锁内实时 running) -> ExecutionPlan。"""
    with ctx.lock.lock(command_label, shared=dry_run):
        model = _model_or_error(ctx)
        running = [
            c.service for c in ctx.probe.containers(model.project) if c.running
        ]

        def build(current_model: ComposeModel) -> ExecutionPlan:
            try:
                return builder(current_model, running)
            except ValueError as exc:
                raise UsageError(str(exc)) from None

        plan = build(model)
        digest = files_fingerprint(ctx.root, ctx.env_store)
        fixed: tuple[PortLinkFix, ...] = ()
        if preflight:
            blocking = _run_preflight_locked(ctx, plan.services, force)
            if blocking:
                raise PreflightError("启动前检查未通过", blocking)

        if auto_fix_ports:
            fixes = compute_port_fixes(model, ctx.spec)
            if dry_run:
                fixed = fixes
            elif fixes:
                raw_before = ctx.env_store.read_text()
                try:
                    fixed = apply_port_fixes(ctx)
                    model = _model_or_error(ctx)
                    plan = build(model)
                    digest = files_fingerprint(ctx.root, ctx.env_store)
                    if preflight:
                        blocking = _run_preflight_locked(ctx, plan.services, force)
                        if blocking:
                            raise PreflightError("启动前检查未通过", blocking)
                except BaseException:
                    _restore_env(ctx, raw_before)
                    raise

        host_ports: tuple[int, ...] = ()
        if preflight and not force and not dry_run:
            host_ports = tuple(
                p.host_port for s in plan.services for p in model.services[s].ports
            )
        settings_snapshot = _safe_settings(ctx)
        _verify_preconditions_locked(ctx, model.project, digest, host_ports)
        report = ctx.compose.execute(plan, dry_run=dry_run, on_event=on_event)
        containers: list[ContainerInfo] | None = None
        if not dry_run and report.ok and plan.postcheck:
            try:
                containers = ctx.probe.containers(model.project)
            except DevError as exc:
                diag = [
                    DiagnosisEntry(service="*", issue=f"无法读取容器运行状态进行后置验证：{exc}")
                ]
            else:
                diag = verify_containers_healthy(
                    ctx,
                    model.project,
                    plan.services,
                    containers=containers,
                    settings=settings_snapshot,
                )
            if diag:
                report = replace(report, status="failed", diagnosis=diag)
        if not report.ok:
            raise ComposeExecError(_report_failure_message(report), report=report)

        services = plan.services
        mem = sum(model.services[s].memory for s in services if s in model.services)
        eps = (
            _up_endpoints(ctx, model, services, containers or [], settings_snapshot)
            if (plan.postcheck and not dry_run)
            else ()
        )
        return PlanResult(
            plan=plan,
            report=report,
            services=services,
            profiles=plan.profiles,
            memory_bytes=mem,
            endpoints=eps,
            auto_fixed_ports=tuple(f.var for f in fixed),
        )


def up(
    ctx: AppContext,
    targets: tuple[str, ...] | list[str] = (),
    *,
    force: bool = False,
    dry_run: bool = False,
    timeout: int = 300,
    auto_fix_ports: bool = False,
    on_event: EventCallback | None = None,
) -> PlanResult:
    return _transaction(
        ctx,
        command_label="up",
        dry_run=dry_run,
        preflight=True,
        force=force,
        auto_fix_ports=auto_fix_ports,
        on_event=on_event,
        builder=lambda m, _r: build_up_plan(ctx.root, m, tuple(targets), timeout),
    )


def _teardown(
    ctx: AppContext,
    targets: tuple[str, ...] | list[str],
    force: bool,
    mode: str,
    dry_run: bool,
    on_event: EventCallback | None,
) -> PlanResult:
    return _transaction(
        ctx,
        command_label=mode,
        dry_run=dry_run,
        on_event=on_event,
        builder=lambda m, running: build_teardown_plan(
            ctx.root, m, tuple(targets), running, force, mode
        ),
    )


def down(
    ctx: AppContext,
    targets: tuple[str, ...] | list[str] = (),
    *,
    force: bool = False,
    dry_run: bool = False,
    on_event: EventCallback | None = None,
) -> PlanResult:
    return _teardown(ctx, targets, force, "down", dry_run, on_event)


def stop(
    ctx: AppContext,
    targets: tuple[str, ...] | list[str] = (),
    *,
    force: bool = False,
    dry_run: bool = False,
    on_event: EventCallback | None = None,
) -> PlanResult:
    return _teardown(ctx, targets, force, "stop", dry_run, on_event)


def restart(
    ctx: AppContext,
    services: tuple[str, ...] | list[str],
    *,
    recreate: bool = False,
    timeout: int = 300,
    dry_run: bool = False,
    force: bool = False,
    auto_fix_ports: bool = False,
    on_event: EventCallback | None = None,
) -> PlanResult:
    if not recreate and (force or auto_fix_ports):
        raise UsageError("--force / --auto-fix-ports 仅能与 --recreate 同时使用")
    return _transaction(
        ctx,
        command_label="restart --recreate" if recreate else "restart",
        dry_run=dry_run,
        preflight=recreate,
        force=force,
        auto_fix_ports=auto_fix_ports,
        on_event=on_event,
        builder=lambda m, _r: build_restart_plan(ctx.root, m, tuple(services), recreate, timeout),
    )


def pull(
    ctx: AppContext,
    targets: tuple[str, ...] | list[str] = (),
    *,
    dry_run: bool = False,
    on_event: EventCallback | None = None,
) -> PlanResult:
    return _transaction(
        ctx,
        command_label="pull",
        dry_run=dry_run,
        on_event=on_event,
        builder=lambda m, _r: build_pull_plan(ctx.root, m, tuple(targets)),
    )


def clean(
    ctx: AppContext, *, dry_run: bool = False, on_event: EventCallback | None = None
) -> PlanResult:
    return _transaction(
        ctx,
        command_label="clean",
        dry_run=dry_run,
        on_event=on_event,
        builder=lambda _m, _r: build_clean_plan(ctx.root),
    )


def _passthrough_rc(ctx: AppContext, rc: int, service: str) -> int:
    if rc != 0:
        model = try_model(ctx.compose)
        if model is not None and service not in model.services:
            raise UsageError(f"未知服务：{service}；可用：{', '.join(sorted(model.services))}")
    return rc


def _strip_dashdash(raw: list[str] | tuple[str, ...]) -> list[str]:
    return list(raw[1:]) if raw and raw[0] == "--" else list(raw)


def exec_service(
    ctx: AppContext, service: str, raw_cmd: list[str] | tuple[str, ...], *, tty: bool
) -> int:
    cmd = _strip_dashdash(raw_cmd)
    if not cmd:
        raise UsageError("用法：./dev exec <服务> -- <命令...>")
    res = ctx.compose.exec_container(service, cmd, tty=tty)
    return _passthrough_rc(ctx, res.returncode, service)


def logs(ctx: AppContext, service: str, *, follow: bool, tail: int | None) -> int:
    if tail is not None and tail < 0:
        raise UsageError("--tail 不能为负数")
    res = ctx.compose.logs(service, follow=follow, tail=tail)
    return _passthrough_rc(ctx, res.returncode, service)


def passthrough_compose(ctx: AppContext, raw_args: list[str] | tuple[str, ...]) -> int:
    args = _strip_dashdash(raw_args)
    if not args:
        raise UsageError("用法：./dev compose -- <docker compose 参数...>")
    return ctx.compose.passthrough(args).returncode
