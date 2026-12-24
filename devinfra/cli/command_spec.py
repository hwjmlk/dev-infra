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
from .render import to_json_compact

ConfirmFn = Callable[[str], str]


@dataclass(frozen=True)
class IoOptions:
    fmt: str
    stream: str | None = None
    tty: bool = True
    confirm: ConfirmFn | None = None


@dataclass(frozen=True)
class CommandResult:
    data: object = None
    text: str = ""
    error: dict[str, object] | None = None
    exit_code: int = 0
    passthrough: bool = False


ParseFn = Callable[[argparse.Namespace], object]
RunFn = Callable[[AppContext, object, IoOptions], CommandResult]
ValidateFn = Callable[[argparse.Namespace], None]
ConfigureFn = Callable[[argparse.ArgumentParser], None]


@dataclass(frozen=True)
class CommandSpec:
    name: str
    help: str
    configure: ConfigureFn
    run: RunFn
    validate: ValidateFn | None = None
    output_flags: bool = True
    streamable: bool = False
    parse: ParseFn | None = None

    def options(self, ns: argparse.Namespace) -> object:
        return self.parse(ns) if self.parse is not None else ns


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


def add_mutate_flags(p: argparse.ArgumentParser) -> None:
    add_output_flags(p)
    p.add_argument(
        "--stream",
        choices=("jsonl",),
        default=None,
        help="以 NDJSON 流式输出执行事件（每行一个 JSON，最后一行为 type=result 结果 Envelope）",
    )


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


def _emit_event_jsonl(ev: ExecutionEvent) -> None:
    if isinstance(ev, StepStarted):
        payload: dict[str, object] = {
            "type": "step_started",
            "index": ev.index,
            "total": ev.total,
            "action": ev.action,
            "argv": list(ev.argv),
        }
    elif isinstance(ev, OutputLine):
        payload = {
            "type": "output_line",
            "index": ev.index,
            "stream": ev.stream,
            "line": ev.line,
        }
    else:
        payload = {
            "type": "step_finished",
            "index": ev.index,
            "action": ev.action,
            "returncode": ev.returncode,
            "status": ev.status,
            "duration_ms": ev.duration_ms,
        }
    print(to_json_compact(payload), flush=True)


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
    if dry_run:
        return None
    if io.stream == "jsonl":
        return _emit_event_jsonl
    if io.fmt != "json":
        return _make_text_event_handler()
    return None
