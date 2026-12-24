"""输出渲染层：text 格式化与 JSON 安全序列化（Secret 恒脱敏）。"""

from __future__ import annotations

import dataclasses
import json
import shlex
import unicodedata
from enum import Enum
from pathlib import Path
from typing import cast

from ..app.lifecycle import PlanResult
from ..app.query import EnvVarRow, PsRow, UrlRow, VersionRow
from ..app.rotation import RotationResult
from ..app.secrets import InitResult
from ..domain.diff import ServiceDrift
from ..domain.models import Finding, format_memory
from ..domain.values import Secret


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def jsonable(value: object) -> object:
    """递归转 JSON 安全类型：Secret 恒输出脱敏串，绝不泄露明文。"""
    if isinstance(value, Secret):
        return str(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Enum):
        return jsonable(cast("object", value.value))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return jsonable(cast("object", dataclasses.asdict(value)))
    if isinstance(value, dict):
        d = cast("dict[object, object]", value)
        return {str(k): jsonable(v) for k, v in d.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        seq = cast("list[object] | tuple[object, ...] | set[object] | frozenset[object]", value)
        return [jsonable(v) for v in seq]
    return value


def to_json(data: object) -> str:
    return json.dumps(jsonable(data), ensure_ascii=False, indent=2)


def to_json_compact(data: object) -> str:
    """单行紧凑 JSON（NDJSON 事件流与结果行共用）。"""
    return json.dumps(jsonable(data), ensure_ascii=False, separators=(",", ":"))


def render_finding(f: Finding) -> str:
    msg_lines = f.message.splitlines() or [""]
    lines = [f"[{f.severity.value}] {f.title}: {msg_lines[0]}"]
    lines.extend(msg_lines[1:])
    if f.fix:
        lines.append(f"       修复：{f.fix}")
    return "\n".join(lines)


def render_findings(findings: list[Finding]) -> str:
    return "\n".join(render_finding(f) for f in findings)


def render_init(res: InitResult) -> str:
    if res.example_written:
        return f"已生成 {res.path}（由 spec.toml 渲染）"
    details: list[str] = []
    if res.kept:
        details.append(f"保留 {len(res.kept)} 项已有密钥")
    if res.generated:
        details.append(f"新增 {len(res.generated)} 项密钥")
    if res.rotated:
        details.append(f"轮换 {len(res.rotated)} 项密钥")
    if res.preserved_count:
        details.append(f"保留 {res.preserved_count} 项非密钥配置")
    out = [
        f"已生成 {res.path}（{res.total_secrets} 项密钥，权限 0600"
        + ("，" + "，".join(details) if details else "")
        + "）"
    ]
    if res.rotated:
        out.append(
            "⚠️  仅重写了 .env 文件中的密钥，未修改运行中数据库内部密码；"
            + "新密钥与已有数据卷密码不一致，需删卷重建（./dev clean）或改回原密码"
        )
        out.append("在线轮换运行中 MySQL 请使用：./dev rotate-secret mysql")
    elif res.kept:
        out.append(
            "提示：已有密钥保持不变；如需轮换请使用 --force --rotate-secrets"
            + "（轮换后需处理数据卷密码不一致）"
        )
    out.append("下一步：./dev up")
    return "\n".join(out)


def plan_summary(name: str, res: PlanResult) -> str:
    if res.dry_run:
        lines = [f"[dry-run] 计划共 {len(res.report.steps)} 条 compose 命令："]
        lines.extend("  $ " + shlex.join(s.argv) for s in res.report.steps)
        if res.auto_fixed_ports:
            lines.append(
                "  说明：实际执行会先自动修正联动端口变量："
                + ", ".join(res.auto_fixed_ports)
            )
        return "\n".join(lines)

    names = list(res.services)
    fix_note = (
        f"（已自动修正联动端口变量：{', '.join(res.auto_fixed_ports)}）"
        if res.auto_fixed_ports
        else ""
    )
    if name == "up":
        lines = [
            f"已启动 {len(names)} 个服务（内存合计 {format_memory(res.memory_bytes)}）："
            + ", ".join(names)
            + fix_note
        ]
        lines.extend(_url_lines(res.endpoints))
        return "\n".join(lines)
    if name == "down":
        if res.services:
            return f"已移除 {len(names)} 个服务容器：{', '.join(names)}"
        return "已停止并移除项目全部容器与网络（数据卷保留）"
    if name == "stop":
        if res.services:
            return f"已停止 {len(names)} 个服务：{', '.join(names)}"
        return "已停止项目全部容器（数据卷保留）"
    if name == "restart":
        if res.plan.recreate:
            return f"已重建并启动 {len(names)} 个服务：{', '.join(names)}" + fix_note
        return f"已重启 {len(names)} 个服务：{', '.join(names)}"
    if name == "pull":
        return f"已拉取 {len(names)} 个镜像：{', '.join(names)}"
    if name == "clean":
        return "已清理全部容器、网络与数据卷"
    return "执行完成"


def _url_lines(rows: tuple[UrlRow, ...] | list[UrlRow]) -> list[str]:
    return [f"  {pad(r.service, 18)} {pad(r.kind, 5)} {r.address}" for r in rows]


def render_urls(rows: list[UrlRow]) -> str:
    if not rows:
        return "（没有运行中的服务；先 ./dev up，或加 --all 查看全部端点）"
    header = f"  {pad('服务', 18)} {pad('类型', 5)} 地址"
    return "\n".join([header, *_url_lines(rows)])


def _sync_label(val: bool | None) -> str:
    return "✓" if val is True else ("✗" if val is False else "—")


def render_ps(rows: list[PsRow]) -> str:
    header = (
        f"  {pad('服务', 18)} {pad('分组', 8)} {pad('状态', 9)} "
        f"{pad('健康', 10)} {pad('同步', 5)} {pad('内存', 5)} 端点"
    )
    lines = [header]
    for r in rows:
        lines.append(
            f"  {pad(r.service, 18)} {pad(r.group, 8)} {pad(r.state, 9)} "
            + f"{pad(r.health, 10)} {pad(_sync_label(r.config_synced), 5)} "
            + f"{pad(r.memory, 5)} {r.endpoint}"
        )
    return "\n".join(lines)


def _short_state(s: str) -> str:
    return {
        "in_sync": "✓",
        "out_of_sync": "✗",
        "unknown": "?",
        "absent": "—",
        "not_checked": "-",
        "unhealthy": "UNHEALTHY",
        "none": "-",
    }.get(s, s)


def render_diff(rows: list[ServiceDrift]) -> str:
    if not rows:
        return "（无匹配服务）"
    lines: list[str] = []
    header = f"  {pad('服务', 20)} {pad('状态', 12)} {pad('配置', 4)} {pad('镜像', 7)} {pad('健康', 10)} 原因"
    lines.append(header)
    for r in rows:
        lines.append(
            f"  {pad(r.service, 20)} {pad(r.state, 12)} {pad(_short_state(r.config_state), 4)} "
            + f"{pad(_short_state(r.image_state), 7)} {pad(_short_state(r.health_state), 10)} "
            + f"{', '.join(r.reasons) or '—'}"
        )
        if r.desired_ports != r.actual_ports and r.actual_ports:
            lines.append(
                f"       期望端口：{', '.join(r.desired_ports) or '无'}  实际端口：{', '.join(r.actual_ports) or '无'}"
            )
    drifted = sum(1 for r in rows if r.state == "out_of_sync")
    unknown = sum(1 for r in rows if r.state == "unknown")
    absent = sum(1 for r in rows if r.state == "absent")
    lines.append(f"共 {len(rows)} 个服务：漂移 {drifted}，不确定 {unknown}，未创建 {absent}")
    return "\n".join(lines)


def render_rotation(res: RotationResult) -> str:
    if res.dry_run:
        lines = [f"[dry-run] rotate-secret {res.service} 计划步骤："]
        lines.extend(f"  {i + 1}. {s}" for i, s in enumerate(res.steps))
        lines.append(f"  说明：{res.note}")
        return "\n".join(lines)
    return "\n".join(
        [
            f"✓ 已在线轮换 {res.service} 凭据（{res.var}）：",
            *("  - " + s for s in res.steps),
            f"  结论：{res.note}",
        ]
    )


def render_versions(rows: list[VersionRow]) -> str:
    header = f"  {pad('服务', 18)} {pad('镜像', 62)} {pad('内存', 5)} 分组"
    lines = [header]
    for r in rows:
        lines.append(
            f"  {pad(r.service, 18)} {pad(r.image, 62)} " + f"{pad(r.memory, 5)} {r.group}"
        )
    return "\n".join(lines)


def render_env(rows: list[EnvVarRow]) -> str:
    header = f"  {pad('变量', 30)} {pad('类型', 10)} {pad('默认', 26)} {pad('当前', 26)} 来源"
    lines = [header]
    for r in rows:
        lines.append(
            f"  {pad(r.name, 30)} {pad(r.type, 10)} {pad(r.default, 26)} "
            + f"{pad(r.current, 26)} {r.source}"
        )
    return "\n".join(lines)
