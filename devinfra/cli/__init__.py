"""CLI 入口与命令分发：按 COMMANDS 表分发，统一 JSON Envelope、NDJSON 事件流与语义化退出码。

输出契约：
- `--output json` / `--json`（不带 --stream）：stdout 恒为单个合法 JSON Envelope。
- `--stream jsonl`：stdout 为 NDJSON 流，每行一个合法 JSON 对象：
  中间行 type ∈ {step_started, output_line, step_finished}；
  最后一行恒为 type="result" 的紧凑结果 Envelope（失败亦如此）。
- 退出码：0 成功；1 预检/体检/前置守卫失败；2 用法错误；3 spec 错误；4 daemon 不可用；
  5 Compose 执行失败；6 项目锁冲突；exec/logs/compose 透传真实退出码。
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from ..adapters.compose_cli import SubprocessCompose
from ..adapters.env_store import FileEnvStore
from ..adapters.lock import FileLockPort
from ..adapters.runtime_probe import LocalRuntimeProbe
from ..app.context import AppContext
from ..domain.specs import load_spec
from ..errors import (
    ComposeExecError,
    DevError,
    PreflightError,
    UsageError,
)
from . import render
from .command_spec import IoOptions
from .parser import (
    ArgParseError,
    build_parser,
    detect_command,
    detect_json_request,
    detect_stream_request,
    output_format,
)
from .table import COMMANDS_BY_NAME

ContextFactory = Callable[[Path], AppContext]


def resolve_root(process_env: dict[str, str] | None = None) -> Path:
    env = os.environ if process_env is None else process_env
    raw = env.get("DEV_INFRA_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(__file__).resolve().parent.parent.parent


def build_context(root: Path, process_env: dict[str, str] | None = None) -> AppContext:
    env = dict(os.environ) if process_env is None else dict(process_env)
    spec = load_spec(root / "spec.toml")
    compose = SubprocessCompose(root, spec, process_env=env)
    probe = LocalRuntimeProbe()
    return AppContext(
        root=root,
        spec=spec,
        compose=compose,
        probe=probe,
        env_store=FileEnvStore(root),
        lock=FileLockPort(root),
        process_env=env,
    )


def _envelope_payload(
    ok: bool, command: str, data: object, error: dict[str, object] | None
) -> dict[str, object]:
    return {
        "ok": ok,
        "command": command,
        "data": render.jsonable(data),
        "error": render.jsonable(error) if error is not None else None,
    }


def _print_envelope(
    ok: bool,
    command: str,
    data: object,
    error: dict[str, object] | None,
    *,
    stream_result: bool = False,
) -> None:
    payload = _envelope_payload(ok, command, data, error)
    if stream_result:
        payload = {"type": "result", **payload}
        print(render.to_json_compact(payload), flush=True)
    else:
        print(render.to_json(payload))


def _help_text(parser: argparse.ArgumentParser, topic: str | None) -> str:
    out, err = StringIO(), StringIO()
    if not topic:
        parser.print_help(file=out)
        return out.getvalue()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            _ = parser.parse_args([topic, "--help"])
        except SystemExit as exc:
            if exc.code not in (0, None):
                raise UsageError(f"未知帮助主题：{topic}") from None
        except ArgParseError:
            raise UsageError(f"未知帮助主题：{topic}") from None
    return out.getvalue()


def _handle_error(exc: DevError, fmt: str, command_label: str, stream: str | None = None) -> int:
    is_stream = stream == "jsonl"
    err_obj: dict[str, object] = {"code": exc.code, "message": str(exc)}
    data_obj: object = None
    text_err = f"❌ {exc}"
    if isinstance(exc, PreflightError):
        findings_dicts = [f.to_dict() for f in exc.findings]
        err_obj["findings"] = findings_dicts
        data_obj = {"findings": findings_dicts}
        text_err = f"❌ {exc}：\n" + "\n".join(render.render_finding(f) for f in exc.findings)
    elif isinstance(exc, ComposeExecError) and exc.report is not None:
        rep = exc.report
        steps = render.jsonable(rep.steps)
        diagnosis = render.jsonable(rep.diagnosis)
        err_obj["status"] = rep.status
        err_obj["steps"] = steps
        err_obj["diagnosis"] = diagnosis
        data_obj = {
            "status": rep.status,
            "steps": steps,
            "diagnosis": diagnosis,
            "dry_run": rep.dry_run,
        }
    if is_stream or fmt == "json":
        _print_envelope(False, command_label, data_obj, err_obj, stream_result=is_stream)
    else:
        print(text_err, file=sys.stderr)
    return exc.exit_code


def main(
    argv: list[str] | None = None,
    *,
    process_env: dict[str, str] | None = None,
    ctx_factory: ContextFactory | None = None,
    confirm_fn: Callable[[str], str] | None = None,
) -> int:
    parser = build_parser()
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    try:
        ns = parser.parse_args(raw_argv)
    except ArgParseError as exc:
        command_label = detect_command(raw_argv) or "help"
        if detect_stream_request(raw_argv):
            _print_envelope(
                False,
                command_label,
                None,
                {"code": "usage_error", "message": str(exc)},
                stream_result=True,
            )
        elif detect_json_request(raw_argv):
            _print_envelope(
                False,
                command_label,
                None,
                {"code": "usage_error", "message": str(exc)},
            )
        else:
            print(f"❌ 用法错误：{exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code or 0)

    fmt = output_format(ns)
    raw_stream = getattr(ns, "stream", None)
    stream = raw_stream if isinstance(raw_stream, str) else None
    raw_cmd_name = getattr(ns, "command", None)
    command_label = raw_cmd_name if isinstance(raw_cmd_name, str) and raw_cmd_name else "help"
    try:
        if command_label == "help":
            topic_raw = getattr(ns, "topic", None)
            topic = topic_raw if isinstance(topic_raw, str) else None
            text = _help_text(parser, topic)
            if fmt == "json":
                _print_envelope(True, command_label, {"text": text}, None)
            else:
                print(text, end="")
            return 0

        spec = COMMANDS_BY_NAME.get(command_label)
        if spec is None:
            raise UsageError(f"未知子命令：{command_label}")
        if spec.validate is not None:
            spec.validate(ns)
        if not spec.output_flags and (fmt == "json" or stream is not None):
            raise UsageError(f"{command_label} 直接透传子进程输出，不支持 --output/--json/--stream")

        env = dict(os.environ) if process_env is None else dict(process_env)
        root = resolve_root(env)
        ctx = ctx_factory(root) if ctx_factory is not None else build_context(root, env)
        io = IoOptions(
            fmt=fmt,
            stream=stream,
            tty=sys.stdin.isatty() and sys.stdout.isatty(),
            confirm=confirm_fn,
        )
        res = spec.run(ctx, spec.options(ns), io)
        if res.passthrough:
            if res.text:
                print(res.text, file=sys.stderr)
            return res.exit_code
        ok = res.error is None
        if stream == "jsonl" or fmt == "json":
            _print_envelope(ok, command_label, res.data, res.error, stream_result=stream == "jsonl")
        else:
            print(res.text)
        return res.exit_code
    except DevError as exc:
        return _handle_error(exc, fmt, command_label, stream=stream)
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0
    except OSError as exc:
        return _handle_error(
            DevError(f"系统 IO 错误：{exc}", code="os_error", exit_code=1),
            fmt,
            command_label,
            stream=stream,
        )
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


__all__ = ["build_context", "build_parser", "main", "resolve_root"]
