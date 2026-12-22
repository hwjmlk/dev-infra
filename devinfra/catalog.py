"""展示元数据目录（URI / UI / 互斥组 / allow_latest 的唯一事实源）。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from .errors import DevError


def _as_table(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise DevError(f"catalog.toml 中 {where} 必须是表")
    return cast(dict[str, object], value)


@dataclass(frozen=True)
class UISpec:
    port_var: str
    path: str = "/"


@dataclass(frozen=True)
class ServiceMeta:
    uri: str = ""
    uri_port_var: str = ""
    uri_container_port: int | None = None
    ui: UISpec | None = None


@dataclass(frozen=True)
class Catalog:
    services: dict[str, ServiceMeta] = field(default_factory=dict)
    conflicts: dict[str, list[str]] = field(default_factory=dict)
    allow_latest: frozenset[str] = frozenset()


def load_catalog(root: Path) -> Catalog:
    path = Path(root) / "catalog.toml"
    if not path.is_file():
        raise DevError(f"缺少 {path}（展示元数据唯一事实源）")
    try:
        data = _as_table(cast(object, tomllib.loads(path.read_text(encoding="utf-8"))),
                         "顶层")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DevError(f"catalog.toml 解析失败：{exc}") from None
    services: dict[str, ServiceMeta] = {}
    for name, raw in _as_table(data.get("services") or {}, "services").items():
        if not isinstance(raw, dict):
            raise DevError(f"catalog.toml 中 services.{name} 必须是表")
        raw_table = cast(dict[str, object], raw)
        ui_raw = raw_table.get("ui")
        ui = None
        if isinstance(ui_raw, dict):
            ui_table = cast(dict[str, object], ui_raw)
            port_var = str(ui_table.get("port_var") or "")
            if not port_var:
                raise DevError(f"catalog.toml 中 services.{name}.ui 缺少 port_var")
            ui = UISpec(port_var=port_var, path=str(ui_table.get("path") or "/"))
        uri_port = raw_table.get("uri_container_port")
        if uri_port is None:
            container_port = None
        elif isinstance(uri_port, int):
            container_port = uri_port
        elif isinstance(uri_port, str):
            container_port = int(uri_port)
        else:
            raise DevError(
                f"catalog.toml 中 services.{name}.uri_container_port 必须是整数")
        services[name] = ServiceMeta(
            uri=str(raw_table.get("uri") or ""),
            uri_port_var=str(raw_table.get("uri_port_var") or ""),
            uri_container_port=container_port,
            ui=ui,
        )
    conflicts: dict[str, list[str]] = {}
    conflicts_raw: object = data.get("conflicts") or {}
    if not isinstance(conflicts_raw, dict):
        raise DevError("catalog.toml 中 conflicts 必须是表")
    for group, names in cast(dict[str, object], conflicts_raw).items():
        if (not isinstance(names, list)
                or not all(isinstance(n, str) for n in cast(list[object], names))):
            raise DevError(f"catalog.toml 中 conflicts.{group} 必须是字符串数组")
        conflicts[str(group)] = list(cast(list[str], names))
    allow_section: object = data.get("allow_latest") or {}
    if not isinstance(allow_section, dict):
        raise DevError("catalog.toml 中 allow_latest 必须是表")
    allow_raw: object = cast(dict[str, object], allow_section).get("services") or []
    if (not isinstance(allow_raw, list)
            or not all(isinstance(n, str) for n in cast(list[object], allow_raw))):
        raise DevError("catalog.toml 中 allow_latest.services 必须是字符串数组")
    return Catalog(services=services, conflicts=conflicts,
                   allow_latest=frozenset(cast(list[str], allow_raw)))
