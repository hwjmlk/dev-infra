"""dev-infra 命令行入口：参数解析与命令分发。

分发结构：两类命令，各一张分发表。
- 轻命令（init/exec/...）：main 里的 handlers 字典，签名 (root, args)。
- facts 命令（doctor/up/...）：FACTS_HANDLERS 字典，签名 (FactsCtx)；
  处理器用 @_facts_handler(needs_compose_env=...) 声明是否需要占位 env。
main 负责：解析参数 → 按命令取上下文 → 查表调用 → 统一错误处理。
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar, cast

from .catalog import Catalog, load_catalog
from .checks import CheckResult, check_runtime, host_env_errors
from .docker_cli import compose
from .envfile import Env
from .errors import DevError
from .facts import Facts, load_facts

# 命令实现集中在 commands.py，这里只做分发。
from . import commands as cmd_mod


def resolve_root() -> Path:
    raw = os.environ.get("DEV_INFRA_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def _load_context(root: Path, env: Env) -> tuple[Facts, Catalog]:
    catalog = load_catalog(root)
    host_errors = host_env_errors(env)
    if host_errors:
        raise DevError(
            "环境变量校验失败：\n" + "\n".join(f"  - {e}" for e in host_errors))
    try:
        facts = load_facts(root)
    except DevError as exc:
        # 缺失/空密钥会让 `compose config` 失败，用占位值重试，
        # 让只读命令与 .env 检查仍可用。
        compose_env = cmd_mod.light_compose_env(root)
        if compose_env is None:
            # 密钥齐全说明失败根因不是缺密钥，带上原始 stderr 细节。
            raise DevError(
                (f"compose 配置不可读且 .env 必填密钥齐全，"
                 f"请检查 compose.yaml / catalog.toml\n根因：{exc}")) from None
        facts = load_facts(root, extra_env=compose_env)
    return facts, catalog


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dev",
        description="dev-infra —— 通用 Java 开发中间件栈（Compose 薄封装）",
        epilog=("运行时事实源是 compose.yaml；展示元数据在 catalog.toml；"
                "长文踩坑见 docs/pitfalls.md。"))
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    p = sub.add_parser("init", help="生成 .env（随机密钥，权限 0600）")
    p.add_argument("--force", action="store_true",
                   help="补齐缺失密钥，保留已有密钥与非密钥配置")
    p.add_argument("--rotate-secrets", action="store_true",
                   help="与 --force 同用：轮换全部已有密钥（会与旧数据卷密码不一致）")

    p = sub.add_parser("up", help="启动服务（默认栈 / 服务名 / 分组名）")
    p.add_argument("targets", nargs="*", help="服务名或分组名；缺省为默认栈 mysql+redis")
    p.add_argument("--force", action="store_true", help="跳过端口与内存预算检查")
    p.add_argument("--dry-run", action="store_true", help="只打印解析结果与 compose 命令")
    p.add_argument("--wait-timeout", type=int, default=300,
                   help="等待服务就绪的秒数（默认 300）")

    p = sub.add_parser("down", help="停止并移除容器（无参数=全部；不删卷）")
    p.add_argument("targets", nargs="*", help="只移除选中闭包；缺省为整个项目")
    p.add_argument("--force", action="store_true", help="忽略反向依赖保护")

    p = sub.add_parser("stop", help="只停止不删除（无参数=全部）")
    p.add_argument("targets", nargs="*", help="只停止选中闭包；缺省为整个项目")
    p.add_argument("--force", action="store_true", help="忽略反向依赖保护")

    p = sub.add_parser("restart", help="重启指定服务（改 .env/镜像请用 --recreate 或 up）")
    p.add_argument("services", nargs="+", help="服务名")
    p.add_argument("--recreate", action="store_true",
                   help="按当前 .env/compose 重建容器（up --force-recreate）")

    p = sub.add_parser("ps", help="查看全部项目容器状态（含未创建/已停止）")
    p.add_argument("--json", action="store_true", help="输出 JSON")

    p = sub.add_parser("urls", help="打印访问地址（默认只显示运行中服务）")
    p.add_argument("targets", nargs="*", help="限定服务 / 分组")
    p.add_argument("--all", action="store_true", help="显示全部服务的端点")
    p.add_argument("--json", action="store_true", help="输出 JSON")

    p = sub.add_parser("logs", help="查看单个服务日志")
    p.add_argument("service", help="服务名")
    p.add_argument("-f", "--follow", action="store_true", help="跟踪输出")
    p.add_argument("--tail", type=int, default=None, help="只看最后 N 行")

    p = sub.add_parser("pull", help="拉取镜像（缺省为全部服务）")
    p.add_argument("targets", nargs="*", help="服务名 / 分组")

    p = sub.add_parser("clean", help="删除全部容器、网络与数据卷（不可逆）")
    p.add_argument("--yes", action="store_true", help="跳过二次确认")

    p = sub.add_parser("exec", help="在容器内执行命令")
    p.add_argument("service", help="服务名")
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="-- 要执行的命令")

    p = sub.add_parser("doctor", help="环境体检（只读）：密钥/端口/内存/运行环境")
    p.add_argument("--json", action="store_true", help="输出 JSON")

    p = sub.add_parser("env", help="列出全部变量（密钥脱敏、端口解析值与来源）")
    p.add_argument("--json", action="store_true", help="输出 JSON")

    p = sub.add_parser("versions", help="列出服务镜像与版本")
    p.add_argument("--json", action="store_true", help="输出 JSON")

    p = sub.add_parser("compose", help="逃生口：透传任意 docker compose 参数")
    p.add_argument("args", nargs=argparse.REMAINDER, help="-- docker compose 参数")

    p = sub.add_parser("help", help="显示帮助")
    p.add_argument("topic", nargs="?", help="命令名")
    return parser


@dataclass
class ParsedArgs:
    """argparse.Namespace 的类型化快照（避免把 Any 扩散到处理器）。"""
    command: str | None = None
    topic: str | None = None
    force: bool = False
    rotate_secrets: bool = False
    dry_run: bool = False
    wait_timeout: int = 300
    targets: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    recreate: bool = False
    all: bool = False
    json: bool = False
    service: str = ""
    follow: bool = False
    tail: int | None = None
    yes: bool = False
    cmd: list[str] = field(default_factory=list)
    args: list[str] = field(default_factory=list)


def _ns_bool(ns: dict[str, object], key: str) -> bool:
    return ns.get(key) is True


def _ns_str(ns: dict[str, object], key: str, default: str = "") -> str:
    value = ns.get(key)
    return value if isinstance(value, str) else default


def _ns_opt_str(ns: dict[str, object], key: str) -> str | None:
    value = ns.get(key)
    return value if isinstance(value, str) else None


def _ns_opt_int(ns: dict[str, object], key: str) -> int | None:
    value = ns.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _ns_str_list(ns: dict[str, object], key: str) -> list[str]:
    value = ns.get(key)
    if not isinstance(value, list):
        return []
    return [item if isinstance(item, str) else str(item)
            for item in cast(list[object], value)]


def parse_args(argv: list[str] | None = None) -> ParsedArgs:
    namespace = build_parser().parse_args(argv)
    ns = cast(dict[str, object], vars(namespace))
    wait_timeout = _ns_opt_int(ns, "wait_timeout")
    return ParsedArgs(
        command=_ns_opt_str(ns, "command"),
        topic=_ns_opt_str(ns, "topic"),
        force=_ns_bool(ns, "force"),
        rotate_secrets=_ns_bool(ns, "rotate_secrets"),
        dry_run=_ns_bool(ns, "dry_run"),
        wait_timeout=300 if wait_timeout is None else wait_timeout,
        targets=_ns_str_list(ns, "targets"),
        services=_ns_str_list(ns, "services"),
        recreate=_ns_bool(ns, "recreate"),
        all=_ns_bool(ns, "all"),
        json=_ns_bool(ns, "json"),
        service=_ns_str(ns, "service"),
        follow=_ns_bool(ns, "follow"),
        tail=_ns_opt_int(ns, "tail"),
        yes=_ns_bool(ns, "yes"),
        cmd=_ns_str_list(ns, "cmd"),
        args=_ns_str_list(ns, "args"),
    )


def _doctor_without_facts(_root: Path, json_output: bool,
                          cause: str = "") -> int:
    results = check_runtime()
    if cause:
        message = f"无法读取 compose 配置\n根因：{cause}"
    else:
        message = "无法读取 compose 配置（Docker CLI 不可用或 compose.yaml/catalog 有误）"
    results.append(CheckResult(
        "compose 配置", "FAIL", message,
        ("确认 docker 命令可用且 compose.yaml、catalog.toml 合法；"
         "检查 .env 中的 BIND_ADDR / INFRA_HOST / ROCKETMQ_HOST")))
    if json_output:
        cmd_mod.print_json([
            {"name": r.name, "status": r.status, "message": r.message,
             "fix": r.fix} for r in results])
        return 1
    return 0 if cmd_mod.print_results(results) else 1


# ---- 轻命令：只需要 root 与 args，不加载 .env / facts ----

def _cmd_help(parser: argparse.ArgumentParser, args: ParsedArgs) -> int:
    if not args.topic:
        parser.print_help()
        return 0
    try:
        _ = parser.parse_args([args.topic, "--help"])
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def _cmd_compose(root: Path, args: ParsedArgs) -> int:
    passthrough = cmd_mod.strip_leading_dash(args.args)
    if not passthrough:
        raise DevError("用法：./dev compose -- <docker compose 参数...>")
    # 不注入占位 env：缺密钥时让 Compose 自然报错，避免用假密码创建容器
    return compose(root, passthrough, profiles=None, capture=False,
                   check=False, progress=False, env=None).returncode


# ---- facts 命令：需要 facts + catalog（+ env）----


@dataclass
class FactsCtx:
    """facts 类命令的共享上下文（在 main 中一次装配）。"""
    root: Path
    args: ParsedArgs
    env: Env
    json_output: bool
    facts: Facts
    catalog: Catalog
    compose_env: dict[str, str] | None = None  # 仅 teardown/restart/pull 用


_FactsFn = TypeVar("_FactsFn", bound=Callable[[FactsCtx], int])


def _facts_handler(needs_compose_env: bool = False
                   ) -> Callable[[_FactsFn], _FactsFn]:
    """注册 facts 命令处理器：声明是否需要占位 compose_env。"""

    def wrap(fn: _FactsFn) -> _FactsFn:
        setattr(fn, "_needs_compose_env", needs_compose_env)
        return fn
    return wrap


def _handler_needs_compose_env(handler: Callable[[FactsCtx], int]) -> bool:
    value = cast(object, getattr(handler, "_needs_compose_env", False))
    return value is True


@_facts_handler()
def _facts_doctor(ctx: FactsCtx) -> int:
    return cmd_mod.do_doctor(ctx.root, ctx.facts, ctx.env, ctx.catalog,
                             json_output=ctx.json_output)


@_facts_handler()
def _facts_up(ctx: FactsCtx) -> int:
    cmd_mod.do_up(ctx.root, ctx.facts, ctx.env, ctx.catalog, ctx.args.targets,
                  force=ctx.args.force, dry_run=ctx.args.dry_run,
                  timeout=ctx.args.wait_timeout)
    return 0


@_facts_handler(needs_compose_env=True)
def _facts_down(ctx: FactsCtx) -> int:
    cmd_mod.do_down(ctx.root, ctx.facts, ctx.catalog, ctx.args.targets,
                    force=ctx.args.force, compose_env=ctx.compose_env)
    return 0


@_facts_handler(needs_compose_env=True)
def _facts_stop(ctx: FactsCtx) -> int:
    cmd_mod.do_stop(ctx.root, ctx.facts, ctx.catalog, ctx.args.targets,
                    force=ctx.args.force, compose_env=ctx.compose_env)
    return 0


@_facts_handler(needs_compose_env=True)
def _facts_restart(ctx: FactsCtx) -> int:
    cmd_mod.do_restart(ctx.root, ctx.facts, ctx.args.services,
                       recreate=ctx.args.recreate, compose_env=ctx.compose_env,
                       env=ctx.env, catalog=ctx.catalog)
    return 0


@_facts_handler()
def _facts_ps(ctx: FactsCtx) -> int:
    return cmd_mod.print_ps(ctx.facts, ctx.catalog, ctx.env,
                            json_output=ctx.json_output)


@_facts_handler()
def _facts_urls(ctx: FactsCtx) -> int:
    return cmd_mod.print_urls(ctx.facts, ctx.catalog, ctx.env,
                              ctx.args.targets, show_all=ctx.args.all,
                              json_output=ctx.json_output)


@_facts_handler(needs_compose_env=True)
def _facts_pull(ctx: FactsCtx) -> int:
    selected = (cmd_mod.resolve_targets(ctx.facts, ctx.catalog,
                                        ctx.args.targets)[0]
                if ctx.args.targets else sorted(ctx.facts.services))
    compose(ctx.root, ["pull", *selected], profiles=["*"], capture=False,
            check=True, env=ctx.compose_env)
    print(f"已拉取 {len(selected)} 个镜像：{', '.join(selected)}")
    return 0


@_facts_handler()
def _facts_env(ctx: FactsCtx) -> int:
    return cmd_mod.print_env(ctx.facts, ctx.env, json_output=ctx.json_output)


@_facts_handler()
def _facts_versions(ctx: FactsCtx) -> int:
    return cmd_mod.print_versions(ctx.facts, json_output=ctx.json_output)


FACTS_HANDLERS: dict[str, Callable[[FactsCtx], int]] = {
    "doctor": _facts_doctor,
    "up": _facts_up,
    "down": _facts_down,
    "stop": _facts_stop,
    "restart": _facts_restart,
    "ps": _facts_ps,
    "urls": _facts_urls,
    "pull": _facts_pull,
    "env": _facts_env,
    "versions": _facts_versions,
}


def _run_facts_command(root: Path, cmd: str, args: ParsedArgs,
                       env: Env, json_output: bool) -> int:
    handler = FACTS_HANDLERS[cmd]
    try:
        facts, catalog = _load_context(root, env)
    except DevError as exc:
        if cmd == "doctor":
            return _doctor_without_facts(root, json_output, cause=str(exc))
        raise DevError(str(exc)) from None
    compose_env = (cmd_mod.light_compose_env(root, facts.required)
                   if _handler_needs_compose_env(handler) else None)
    return handler(FactsCtx(root=root, args=args, env=env,
                            json_output=json_output, facts=facts,
                            catalog=catalog, compose_env=compose_env))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    root = resolve_root()
    cmd = args.command
    handlers: dict[str, Callable[[Path, ParsedArgs], int]] = {
        "init": lambda r, a: cmd_mod.do_init(
            r, force=a.force, rotate_secrets=a.rotate_secrets),
        "exec": lambda r, a: cmd_mod.run_exec(r, a.service, a.cmd),
        "logs": lambda r, a: cmd_mod.run_logs(
            r, a.service, a.follow, a.tail),
        "clean": lambda r, a: cmd_mod.run_clean(r, a.yes),
        "help": lambda r, a: _cmd_help(parser, a),
        "compose": _cmd_compose,
    }
    try:
        if cmd in handlers:
            return handlers[cmd](root, args)
        if cmd not in FACTS_HANDLERS:
            parser.print_help()
            return 0
        env = Env.load(root)
        return _run_facts_command(root, cmd, args, env, args.json)
    except DevError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
