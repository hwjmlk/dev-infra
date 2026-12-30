"""命令行入口：原生 argparse 定义子命令；生命周期操作直接透传给 Docker Compose。

退出码约定：
  0  成功（doctor 仅 WARN 无 FAIL 也算成功）
  1  预检阻断、配置错误或操作失败
  2  参数用法错误（argparse 原生错误亦为 2）
  其它  logs / exec / compose 透传子进程的退出码
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from . import docker, preflight
from .docker import DevError, UsageError
from .envfile import Spec, compose_var_defaults, init_env, load_spec, write_example


def _compose_services() -> dict[str, Any]:
    """插值后的 compose 服务表；不读 raw 配置（仅 preflight 内部按需读取）。"""
    return docker.compose_config()["services"]


def _known_secret_values() -> list[str]:
    """收集 .env 与进程环境中的密钥明文，供 CLI 输出边界统一脱敏。"""
    try:
        names = load_spec().secret_names
    except DevError:
        return []
    dotenv = preflight.dotenv_values()
    out: list[str] = []
    for name in names:
        for val in (os.environ.get(name, ""), dotenv.get(name, "")):
            if val and val not in out:
                out.append(val)
    return out


def _print_issues(issues: list[preflight.Issue]) -> tuple[int, int]:
    if issues:
        secrets = _known_secret_values()
        safe = [
            preflight.Issue(
                i.level, docker.redact(i.message, secrets), docker.redact(i.fix, secrets)
            )
            for i in issues
        ]
        print(preflight.format_issues(safe), file=sys.stderr)
    fails = sum(1 for i in issues if i.level == "FAIL")
    warns = len(issues) - fails
    return fails, warns


def _guard_running_deps(targets: list[str], cfg: dict[str, Any], force: bool, verb: str) -> None:
    if force:
        return
    running = {
        s
        for s, info in docker.project_containers().items()
        if info["state"] in preflight.ACTIVE_STATES
    }
    dependents = preflight.reverse_dependents(targets, cfg, running)
    if dependents:
        raise DevError(
            f"以下运行中的服务依赖将被{verb}的服务：{', '.join(dependents)}\n"
            f"先停止它们，或加 --force 强制{verb}"
        )


def _do_up(
    spec: Spec, targets: list[str], *, force: bool, recreate: bool, dry_run: bool, wait_timeout: int
) -> int:
    if wait_timeout <= 0:
        raise UsageError("--wait-timeout 必须是正整数")
    cfg = _compose_services()
    svcs = preflight.expand_targets(targets, cfg)
    scope = preflight.dep_closure(svcs, cfg)
    fails, _ = _print_issues(preflight.run_checks(spec, targets=scope, strict=True, force=force))
    if fails:
        print(f"❌ 预检未通过（{fails} 项阻断），未执行任何变更。", file=sys.stderr)
        return 1

    argv = docker.compose_base(["*"]) + [
        "up",
        "-d",
        "--wait",
        "--wait-timeout",
        str(wait_timeout),
    ]
    if recreate:
        argv.append("--force-recreate")
    argv += svcs

    if dry_run:
        print("预检通过。将执行以下命令（--dry-run 未实际执行）：")
        print("  " + " ".join(argv))
        return 0

    print(f"启动：{', '.join(svcs)}", file=sys.stderr)
    return docker.passthrough(argv)


# ==================== 子命令实现 ====================


def _cmd_init(ns: argparse.Namespace) -> int:
    if ns.example and (ns.force or ns.rotate):
        raise UsageError("--example 不能与 --force 或 --rotate 同时使用")
    spec = load_spec()
    if ns.example:
        path = write_example(spec)
        print(f"已生成 {path.name}")
        return 0
    generated, kept, rotated = init_env(spec, force=ns.force, rotate=ns.rotate)
    parts: list[str] = []
    if generated:
        parts.append(f"新生成 {len(generated)} 项")
    if kept:
        parts.append(f"保留已有 {len(kept)} 项")
    if rotated:
        parts.append(f"重新生成 {len(rotated)} 项")
    print(f".env 已更新（权限 0600）：{'，'.join(parts)}")
    if ns.rotate:
        print(
            "注意：--rotate 只改写了 .env 文件，不会修改正在运行的数据库内部密码；"
            "若需让新密码生效，请重建对应数据卷后重新 up。",
            file=sys.stderr,
        )
    return 0


def _cmd_up(ns: argparse.Namespace) -> int:
    return _do_up(
        load_spec(),
        ns.targets,
        force=ns.force,
        recreate=ns.recreate,
        dry_run=ns.dry_run,
        wait_timeout=ns.wait_timeout,
    )


def _cmd_down(ns: argparse.Namespace) -> int:
    if not ns.targets:
        return docker.passthrough(docker.compose_base(["*"]) + ["down", "--remove-orphans"])
    cfg = _compose_services()
    svcs = preflight.expand_targets(ns.targets, cfg)
    _guard_running_deps(svcs, cfg, ns.force, "移除")
    rc = docker.passthrough(docker.compose_base(["*"]) + ["stop"] + svcs)
    if rc != 0:
        return rc
    return docker.passthrough(docker.compose_base(["*"]) + ["rm", "-f"] + svcs)


def _cmd_stop(ns: argparse.Namespace) -> int:
    if not ns.targets:
        return docker.passthrough(docker.compose_base(["*"]) + ["stop"])
    cfg = _compose_services()
    svcs = preflight.expand_targets(ns.targets, cfg)
    _guard_running_deps(svcs, cfg, ns.force, "停止")
    return docker.passthrough(docker.compose_base(["*"]) + ["stop"] + svcs)


def _cmd_restart(ns: argparse.Namespace) -> int:
    if ns.force and not ns.recreate:
        raise UsageError("--force 仅配合 --recreate 使用（普通 restart 不改变容器与端口）")
    if ns.recreate:
        return _do_up(
            load_spec(),
            ns.targets,
            force=ns.force,
            recreate=True,
            dry_run=False,
            wait_timeout=ns.wait_timeout,
        )
    cfg = _compose_services()
    if ns.targets:
        svcs = preflight.expand_targets(ns.targets, cfg)
    else:
        # 不带目标只重启当前活跃（运行中/重启中/已暂停）的服务，避免把已停掉的服务拉起
        svcs = sorted(
            s
            for s, info in docker.project_containers().items()
            if info["state"] in preflight.ACTIVE_STATES and s in cfg
        )
        if not svcs:
            print("当前没有运行中的服务可重启。")
            return 0
    return docker.passthrough(docker.compose_base(["*"]) + ["restart"] + svcs)


def _cmd_pull(ns: argparse.Namespace) -> int:
    argv = docker.compose_base(["*"]) + ["pull"]
    if ns.targets:
        cfg = _compose_services()
        argv += preflight.expand_targets(ns.targets, cfg)
    return docker.passthrough(argv)


def _cmd_ps(ns: argparse.Namespace) -> int:
    argv = docker.compose_base(["*"]) + ["ps"]
    if ns.all:
        argv.append("-a")
    return docker.passthrough(argv)


def _single_service(name: str) -> dict[str, Any]:
    cfg = _compose_services()
    if name not in cfg:
        raise UsageError(f"未知服务：{name}（可用：{', '.join(sorted(cfg))}）")
    return cfg[name]


def _cmd_logs(ns: argparse.Namespace) -> int:
    _single_service(ns.service)
    argv = docker.compose_base(["*"]) + ["logs"]
    if ns.follow:
        argv.append("-f")
    if ns.tail is not None:
        if ns.tail < 0:
            raise UsageError("--tail 不能为负数")
        argv += ["--tail", str(ns.tail)]
    argv.append(ns.service)
    return docker.passthrough(argv)


def _cmd_exec(ns: argparse.Namespace) -> int:
    _single_service(ns.service)
    cmd = list(ns.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise UsageError("用法：./dev exec <服务> -- <命令...>")
    argv = docker.compose_base(["*"]) + ["exec"]
    if not sys.stdin.isatty():
        argv.append("-T")  # 非交互管道环境避免报 "input device is not a TTY"
    argv += [ns.service] + cmd
    return docker.passthrough(argv)


def _cmd_doctor(ns: argparse.Namespace) -> int:
    issues = preflight.run_checks(load_spec(), strict=False, force=False)
    fails, warns = _print_issues(issues)
    if not issues:
        print("✅ 体检通过，未发现问题。")
    else:
        print(f"体检完成：{fails} 项阻断（FAIL）、{warns} 项提醒（WARN）。")
    return 1 if fails else 0


def _cmd_env(ns: argparse.Namespace) -> int:
    spec = load_spec()
    values = docker.compose_env()
    defaults = compose_var_defaults()
    keys = set(defaults) | set(preflight.dotenv_values())
    keys.discard("COMPOSE_PROJECT_NAME")
    secret_values = [values.get(k, "") for k in spec.secret_names]
    for k in sorted(keys):
        val = values.get(k) or defaults.get(k, "")
        if k in spec.secrets:
            disp = "********" if val else '""（未设置）'
        else:
            disp = val.replace("\n", "\\n") if val != "" else '""'
        line = docker.redact(f"{k}={disp}", secret_values)
        print(line)
    return 0


def _cmd_clean(ns: argparse.Namespace) -> int:
    if not ns.yes:
        if not sys.stdin.isatty():
            raise DevError("clean 会删除全部容器与数据卷（不可逆），非交互环境请显式加 --yes")
        try:
            ans = input("确认删除本项目全部容器与数据卷？此操作不可逆，输入 yes 继续：")
        except EOFError:
            ans = ""
        if ans.strip() != "yes":
            print("已取消。")
            return 1
    print("说明：仅删除容器与数据卷，保留 .env 密钥文件。", file=sys.stderr)
    return docker.passthrough(docker.compose_base(["*"]) + ["down", "-v", "--remove-orphans"])


# docker compose 全局参数中可改变项目或编排文件归属的选项；透传时一律禁止覆盖。
_COMPOSE_OVERRIDE_LONG = ("--project-name", "--project-directory", "--file")


def _has_compose_override(args: list[str]) -> bool:
    for token in args:
        if token in ("-p", "-f") or token in _COMPOSE_OVERRIDE_LONG:
            return True
        if any(token.startswith(f"{name}=") for name in _COMPOSE_OVERRIDE_LONG):
            return True
        # -pfoo / -ffoo 连写形式（排除 -- 开头的长选项）
        if not token.startswith("--") and token.startswith(("-p", "-f")):
            return True
    return False


def _cmd_compose(ns: argparse.Namespace) -> int:
    args = list(ns.args)
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        raise UsageError("用法：./dev compose -- <docker compose 参数...>")
    if _has_compose_override(args):
        raise UsageError(
            "./dev compose 固定本项目名与 compose.yaml，禁止传入 -p/--project-name、"
            "-f/--file、--project-directory 覆盖参数；跨项目操作请直接使用 docker compose"
        )
    # 不注入 profile、不设超时，原样透传（如 build / config --services / events）；
    # 显式 -p 固定项目名并剥离环境 COMPOSE_PROJECT_NAME，避免 down -v 误伤其它项目
    return docker.passthrough(["docker", "compose", "-p", docker.project_name()] + args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="./dev",
        description="macOS 本机 Docker 中间件栈工具（compose.yaml 为唯一编排事实源）。",
        epilog="提示：./dev help <子命令> 等价于 ./dev <子命令> --help。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="生成 .env 强随机密钥，或更新 .env.example 模板")
    p.add_argument(
        "--force", action="store_true", help="保留已有密钥，补齐缺失项；配合 --rotate 重写全部密钥"
    )
    p.add_argument(
        "--rotate", action="store_true", help="重新生成 .env 中的密钥（不改运行中数据库密码）"
    )
    p.add_argument("--example", action="store_true", help="只重新生成 .env.example 模板")
    p.set_defaults(func=_cmd_init)

    p = sub.add_parser("up", help="预检并启动服务或分组（默认 core）")
    p.add_argument(
        "targets", nargs="*", metavar="目标", help="服务名或分组名（如 mysql、kafka、mq、core）"
    )
    p.add_argument(
        "--force", action="store_true", help="跳过端口与内存预算检查（密钥/host 检查仍执行）"
    )
    p.add_argument("--recreate", action="store_true", help="强制重建容器")
    p.add_argument(
        "--dry-run", action="store_true", help="只跑预检并打印将执行的 compose 命令，不做变更"
    )
    p.add_argument(
        "--wait-timeout", type=int, default=300, help="等待容器健康检查超时秒数（默认 300）"
    )
    p.set_defaults(func=_cmd_up)

    p = sub.add_parser("down", help="移除容器（保留数据卷与 .env）；不带目标时移除整个项目")
    p.add_argument("targets", nargs="*", metavar="目标", help="服务名或分组名；不带则整个项目 down")
    p.add_argument("--force", action="store_true", help="忽略反向依赖保护强制移除")
    p.set_defaults(func=_cmd_down)

    p = sub.add_parser("stop", help="停止容器但不删除；不带目标时停止全部服务")
    p.add_argument("targets", nargs="*", metavar="目标", help="服务名或分组名")
    p.add_argument("--force", action="store_true", help="忽略反向依赖保护强制停止")
    p.set_defaults(func=_cmd_stop)

    p = sub.add_parser(
        "restart", help="重启服务（无目标只重启运行中服务；--recreate 走完整预检与重建）"
    )
    p.add_argument(
        "targets", nargs="*", metavar="目标", help="服务名或分组名（默认当前运行中的服务）"
    )
    p.add_argument("--recreate", action="store_true", help="按 up --force-recreate 流程预检并重建")
    p.add_argument("--force", action="store_true", help="配合 --recreate 跳过端口与内存检查")
    p.add_argument("--wait-timeout", type=int, default=300, help="--recreate 时的健康检查超时秒数")
    p.set_defaults(func=_cmd_restart)

    p = sub.add_parser("pull", help="拉取镜像（默认全部服务）")
    p.add_argument("targets", nargs="*", metavar="目标", help="服务名或分组名")
    p.set_defaults(func=_cmd_pull)

    p = sub.add_parser("ps", help="查看容器状态与端口映射（透传 docker compose ps）")
    p.add_argument("-a", "--all", action="store_true", help="包含已停止的容器")
    p.set_defaults(func=_cmd_ps)

    p = sub.add_parser("logs", help="查看服务日志（直接流式透传，支持 -f）")
    p.add_argument("service", metavar="服务", help="服务名")
    p.add_argument("-f", "--follow", action="store_true", help="持续跟随日志")
    p.add_argument("--tail", type=int, default=None, help="只显示末尾 N 行")
    p.set_defaults(func=_cmd_logs)

    p = sub.add_parser("exec", help="在容器内执行命令（示例：./dev exec redis -- redis-cli ping）")
    p.add_argument("service", metavar="服务", help="服务名")
    p.add_argument("command", nargs=argparse.REMAINDER, help="要执行的命令（建议放在 -- 之后）")
    p.set_defaults(func=_cmd_exec)

    p = sub.add_parser("doctor", help="全量体检：密钥、端口、内存、互斥、匿名卷、MySQL 凭据一致性")
    p.set_defaults(func=_cmd_doctor)

    p = sub.add_parser("env", help="查看有效变量值（密钥自动脱敏）")
    p.set_defaults(func=_cmd_env)

    p = sub.add_parser("clean", help="删除全部容器、网络与数据卷（保留 .env，需 --yes 或交互确认）")
    p.add_argument("--yes", action="store_true", help="跳过交互确认（脚本中使用）")
    p.set_defaults(func=_cmd_clean)

    p = sub.add_parser(
        "compose",
        help="透传 docker compose 命令（固定项目名与 compose.yaml、禁传 -p/-f 覆盖项、不设超时）",
    )
    p.add_argument("args", nargs=argparse.REMAINDER, help="docker compose 参数（放在 -- 之后）")
    p.set_defaults(func=_cmd_compose)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "help":
        args = (args[1:] + ["--help"]) if len(args) > 1 else ["--help"]
    parser = build_parser()
    ns = parser.parse_args(args)
    try:
        return int(ns.func(ns))
    except UsageError as exc:
        print(f"❌ {docker.redact(str(exc), _known_secret_values())}", file=sys.stderr)
        return 2
    except DevError as exc:
        print(f"❌ {docker.redact(str(exc), _known_secret_values())}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
