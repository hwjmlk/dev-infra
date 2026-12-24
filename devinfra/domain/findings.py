"""Finding 文案内聚：内置字符串码 -> (标题, 消息, 修复提示)，由 make_finding 构造时一次性填充。

领域规则只调用 make_finding(code, severity, subject=..., context=...)；
未知 code 优雅回退为 (code, subject or code, "")。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import cast

from .models import Finding
from .values import Severity

Formatter = Callable[[Finding, dict[str, object]], tuple[str, str, str]]

FORMATTERS: dict[str, Formatter] = {}


def _fmt(code: str) -> Callable[[Formatter], Formatter]:
    def deco(fn: Formatter) -> Formatter:
        FORMATTERS[code] = fn
        return fn

    return deco


def _str(ctx: dict[str, object], key: str, default: str = "") -> str:
    v = ctx.get(key)
    return v if isinstance(v, str) else default


def _int(ctx: dict[str, object], key: str, default: int = 0) -> int:
    v = ctx.get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) else default


def _bool(ctx: dict[str, object], key: str) -> bool:
    return ctx.get(key) is True


def _list(ctx: dict[str, object], key: str) -> list[object]:
    v = ctx.get(key)
    return list(cast("list[object]", v)) if isinstance(v, list) else []


def _names(ctx: dict[str, object], key: str) -> list[str]:
    return [str(x) for x in _list(ctx, key)]


def _str_dicts(ctx: dict[str, object], key: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in _list(ctx, key):
        if isinstance(item, dict):
            out.append({str(k): str(val) for k, val in cast("dict[object, object]", item).items()})
    return out


def make_finding(
    code: str, severity: Severity, subject: str = "", context: dict[str, object] | None = None
) -> Finding:
    """构造 Finding 并按 code 填充 title/message/fix；未知 code 回退显示 code 本身。"""
    ctx = dict(context or {})
    base = Finding(
        code=code, severity=severity, title=code, message=subject or code, subject=subject
    )
    fn = FORMATTERS.get(code)
    if fn is None:
        return base
    title, message, fix = fn(base, ctx)
    return replace(base, title=title, message=message, fix=fix)


# 触发内置文案注册（finding_messages 仅依赖本模块已定义的注册辅助函数）
from . import finding_messages as _finding_messages  # noqa: E402,F401
