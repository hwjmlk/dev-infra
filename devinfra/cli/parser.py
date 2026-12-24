"""argparse 定义（由 COMMANDS 表驱动，help 单独注册）与输出格式解析。"""

from __future__ import annotations

import argparse
from typing import NoReturn

from .command_spec import add_mutate_flags, add_output_flags
from .table import COMMANDS


class ArgParseError(Exception):
    """argparse 解析失败（未知参数/缺参/非法选项），由 CLI 统一转成 JSON Envelope 或文本错误。"""


class CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ArgParseError(message)


def detect_json_request(argv: list[str]) -> bool:
    """在解析前识别是否请求 JSON 输出，保证 argparse 失败时仍满足 --json 契约。"""
    for idx, token in enumerate(argv):
        if token == "--":
            break
        if token == "--json" or token == "--output=json":
            return True
        if token == "--output" and idx + 1 < len(argv) and argv[idx + 1] == "json":
            return True
    return False


def detect_stream_request(argv: list[str]) -> bool:
    """在解析前识别是否请求 NDJSON 流式输出，保证 argparse 失败时仍输出最终 result 行。"""
    for idx, token in enumerate(argv):
        if token == "--":
            break
        if token == "--stream=jsonl":
            return True
        if token == "--stream" and idx + 1 < len(argv) and argv[idx + 1] == "jsonl":
            return True
    return False


def detect_command(argv: list[str]) -> str:
    skip_value = False
    for token in argv:
        if token == "--":
            break
        if skip_value:
            skip_value = False
            continue
        if token in ("--output",):
            skip_value = True
            continue
        if token.startswith("-"):
            continue
        return token
    return ""


def build_parser() -> argparse.ArgumentParser:
    parser = CliArgumentParser(
        prog="dev",
        description="dev-infra —— 通用 Java 开发中间件栈（Compose 薄封装）",
        epilog="运行时事实源是 compose.yaml；领域清单与密钥/展示策略在 spec.toml；"
        + "踩坑与兼容说明见 docs/pitfalls.md。",
    )
    parser.add_argument(
        "--output",
        choices=("text", "json"),
        default=None,
        help="全局输出格式（子命令同名参数亦可）",
    )
    parser.add_argument("--json", action="store_true", help="等价于 --output json")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    for spec in COMMANDS:
        p = sub.add_parser(spec.name, help=spec.help)
        spec.configure(p)
        if spec.streamable:
            add_mutate_flags(p)
        elif spec.output_flags:
            add_output_flags(p)
    p = sub.add_parser("help", help="显示帮助")
    p.add_argument("topic", nargs="?", help="命令名")
    add_output_flags(p)
    return parser


def output_format(ns: argparse.Namespace) -> str:
    sub_out = getattr(ns, "sub_output", None)
    chosen = sub_out if isinstance(sub_out, str) else getattr(ns, "output", None)
    if chosen in ("text", "json"):
        return str(chosen)
    return "json" if (getattr(ns, "sub_json", False) or getattr(ns, "json", False)) else "text"
