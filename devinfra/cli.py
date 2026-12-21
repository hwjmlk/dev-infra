"""Command-line entry point for dev-infra."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .catalog import Catalog, load_catalog
from .checks import CheckResult, check_runtime
from .docker_cli import compose, compose_services, placeholder_env
from .envfile import Env
from .errors import DevError
from .facts import Facts, load_facts, load_required

# Command implementations live in commands.py; import the ones used below.
from . import commands as cmd_mod


def resolve_root() -> Path:
    raw = os.environ.get("DEV_INFRA_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def _load_context(root: Path, env: Env) -> tuple[Facts, Catalog]:
    catalog = load_catalog(root)
    try:
        facts = load_facts(root)
    except DevError:
        # Missing/blank required secrets make `compose config` fail. Retry with
        # placeholder values so read-only commands and env checks still work.
        facts = load_facts(root, extra_env=placeholder_env(root))
    return facts, catalog


def _needs_placeholder(root: Path, env: Env,
                       required: dict[str, str] | None = None) -> bool:
    names = load_required(root) if required is None else required
    return any(not env.get(name) for name in names)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dev",
        description="dev-infra —— 通用 Java 开发中间件栈（Compose 薄封装）",
        epilog="运行时事实源是 compose.yaml；展示元数据在 catalog.toml；"
               "长文踩坑见 docs/pitfalls.md。")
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


def _strip_dash(args: list[str]) -> list[str]:
    return args[1:] if args and args[0] == "--" else args


def _light_env(root: Path) -> tuple[Env, dict[str, str] | None]:
    env = Env.load(root)
    return env, (placeholder_env(root) if _needs_placeholder(root, env) else None)


def _run_exec(root: Path, service: str, raw_cmd: list[str]) -> int:
    command = _strip_dash(raw_cmd)
    if not command:
        raise DevError("用法：./dev exec <服务> -- <命令...>")
    env, compose_env = _light_env(root)
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    proc = compose(root, ["exec", "-it" if tty else "-T", service, *command],
                   profiles=["*"], capture=False, check=False, env=compose_env)
    if proc.returncode == 0:
        return 0
    known = compose_services(root, env=compose_env)
    if known and service not in known:
        raise DevError(f"未知服务：{service}；可用：{', '.join(sorted(known))}")
    print(f"提示：{service} 可能未运行，或容器内命令退出码为 {proc.returncode}"
          f"（先 ./dev ps 检查）", file=sys.stderr)
    return proc.returncode


def _run_logs(root: Path, service: str, follow: bool, tail: int | None) -> int:
    log_args = ["logs"]
    if follow:
        log_args.append("-f")
    if tail is not None:
        if tail < 0:
            raise DevError("--tail 不能为负数")
        log_args += ["--tail", str(tail)]
    log_args.append(service)
    _, compose_env = _light_env(root)
    proc = compose(root, log_args, profiles=["*"], capture=False, check=False,
                   env=compose_env)
    if proc.returncode == 0:
        return 0
    known = compose_services(root, env=compose_env)
    if known and service not in known:
        raise DevError(f"未知服务：{service}；可用：{', '.join(sorted(known))}")
    print(f"提示：{service} 可能未运行（先 ./dev ps 检查）", file=sys.stderr)
    return proc.returncode


def _run_clean(root: Path, yes: bool) -> int:
    if not yes:
        print("⚠️  这会删除项目全部容器、网络与命名卷（MySQL/ES/Kafka 等数据不可逆）！")
        try:
            ans = input("确认继续？输入 yes: ")
        except EOFError:
            ans = ""
        if ans.strip() != "yes":
            print("已取消")
            return 1
    env = Env.load(root)
    compose_env = placeholder_env(root) if _needs_placeholder(root, env) else None
    compose(root, ["down", "-v", "--remove-orphans"], profiles=["*"],
            capture=False, check=True, env=compose_env)
    print("已清理全部容器、网络与数据卷")
    return 0


def _doctor_without_facts(root: Path, env: Env, json_output: bool) -> int:
    results = check_runtime()
    results.append(CheckResult(
        "compose 配置", "FAIL",
        "无法读取 compose 配置（Docker CLI 不可用或 compose.yaml/catalog 有误）",
        "确认 docker 命令可用且 compose.yaml、catalog.toml 合法"))
    if json_output:
        print(json.dumps([
            {"name": r.name, "status": r.status, "message": r.message,
             "fix": r.fix} for r in results
        ], ensure_ascii=False, indent=2))
        return 1
    return 0 if cmd_mod._print_results(results) else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    root = resolve_root()
    cmd = args.command
    try:
        if cmd == "help":
            if not args.topic:
                parser.print_help()
                return 0
            try:
                parser.parse_args([args.topic, "--help"])
            except SystemExit as exc:
                return int(exc.code or 0)
            return 0
        if cmd == "init":
            return cmd_mod.do_init(root, force=args.force,
                                   rotate_secrets=args.rotate_secrets)
        if cmd == "exec":
            return _run_exec(root, args.service, args.cmd)
        if cmd == "logs":
            return _run_logs(root, args.service, args.follow, args.tail)
        if cmd == "clean":
            return _run_clean(root, args.yes)

        env = Env.load(root)
        json_output = bool(getattr(args, "json", False))

        if cmd == "compose":
            passthrough = _strip_dash(args.args)
            if not passthrough:
                raise DevError("用法：./dev compose -- <docker compose 参数...>")
            compose_env = placeholder_env(root) if _needs_placeholder(root, env) else None
            return compose(root, passthrough, profiles=None, capture=False,
                           check=False, progress=False, env=compose_env).returncode

        try:
            facts, catalog = _load_context(root, env)
        except DevError as exc:
            if cmd == "doctor":
                return _doctor_without_facts(root, env, json_output)
            raise DevError(str(exc)) from None

        if cmd == "doctor":
            return cmd_mod.do_doctor(root, facts, env, catalog,
                                     json_output=json_output)
        if cmd == "up":
            cmd_mod.do_up(root, facts, env, catalog, args.targets,
                          force=args.force, dry_run=args.dry_run,
                          timeout=args.wait_timeout)
            return 0
        compose_env = (placeholder_env(root, facts.required)
                       if _needs_placeholder(root, env, facts.required) else None)
        if cmd == "down":
            cmd_mod.do_down(root, facts, catalog, args.targets,
                            force=args.force, compose_env=compose_env)
            return 0
        if cmd == "stop":
            cmd_mod.do_stop(root, facts, catalog, args.targets,
                            force=args.force, compose_env=compose_env)
            return 0
        if cmd == "restart":
            cmd_mod.do_restart(root, facts, args.services,
                               recreate=args.recreate, compose_env=compose_env)
            return 0
        if cmd == "ps":
            return cmd_mod.print_ps(facts, catalog, env, json_output=json_output)
        if cmd == "urls":
            return cmd_mod.print_urls(facts, catalog, env, args.targets,
                                      show_all=args.all, json_output=json_output)
        if cmd == "pull":
            selected = (cmd_mod.resolve_targets(facts, catalog, args.targets)[0]
                        if args.targets else sorted(facts.services))
            compose(root, ["pull", *selected], profiles=["*"], capture=False,
                    check=True, env=compose_env)
            print(f"已拉取 {len(selected)} 个镜像：{', '.join(selected)}")
            return 0
        if cmd == "env":
            return cmd_mod.print_env(facts, env, json_output=json_output)
        if cmd == "versions":
            return cmd_mod.print_versions(facts, json_output=json_output)
        parser.print_help()
        return 0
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
