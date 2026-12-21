"""Display metadata catalog (single source of truth for URI/UI/conflicts)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import DevError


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
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DevError(f"catalog.toml 解析失败：{exc}") from None
    services: dict[str, ServiceMeta] = {}
    for name, raw in (data.get("services") or {}).items():
        if not isinstance(raw, dict):
            raise DevError(f"catalog.toml 中 services.{name} 必须是表")
        ui_raw = raw.get("ui")
        ui = None
        if isinstance(ui_raw, dict):
            port_var = str(ui_raw.get("port_var") or "")
            if not port_var:
                raise DevError(f"catalog.toml 中 services.{name}.ui 缺少 port_var")
            ui = UISpec(port_var=port_var, path=str(ui_raw.get("path") or "/"))
        uri_port = raw.get("uri_container_port")
        services[name] = ServiceMeta(
            uri=str(raw.get("uri") or ""),
            uri_port_var=str(raw.get("uri_port_var") or ""),
            uri_container_port=int(uri_port) if uri_port is not None else None,
            ui=ui,
        )
    conflicts: dict[str, list[str]] = {}
    for group, names in (data.get("conflicts") or {}).items():
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise DevError(f"catalog.toml 中 conflicts.{group} 必须是字符串数组")
        conflicts[str(group)] = list(names)
    allow_raw = (data.get("allow_latest") or {}).get("services") or []
    if not isinstance(allow_raw, list) or not all(isinstance(n, str) for n in allow_raw):
        raise DevError("catalog.toml 中 allow_latest.services 必须是字符串数组")
    return Catalog(services=services, conflicts=conflicts,
                   allow_latest=frozenset(allow_raw))
