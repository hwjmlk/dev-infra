"""业务命令表：每条命令声明参数、校验与执行，CLI 入口只按表分发。"""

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


# ==================== 命令执行 ====================


def _run_init(ctx: AppContext, ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    res = (
        secrets.write_example(ctx)
        if arg_bool(ns, "example")
        else secrets.init_env(
            ctx, force=arg_bool(ns, "force"), rotate_secrets=arg_bool(ns, "rotate_secrets")
        )
    )
    return CommandResult(data=asdict(res), text=render_init(res))


def _run_up(ctx: AppContext, ns: argparse.Namespace, io: IoOptions) -> CommandResult:
    dry_run = arg_bool(ns, "dry_run")
    res = lifecycle.up(
        ctx,
        arg_strs(ns, "targets"),
        force=arg_bool(ns, "force"),
        dry_run=dry_run,
        timeout=arg_int(ns, "wait_timeout", 300),
        auto_fix_ports=arg_bool(ns, "auto_fix_ports"),
        on_event=make_on_event(io, dry_run),
    )
    return CommandResult(data=res, text=plan_summary("up", res))


def _run_teardown(
    name: str, ctx: AppContext, ns: argparse.Namespace, io: IoOptions
) -> CommandResult:
    fn = lifecycle.down if name == "down" else lifecycle.stop
    dry_run = arg_bool(ns, "dry_run")
    res = fn(
        ctx,
        arg_strs(ns, "targets"),
        force=arg_bool(ns, "force"),
        dry_run=dry_run,
        on_event=make_on_event(io, dry_run),
    )
    return CommandResult(data=res, text=plan_summary(name, res))


def _run_down(ctx: AppContext, ns: argparse.Namespace, io: IoOptions) -> CommandResult:
    return _run_teardown("down", ctx, ns, io)


def _run_stop(ctx: AppContext, ns: argparse.Namespace, io: IoOptions) -> CommandResult:
    return _run_teardown("stop", ctx, ns, io)


def _run_restart(ctx: AppContext, ns: argparse.Namespace, io: IoOptions) -> CommandResult:
    dry_run = arg_bool(ns, "dry_run")
    res = lifecycle.restart(
        ctx,
        arg_strs(ns, "services"),
        recreate=arg_bool(ns, "recreate"),
        timeout=arg_int(ns, "wait_timeout", 300),
        dry_run=dry_run,
        force=arg_bool(ns, "force"),
        auto_fix_ports=arg_bool(ns, "auto_fix_ports"),
        on_event=make_on_event(io, dry_run),
    )
    return CommandResult(data=res, text=plan_summary("restart", res))


def _run_pull(ctx: AppContext, ns: argparse.Namespace, io: IoOptions) -> CommandResult:
    dry_run = arg_bool(ns, "dry_run")
    res = lifecycle.pull(
        ctx, arg_strs(ns, "targets"), dry_run=dry_run, on_event=make_on_event(io, dry_run)
    )
    return CommandResult(data=res, text=plan_summary("pull", res))


def _confirm_clean(ns: argparse.Namespace, io: IoOptions) -> bool:
    yes = arg_bool(ns, "yes")
    dry_run = arg_bool(ns, "dry_run")
    if yes or dry_run:
        return True
    interactive_text = io.fmt == "text"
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


def _run_clean(ctx: AppContext, ns: argparse.Namespace, io: IoOptions) -> CommandResult:
    if not _confirm_clean(ns, io):
        return CommandResult(
            data={"cancelled": True, "message": "已取消"},
            text="已取消",
            error={"code": "cancelled", "message": "已取消"},
            exit_code=1,
        )
    dry_run = arg_bool(ns, "dry_run")
    res = lifecycle.clean(ctx, dry_run=dry_run, on_event=make_on_event(io, dry_run))
    return CommandResult(data=res, text=plan_summary("clean", res))


def _run_rotate_secret(
    ctx: AppContext, ns: argparse.Namespace, io: IoOptions
) -> CommandResult:
    dry_run = arg_bool(ns, "dry_run")
    res = rotation.rotate_secret(
        ctx,
        arg_str(ns, "service"),
        new_password=arg_str(ns, "new_password"),
        old_password=arg_str(ns, "old_password"),
        timeout=arg_int(ns, "wait_timeout", 300),
        dry_run=dry_run,
        on_event=make_on_event(io, dry_run),
    )
    return CommandResult(data=asdict(res), text=render_rotation(res))


def _run_ps(ctx: AppContext, _ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    rows = query.get_ps(ctx)
    return CommandResult(data=rows, text=render_ps(rows))


def _run_urls(ctx: AppContext, ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    rows = query.get_urls(ctx, arg_strs(ns, "targets"), show_all=arg_bool(ns, "all"))
    return CommandResult(data=rows, text=render_urls(rows))


def _run_versions(ctx: AppContext, _ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    rows = query.get_versions(ctx)
    return CommandResult(data=rows, text=render_versions(rows))


def _run_env(ctx: AppContext, _ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    rows = query.get_env_vars(ctx)
    return CommandResult(data=rows, text=render_env(rows))


def _run_diff(ctx: AppContext, ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    rows = query.get_diff(ctx, arg_strs(ns, "targets"))
    return CommandResult(data=rows, text=render_diff(rows))


def _run_doctor(ctx: AppContext, ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    outcome = run_doctor_outcome(ctx, fix_ports=arg_bool(ns, "fix_ports"))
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


def _run_exec(ctx: AppContext, ns: argparse.Namespace, io: IoOptions) -> CommandResult:
    service = arg_str(ns, "service")
    rc = lifecycle.exec_service(ctx, service, arg_strs(ns, "cmd"), tty=io.tty)
    hint = (
        f"提示：{service} 可能未运行，或容器内命令退出码为 {rc}（先 ./dev ps 检查）"
        if rc != 0
        else ""
    )
    return CommandResult(exit_code=rc, text=hint, passthrough=True)


def _run_logs(ctx: AppContext, ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    service = arg_str(ns, "service")
    rc = lifecycle.logs(ctx, service, follow=arg_bool(ns, "follow"), tail=arg_int_opt(ns, "tail"))
    hint = f"提示：{service} 可能未运行（先 ./dev ps 检查）" if rc != 0 else ""
    return CommandResult(exit_code=rc, text=hint, passthrough=True)


def _run_compose(ctx: AppContext, ns: argparse.Namespace, _io: IoOptions) -> CommandResult:
    rc = lifecycle.passthrough_compose(ctx, strip_sep(arg_strs(ns, "args")))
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
    CommandSpec("init", "生成 .env（随机密钥，权限 0600）或同步 .env.example", _configure_init, _run_init, _validate_init),
    CommandSpec("up", "启动服务（默认栈 / 服务名 / 分组名）", _configure_up, _run_up, _validate_wait_timeout),
    CommandSpec("down", "停止并移除容器（无参数=全部；不删卷；不连带依赖）", _configure_down, _run_down),
    CommandSpec("stop", "只停止不删除（无参数=全部；不连带依赖）", _configure_stop, _run_stop),
    CommandSpec("restart", "重启指定服务或分组（改 .env/镜像请用 --recreate 或 up）", _configure_restart, _run_restart, _validate_restart),
    CommandSpec("ps", "查看全部项目容器状态与配置漂移（含未创建/已停止）", _configure_noop, _run_ps),
    CommandSpec("urls", "打印访问地址（默认只显示运行中服务，端口取容器实际绑定）", _configure_urls, _run_urls),
    CommandSpec("logs", "查看单个服务日志（无超时、不重试）", _configure_logs, _run_logs, passthrough=True),
    CommandSpec("pull", "拉取镜像（缺省为全部服务）", _configure_pull, _run_pull),
    CommandSpec("clean", "删除全部容器、网络与数据卷（不可逆）", _configure_clean, _run_clean),
    CommandSpec("exec", "在容器内执行命令（透传容器命令退出码）", _configure_exec, _run_exec, passthrough=True),
    CommandSpec("doctor", "环境体检：密钥/端口/内存/一致性/运行中凭据一致性（默认只读）", _configure_doctor, _run_doctor),
    CommandSpec("rotate-secret", "在线轮换服务密码：库内改密 → 写 .env → 重建 → 验证（失败自动回滚）", _configure_rotate_secret, _run_rotate_secret, _validate_rotate_secret),
    CommandSpec("diff", "三维漂移对比（配置 hash/端口 + 镜像 ID + 运行健康）", _configure_diff, _run_diff),
    CommandSpec("env", "列出全部已声明变量（密钥脱敏、当前有效值与来源）", _configure_noop, _run_env),
    CommandSpec("versions", "列出服务镜像与版本", _configure_noop, _run_versions),
    CommandSpec("compose", "逃生口：透传任意 docker compose 参数（无超时、不重试）", _configure_compose, _run_compose, passthrough=True),
)

COMMANDS_BY_NAME: dict[str, CommandSpec] = {spec.name: spec for spec in COMMANDS}
