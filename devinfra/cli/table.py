"""业务命令表：每条命令声明参数、选项解析、校验与执行，CLI 入口只按表分发。"""

from __future__ import annotations

import argparse
from dataclasses import asdict

from ..app import lifecycle, query, rotation, secrets
from ..app.context import AppContext
from ..app.doctor import run_doctor_outcome
from ..errors import UsageError
from .command_spec import (
    CommandResult,
    CommandSpec,
    IoOptions,
    arg_bool,
    arg_int,
    arg_int_opt,
    arg_str,
    arg_strs,
    make_on_event,
    strip_sep,
)
from .options import (
    CleanOptions,
    ComposeOptions,
    DiffOptions,
    DoctorOptions,
    EmptyOptions,
    ExecOptions,
    InitOptions,
    LogsOptions,
    PullOptions,
    RestartOptions,
    RotateSecretOptions,
    TeardownOptions,
    UpOptions,
    UrlsOptions,
)
from .render import (
    plan_summary,
    render_diff,
    render_env,
    render_findings,
    render_init,
    render_ps,
    render_rotation,
    render_urls,
    render_versions,
)

# ==================== 参数校验 ====================


def _validate_wait_timeout(ns: argparse.Namespace) -> None:
    if arg_int(ns, "wait_timeout", 300) <= 0:
        raise UsageError("--wait-timeout 必须是正整数")


def _validate_init(ns: argparse.Namespace) -> None:
    rotate = arg_bool(ns, "rotate_secrets")
    force = arg_bool(ns, "force")
    if rotate and not force:
        raise UsageError(
            "--rotate-secrets 必须与 --force 同时使用（仅重写 .env 文件，不修改数据库内部密码）"
        )
    if arg_bool(ns, "example") and (force or rotate):
        raise UsageError("--example 不能与 --force / --rotate-secrets 同时使用")


def _validate_restart(ns: argparse.Namespace) -> None:
    if not arg_strs(ns, "services"):
        raise UsageError("restart 至少需要指定一个服务或分组")
    if not arg_bool(ns, "recreate") and (
        arg_bool(ns, "force") or arg_bool(ns, "auto_fix_ports")
    ):
        raise UsageError("--force / --auto-fix-ports 仅能与 --recreate 同时使用")
    _validate_wait_timeout(ns)


def _validate_rotate_secret(ns: argparse.Namespace) -> None:
    if not arg_str(ns, "service"):
        raise UsageError("用法：./dev rotate-secret <服务> [--new-password PW] [--old-password PW]")
    _validate_wait_timeout(ns)


def _validate_exec(ns: argparse.Namespace) -> None:
    if not arg_str(ns, "service") or not arg_strs(ns, "cmd"):
        raise UsageError("用法：./dev exec <服务> -- <命令...>")


def _validate_logs(ns: argparse.Namespace) -> None:
    tail = arg_int_opt(ns, "tail")
    if tail is not None and tail < 0:
        raise UsageError("--tail 不能为负数")


def _validate_compose(ns: argparse.Namespace) -> None:
    if not strip_sep(arg_strs(ns, "args")):
        raise UsageError("用法：./dev compose -- <docker compose 参数...>")


# ==================== Namespace -> 强类型选项 ====================


def _parse_init(ns: argparse.Namespace) -> InitOptions:
    return InitOptions(
        force=arg_bool(ns, "force"),
        rotate_secrets=arg_bool(ns, "rotate_secrets"),
        example=arg_bool(ns, "example"),
    )


def _parse_up(ns: argparse.Namespace) -> UpOptions:
    return UpOptions(
        targets=arg_strs(ns, "targets"),
        force=arg_bool(ns, "force"),
        dry_run=arg_bool(ns, "dry_run"),
        wait_timeout=arg_int(ns, "wait_timeout", 300),
        auto_fix_ports=arg_bool(ns, "auto_fix_ports"),
    )


def _parse_teardown(ns: argparse.Namespace) -> TeardownOptions:
    return TeardownOptions(
        targets=arg_strs(ns, "targets"),
        force=arg_bool(ns, "force"),
        dry_run=arg_bool(ns, "dry_run"),
    )


def _parse_restart(ns: argparse.Namespace) -> RestartOptions:
    return RestartOptions(
        services=arg_strs(ns, "services"),
        recreate=arg_bool(ns, "recreate"),
        force=arg_bool(ns, "force"),
        dry_run=arg_bool(ns, "dry_run"),
        wait_timeout=arg_int(ns, "wait_timeout", 300),
        auto_fix_ports=arg_bool(ns, "auto_fix_ports"),
    )


def _parse_pull(ns: argparse.Namespace) -> PullOptions:
    return PullOptions(targets=arg_strs(ns, "targets"), dry_run=arg_bool(ns, "dry_run"))


def _parse_clean(ns: argparse.Namespace) -> CleanOptions:
    return CleanOptions(yes=arg_bool(ns, "yes"), dry_run=arg_bool(ns, "dry_run"))


def _parse_rotate_secret(ns: argparse.Namespace) -> RotateSecretOptions:
    return RotateSecretOptions(
        service=arg_str(ns, "service"),
        new_password=arg_str(ns, "new_password"),
        old_password=arg_str(ns, "old_password"),
        wait_timeout=arg_int(ns, "wait_timeout", 300),
        dry_run=arg_bool(ns, "dry_run"),
    )


def _parse_urls(ns: argparse.Namespace) -> UrlsOptions:
    return UrlsOptions(targets=arg_strs(ns, "targets"), show_all=arg_bool(ns, "all"))


def _parse_logs(ns: argparse.Namespace) -> LogsOptions:
    return LogsOptions(
        service=arg_str(ns, "service"),
        follow=arg_bool(ns, "follow"),
        tail=arg_int_opt(ns, "tail"),
    )


def _parse_exec(ns: argparse.Namespace) -> ExecOptions:
    return ExecOptions(service=arg_str(ns, "service"), cmd=arg_strs(ns, "cmd"))


def _parse_doctor(ns: argparse.Namespace) -> DoctorOptions:
    return DoctorOptions(fix_ports=arg_bool(ns, "fix_ports"))


def _parse_diff(ns: argparse.Namespace) -> DiffOptions:
    return DiffOptions(targets=arg_strs(ns, "targets"))


def _parse_compose(ns: argparse.Namespace) -> ComposeOptions:
    return ComposeOptions(args=arg_strs(ns, "args"))


def _parse_empty(_ns: argparse.Namespace) -> EmptyOptions:
    return EmptyOptions()


# ==================== 命令执行 ====================


def _run_init(ctx: AppContext, opts: InitOptions, io: IoOptions) -> CommandResult:
    _ = io
    res = (
        secrets.write_example(ctx)
        if opts.example
        else secrets.init_env(ctx, force=opts.force, rotate_secrets=opts.rotate_secrets)
    )
    return CommandResult(data=asdict(res), text=render_init(res))


def _run_up(ctx: AppContext, opts: UpOptions, io: IoOptions) -> CommandResult:
    res = lifecycle.up(
        ctx,
        opts.targets,
        force=opts.force,
        dry_run=opts.dry_run,
        timeout=opts.wait_timeout,
        auto_fix_ports=opts.auto_fix_ports,
        on_event=make_on_event(io, opts.dry_run),
    )
    return CommandResult(data=res, text=plan_summary("up", res))


def _run_teardown(
    name: str, ctx: AppContext, opts: TeardownOptions, io: IoOptions
) -> CommandResult:
    fn = lifecycle.down if name == "down" else lifecycle.stop
    res = fn(
        ctx,
        opts.targets,
        force=opts.force,
        dry_run=opts.dry_run,
        on_event=make_on_event(io, opts.dry_run),
    )
    return CommandResult(data=res, text=plan_summary(name, res))


def _run_down(ctx: AppContext, opts: TeardownOptions, io: IoOptions) -> CommandResult:
    return _run_teardown("down", ctx, opts, io)


def _run_stop(ctx: AppContext, opts: TeardownOptions, io: IoOptions) -> CommandResult:
    return _run_teardown("stop", ctx, opts, io)


def _run_restart(ctx: AppContext, opts: RestartOptions, io: IoOptions) -> CommandResult:
    res = lifecycle.restart(
        ctx,
        opts.services,
        recreate=opts.recreate,
        timeout=opts.wait_timeout,
        dry_run=opts.dry_run,
        force=opts.force,
        auto_fix_ports=opts.auto_fix_ports,
        on_event=make_on_event(io, opts.dry_run),
    )
    return CommandResult(data=res, text=plan_summary("restart", res))


def _run_pull(ctx: AppContext, opts: PullOptions, io: IoOptions) -> CommandResult:
    res = lifecycle.pull(
        ctx, opts.targets, dry_run=opts.dry_run, on_event=make_on_event(io, opts.dry_run)
    )
    return CommandResult(data=res, text=plan_summary("pull", res))


def _confirm_clean(opts: CleanOptions, io: IoOptions) -> bool:
    if opts.yes or opts.dry_run:
        return True
    interactive_text = io.fmt == "text" and io.stream != "jsonl"
    if not interactive_text and io.confirm is None:
        raise UsageError("非交互模式下执行 clean 必须显式传入 --yes（或使用 --dry-run）")
    if interactive_text:
        print("⚠️  这会删除项目全部容器、网络与命名卷（MySQL/ES/Kafka 等数据不可逆）！")
    reader = io.confirm or input
    try:
        ans = reader("确认继续？输入 yes: " if interactive_text else "")
    except EOFError:
        ans = ""
    return ans.strip() == "yes"


def _run_clean(ctx: AppContext, opts: CleanOptions, io: IoOptions) -> CommandResult:
    if not _confirm_clean(opts, io):
        return CommandResult(
            data={"cancelled": True, "message": "已取消"},
            text="已取消",
            error={"code": "cancelled", "message": "已取消"},
            exit_code=1,
        )
    res = lifecycle.clean(ctx, dry_run=opts.dry_run, on_event=make_on_event(io, opts.dry_run))
    return CommandResult(data=res, text=plan_summary("clean", res))


def _run_rotate_secret(
    ctx: AppContext, opts: RotateSecretOptions, io: IoOptions
) -> CommandResult:
    res = rotation.rotate_secret(
        ctx,
        opts.service,
        new_password=opts.new_password,
        old_password=opts.old_password,
        timeout=opts.wait_timeout,
        dry_run=opts.dry_run,
        on_event=make_on_event(io, opts.dry_run),
    )
    return CommandResult(data=asdict(res), text=render_rotation(res))


def _run_ps(ctx: AppContext, _opts: EmptyOptions, io: IoOptions) -> CommandResult:
    _ = io
    rows = query.get_ps(ctx)
    return CommandResult(data=rows, text=render_ps(rows))


def _run_urls(ctx: AppContext, opts: UrlsOptions, io: IoOptions) -> CommandResult:
    _ = io
    rows = query.get_urls(ctx, opts.targets, show_all=opts.show_all)
    return CommandResult(data=rows, text=render_urls(rows))


def _run_versions(ctx: AppContext, _opts: EmptyOptions, io: IoOptions) -> CommandResult:
    _ = io
    rows = query.get_versions(ctx)
    return CommandResult(data=rows, text=render_versions(rows))


def _run_env(ctx: AppContext, _opts: EmptyOptions, io: IoOptions) -> CommandResult:
    _ = io
    rows = query.get_env_vars(ctx)
    return CommandResult(data=rows, text=render_env(rows))


def _run_diff(ctx: AppContext, opts: DiffOptions, io: IoOptions) -> CommandResult:
    _ = io
    rows = query.get_diff(ctx, opts.targets)
    return CommandResult(data=rows, text=render_diff(rows))


def _run_doctor(ctx: AppContext, opts: DoctorOptions, io: IoOptions) -> CommandResult:
    _ = io
    outcome = run_doctor_outcome(ctx, fix_ports=opts.fix_ports)
    summary = outcome.summary
    error: dict[str, object] | None = (
        {"code": "doctor_failed", "message": f"体检发现 {summary['fail']} 项阻断问题"}
        if outcome.has_fail
        else None
    )
    lines: list[str] = []
    if outcome.fixed_ports:
        fixes_txt = ", ".join(f"{f.var}: {f.current} -> {f.expected}" for f in outcome.fixed_ports)
        lines.append(f"已写回 .env 修正联动端口：{fixes_txt}")
    summary_line = (
        f"\n体检结果：PASS {summary['pass']} / WARN {summary['warn']} / "
        f"FAIL {summary['fail']} / INFO {summary['info']}"
    )
    lines.append(render_findings(outcome.findings) + summary_line)
    return CommandResult(
        data=outcome.to_data(),
        text="\n".join(lines),
        error=error,
        exit_code=1 if outcome.has_fail else 0,
    )


def _run_exec(ctx: AppContext, opts: ExecOptions, io: IoOptions) -> CommandResult:
    rc = lifecycle.exec_service(ctx, opts.service, opts.cmd, tty=io.tty)
    hint = (
        f"提示：{opts.service} 可能未运行，或容器内命令退出码为 {rc}（先 ./dev ps 检查）"
        if rc != 0
        else ""
    )
    return CommandResult(exit_code=rc, text=hint, passthrough=True)


def _run_logs(ctx: AppContext, opts: LogsOptions, io: IoOptions) -> CommandResult:
    _ = io
    rc = lifecycle.logs(ctx, opts.service, follow=opts.follow, tail=opts.tail)
    hint = f"提示：{opts.service} 可能未运行（先 ./dev ps 检查）" if rc != 0 else ""
    return CommandResult(exit_code=rc, text=hint, passthrough=True)


def _run_compose(ctx: AppContext, opts: ComposeOptions, io: IoOptions) -> CommandResult:
    _ = io
    rc = lifecycle.passthrough_compose(ctx, strip_sep(opts.args))
    return CommandResult(exit_code=rc, passthrough=True)


# ==================== 参数配置 ====================


def _configure_init(p: argparse.ArgumentParser) -> None:
    p.add_argument("--force", action="store_true", help="补齐缺失密钥，保留已有密钥与非密钥配置")
    p.add_argument(
        "--rotate-secrets",
        action="store_true",
        help="与 --force 同用：仅重写 .env 中的密钥（不改数据库内部密码；在线轮换用 rotate-secret）",
    )
    p.add_argument("--example", action="store_true", help="从 spec.toml 重新生成 .env.example 模板")


def _configure_up(p: argparse.ArgumentParser) -> None:
    p.add_argument("targets", nargs="*", help="服务名或分组名；缺省为默认栈 mysql+redis")
    p.add_argument("--force", action="store_true", help="跳过端口与内存预算检查（不豁免密钥/互斥）")
    p.add_argument("--dry-run", action="store_true", help="只做预检并打印将执行的 compose 命令")
    p.add_argument("--wait-timeout", type=int, default=300, help="等待服务就绪的秒数（默认 300）")
    p.add_argument(
        "--auto-fix-ports",
        action="store_true",
        help="执行前自动把不满足偏移约束的联动端口写回 .env（如 NACOS_GRPC_PORT）",
    )


def _configure_down(p: argparse.ArgumentParser) -> None:
    p.add_argument("targets", nargs="*", help="只移除指定服务/分组；缺省为整个项目")
    p.add_argument("--force", action="store_true", help="忽略反向依赖保护")
    p.add_argument("--dry-run", action="store_true", help="只打印将执行的 compose 命令")


def _configure_stop(p: argparse.ArgumentParser) -> None:
    p.add_argument("targets", nargs="*", help="只停止指定服务/分组；缺省为整个项目")
    p.add_argument("--force", action="store_true", help="忽略反向依赖保护")
    p.add_argument("--dry-run", action="store_true", help="只打印将执行的 compose 命令")


def _configure_restart(p: argparse.ArgumentParser) -> None:
    p.add_argument("services", nargs="+", help="服务名或分组名")
    p.add_argument(
        "--recreate", action="store_true", help="按当前 .env/compose 重建容器（执行完整启动前检查）"
    )
    p.add_argument("--force", action="store_true", help="--recreate 预检时跳过端口与内存预算检查")
    p.add_argument("--dry-run", action="store_true", help="只打印将执行的 compose 命令")
    p.add_argument(
        "--wait-timeout", type=int, default=300, help="--recreate 时等待服务就绪的秒数（默认 300）"
    )
    p.add_argument(
        "--auto-fix-ports", action="store_true", help="--recreate 预检前自动修正联动端口写回 .env"
    )


def _configure_noop(p: argparse.ArgumentParser) -> None:
    _ = p


def _configure_urls(p: argparse.ArgumentParser) -> None:
    p.add_argument("targets", nargs="*", help="限定服务 / 分组")
    p.add_argument("--all", action="store_true", help="显示全部服务的端点")


def _configure_logs(p: argparse.ArgumentParser) -> None:
    p.add_argument("service", help="服务名")
    p.add_argument("-f", "--follow", action="store_true", help="跟踪输出")
    p.add_argument("--tail", type=int, default=None, help="只看最后 N 行")


def _configure_pull(p: argparse.ArgumentParser) -> None:
    p.add_argument("targets", nargs="*", help="服务名 / 分组")
    p.add_argument("--dry-run", action="store_true", help="只打印将执行的 compose 命令")


def _configure_clean(p: argparse.ArgumentParser) -> None:
    p.add_argument("--yes", action="store_true", help="跳过二次确认")
    p.add_argument(
        "--dry-run", action="store_true", help="只打印将执行的 compose 命令（无需 --yes）"
    )


def _configure_exec(p: argparse.ArgumentParser) -> None:
    p.add_argument("service", help="服务名")
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="-- 要执行的命令")


def _configure_doctor(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--fix-ports",
        action="store_true",
        help="将不满足偏移约定的联动端口变量自动修正写回 .env（默认只报告不改文件）",
    )


def _configure_rotate_secret(p: argparse.ArgumentParser) -> None:
    p.add_argument("service", help="支持在线轮换的服务（当前：mysql）")
    p.add_argument(
        "--new-password", default="", help="新密码（缺省自动生成符合强度规则的强随机密码）"
    )
    p.add_argument(
        "--old-password", default="", help="当前真实密码（缺省取 .env 中的值；.env 不准时指定）"
    )
    p.add_argument("--wait-timeout", type=int, default=300, help="重建等待健康的秒数（默认 300）")
    p.add_argument("--dry-run", action="store_true", help="只展示轮换与回滚步骤，不执行")


def _configure_diff(p: argparse.ArgumentParser) -> None:
    p.add_argument("targets", nargs="*", help="限定服务 / 分组；缺省全部服务")


def _configure_compose(p: argparse.ArgumentParser) -> None:
    p.add_argument("args", nargs=argparse.REMAINDER, help="-- docker compose 参数")


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        name="init",
        help="生成 .env（随机密钥，权限 0600）或同步 .env.example",
        configure=_configure_init,
        parse=_parse_init,
        run=_run_init,
        validate=_validate_init,
        streamable=True,
    ),
    CommandSpec(
        name="up",
        help="启动服务（默认栈 / 服务名 / 分组名）",
        configure=_configure_up,
        parse=_parse_up,
        run=_run_up,
        validate=_validate_wait_timeout,
        streamable=True,
    ),
    CommandSpec(
        name="down",
        help="停止并移除容器（无参数=全部；不删卷；不连带依赖）",
        configure=_configure_down,
        parse=_parse_teardown,
        run=_run_down,
        streamable=True,
    ),
    CommandSpec(
        name="stop",
        help="只停止不删除（无参数=全部；不连带依赖）",
        configure=_configure_stop,
        parse=_parse_teardown,
        run=_run_stop,
        streamable=True,
    ),
    CommandSpec(
        name="restart",
        help="重启指定服务或分组（改 .env/镜像请用 --recreate 或 up）",
        configure=_configure_restart,
        parse=_parse_restart,
        run=_run_restart,
        validate=_validate_restart,
        streamable=True,
    ),
    CommandSpec(
        name="ps",
        help="查看全部项目容器状态与配置漂移（含未创建/已停止）",
        configure=_configure_noop,
        parse=_parse_empty,
        run=_run_ps,
    ),
    CommandSpec(
        name="urls",
        help="打印访问地址（默认只显示运行中服务，端口取容器实际绑定）",
        configure=_configure_urls,
        parse=_parse_urls,
        run=_run_urls,
    ),
    CommandSpec(
        name="logs",
        help="查看单个服务日志（无超时、不重试）",
        configure=_configure_logs,
        parse=_parse_logs,
        run=_run_logs,
        validate=_validate_logs,
        output_flags=False,
    ),
    CommandSpec(
        name="pull",
        help="拉取镜像（缺省为全部服务）",
        configure=_configure_pull,
        parse=_parse_pull,
        run=_run_pull,
        streamable=True,
    ),
    CommandSpec(
        name="clean",
        help="删除全部容器、网络与数据卷（不可逆）",
        configure=_configure_clean,
        parse=_parse_clean,
        run=_run_clean,
        streamable=True,
    ),
    CommandSpec(
        name="exec",
        help="在容器内执行命令（透传容器命令退出码）",
        configure=_configure_exec,
        parse=_parse_exec,
        run=_run_exec,
        validate=_validate_exec,
        output_flags=False,
    ),
    CommandSpec(
        name="doctor",
        help="环境体检：密钥/端口/内存/一致性/运行中凭据一致性（默认只读）",
        configure=_configure_doctor,
        parse=_parse_doctor,
        run=_run_doctor,
    ),
    CommandSpec(
        name="rotate-secret",
        help="在线轮换服务密码：库内改密 → 写 .env → 重建 → 验证（失败自动回滚）",
        configure=_configure_rotate_secret,
        parse=_parse_rotate_secret,
        run=_run_rotate_secret,
        validate=_validate_rotate_secret,
        streamable=True,
    ),
    CommandSpec(
        name="diff",
        help="三维漂移对比（配置 hash/端口 + 镜像 ID + 运行健康）",
        configure=_configure_diff,
        parse=_parse_diff,
        run=_run_diff,
    ),
    CommandSpec(
        name="env",
        help="列出全部已声明变量（密钥脱敏、当前有效值与来源）",
        configure=_configure_noop,
        parse=_parse_empty,
        run=_run_env,
    ),
    CommandSpec(
        name="versions",
        help="列出服务镜像与版本",
        configure=_configure_noop,
        parse=_parse_empty,
        run=_run_versions,
    ),
    CommandSpec(
        name="compose",
        help="逃生口：透传任意 docker compose 参数（无超时、不重试）",
        configure=_configure_compose,
        parse=_parse_compose,
        run=_run_compose,
        validate=_validate_compose,
        output_flags=False,
    ),
)

COMMANDS_BY_NAME: dict[str, CommandSpec] = {spec.name: spec for spec in COMMANDS}
