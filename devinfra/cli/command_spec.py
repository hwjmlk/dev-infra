"""命令表契约：CommandSpec / CommandResult / IoOptions、公共参数与流式事件适配。"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from ..app.context import AppContext
from ..app.lifecycle import EventCallback
from ..domain.planner import ExecutionEvent, OutputLine, StepStarted

ConfirmFn = Callable[[str], str]


@dataclass(frozen=True)
class IoOptions:
    fmt: str
    tty: bool = True
    confirm: ConfirmFn | None = None


@dataclass(frozen=True)
class CommandResult:
    data: object = None
    text: str = ""
    error: dict[str, object] | None = None
    exit_code: int = 0
    passthrough: bool = False


RunFn = Callable[[AppContext, argparse.Namespace, IoOptions], CommandResult]
ValidateFn = Callable[[argparse.Namespace], None]
ConfigureFn = Callable[[argparse.ArgumentParser], None]


@dataclass(frozen=True)
class CommandSpec:
    name: str
    help: str
    configure: ConfigureFn | None
    run: RunFn
    validate: ValidateFn | None = None
    passthrough: bool = False


# ==================== 公共参数辅助 ====================


def add_output_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--output",
        dest="sub_output",
        choices=("text", "json"),
        default=None,
        help="输出格式：text 或 json（成功与失败统一 Envelope）",
    )
    p.add_argument("--json", dest="sub_json", action="store_true", help="等价于 --output json")


def arg_bool(ns: argparse.Namespace, key: str) -> bool:
    return getattr(ns, key, False) is True


def arg_str(ns: argparse.Namespace, key: str) -> str:
    v = getattr(ns, key, "")
    return v if isinstance(v, str) else ""


def arg_int(ns: argparse.Namespace, key: str, default: int) -> int:
    v = getattr(ns, key, None)
    return v if isinstance(v, int) and not isinstance(v, bool) else default


def arg_int_opt(ns: argparse.Namespace, key: str) -> int | None:
    v = getattr(ns, key, None)
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def arg_strs(ns: argparse.Namespace, key: str) -> tuple[str, ...]:
    v = getattr(ns, key, None)
    if not isinstance(v, list):
        return ()
    return tuple(x for x in cast(list[object], v) if isinstance(x, str))


def strip_sep(values: tuple[str, ...]) -> tuple[str, ...]:
    return values[1:] if values and values[0] == "--" else values


# ==================== 流式事件输出 ====================


def _make_text_event_handler() -> EventCallback:
    """文本模式实时进度写到 stderr：stdout 保持最终结果文本干净可重定向。"""

    def handle(ev: ExecutionEvent) -> None:
        if isinstance(ev, StepStarted):
            print(f"[步骤 {ev.index + 1}/{ev.total}] {ev.action} ...", file=sys.stderr, flush=True)
        elif isinstance(ev, OutputLine):
            print(ev.line, file=sys.stderr, flush=True)
        else:
            print(
                f"  -> {ev.status}（rc={ev.returncode}, {ev.duration_ms} ms）",
                file=sys.stderr,
                flush=True,
            )

    return handle


def make_on_event(io: IoOptions, dry_run: bool) -> EventCallback | None:
    if dry_run or io.fmt == "json":
        return None
    return _make_text_event_handler()
