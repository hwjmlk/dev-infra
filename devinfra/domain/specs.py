"""领域清单（spec.toml）的数据结构与严格解码。

纯函数/纯数据模块：不调用 subprocess、不读取 os.environ、不打印。
任何字段类型错误或未知键都会抛出带完整 TOML 路径的 SpecSchemaError，
绝不静默回退为默认值。
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from ..errors import SpecSchemaError
from .values import VarKind

ENDPOINT_KINDS = frozenset({"uri", "ui", "tcp"})

_TOP_KEYS = frozenset({"vars", "slots", "allow_latest", "services"})
_VAR_KEYS = frozenset(
    {
        "kind",
        "desc",
        "default",
        "generator",
        "min_length",
        "url_safe",
        "base64_min_bytes",
        "example",
    }
)
_SLOT_KEYS = frozenset({"members", "label"})
_SERVICE_KEYS = frozenset({"required_secrets", "endpoints", "port_offsets", "credential_var"})
_EP_KEYS = frozenset({"kind", "scheme", "container_port", "path"})
_OFFSET_KEYS = frozenset({"base", "target", "label"})


@dataclass(frozen=True)
class VarSpec:
    name: str
    kind: VarKind
    desc: str = ""
    default: str = ""
    generator: str = ""
    min_length: int = 12
    url_safe: bool = False
    base64_min_bytes: int = 0
    example: str = ""

    @property
    def is_secret(self) -> bool:
        return self.kind is VarKind.SECRET

    @property
    def example_value(self) -> str:
        return self.example or f"change-me-{self.name.lower().replace('_', '-')}"


@dataclass(frozen=True)
class SlotSpec:
    name: str
    members: tuple[str, ...]
    label: str = ""


@dataclass(frozen=True)
class EndpointSpec:
    kind: str  # uri / ui / tcp
    container_port: int
    scheme: str = ""
    path: str = ""


@dataclass(frozen=True)
class PortOffsetSpec:
    base: int
    target: int
    label: str = "端口偏移"

    @property
    def offset(self) -> int:
        return self.target - self.base


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    required_secrets: tuple[str, ...] = ()
    endpoints: tuple[EndpointSpec, ...] = ()
    port_offsets: tuple[PortOffsetSpec, ...] = ()
    credential_var: str = ""


@dataclass(frozen=True)
class Spec:
    vars: dict[str, VarSpec] = field(default_factory=dict)
    slots: dict[str, SlotSpec] = field(default_factory=dict)
    allow_latest: frozenset[str] = frozenset()
    services: dict[str, ServiceSpec] = field(default_factory=dict)

    @property
    def secret_names(self) -> tuple[str, ...]:
        return tuple(name for name, v in self.vars.items() if v.is_secret)

    def required_secrets_for(self, services: list[str] | tuple[str, ...]) -> list[str]:
        needed = {
            sec
            for name in services
            if name in self.services
            for sec in self.services[name].required_secrets
        }
        return [name for name in self.secret_names if name in needed]


# ==================== 严格类型解码器 ====================


def _tbl(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SpecSchemaError(f"{path}: 期望 table，实际为 {type(value).__name__}")
    typed = cast("dict[object, object]", value)
    return {str(k): v for k, v in typed.items()}


def _opt_tbl(data: dict[str, object], key: str, path: str) -> dict[str, object]:
    raw = data.get(key)
    return {} if raw is None else _tbl(raw, f"{path}.{key}" if path else key)


def _lst(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise SpecSchemaError(f"{path}: 期望 array，实际为 {type(value).__name__}")
    return list(cast("list[object]", value))


def _str_val(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise SpecSchemaError(f"{path}: 期望 str，实际为 {type(value).__name__} {value!r}")
    return value


def _int_val(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SpecSchemaError(f"{path}: 期望 integer，实际为 {type(value).__name__} {value!r}")
    return value


def _bool_val(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise SpecSchemaError(f"{path}: 期望 boolean，实际为 {type(value).__name__} {value!r}")
    return value


def _opt_str(data: dict[str, object], key: str, path: str, default: str = "") -> str:
    if key not in data:
        return default
    return _str_val(data[key], f"{path}.{key}")


def _opt_int(data: dict[str, object], key: str, path: str, default: int = 0) -> int:
    if key not in data:
        return default
    return _int_val(data[key], f"{path}.{key}")


def _opt_bool(data: dict[str, object], key: str, path: str, default: bool = False) -> bool:
    if key not in data:
        return default
    return _bool_val(data[key], f"{path}.{key}")


def _str_list(data: dict[str, object], key: str, path: str) -> tuple[str, ...]:
    if key not in data:
        return ()
    items = _lst(data[key], f"{path}.{key}")
    return tuple(_str_val(x, f"{path}.{key}[{idx}]") for idx, x in enumerate(items))


def _check_keys(data: dict[str, object], allowed: frozenset[str], path: str) -> None:
    bad = sorted(set(data) - allowed)
    if bad:
        raise SpecSchemaError(
            f"{path}: 存在未知字段 {', '.join(bad)}（允许字段：{', '.join(sorted(allowed))}）"
        )


def parse_spec(data: dict[str, object]) -> Spec:
    _check_keys(data, _TOP_KEYS, "spec")

    vars_tbl = _opt_tbl(data, "vars", "spec")
    variables: dict[str, VarSpec] = {}
    for name, raw in vars_tbl.items():
        path = f"vars.{name}"
        item = _tbl(raw, path)
        _check_keys(item, _VAR_KEYS, path)
        kind_s = _opt_str(item, "kind", path, "string")
        try:
            kind = VarKind(kind_s)
        except ValueError:
            raise SpecSchemaError(f"{path}.kind: 非法变量类型 {kind_s!r}") from None
        gen = _opt_str(item, "generator", path, "")
        if gen and gen not in ("urlsafe", "base64"):
            raise SpecSchemaError(f"{path}.generator: 只支持 'urlsafe' 或 'base64'，实际为 {gen!r}")
        min_len = _opt_int(item, "min_length", path, 12)
        if min_len <= 0:
            raise SpecSchemaError(f"{path}.min_length: 必须为正整数，实际为 {min_len}")
        variables[name] = VarSpec(
            name=name,
            kind=kind,
            desc=_opt_str(item, "desc", path),
            default=_opt_str(item, "default", path),
            generator=gen,
            min_length=min_len,
            url_safe=_opt_bool(item, "url_safe", path),
            base64_min_bytes=_opt_int(item, "base64_min_bytes", path),
            example=_opt_str(item, "example", path),
        )

    slots: dict[str, SlotSpec] = {}
    for name, raw in _opt_tbl(data, "slots", "spec").items():
        path = f"slots.{name}"
        item = _tbl(raw, path)
        _check_keys(item, _SLOT_KEYS, path)
        slots[name] = SlotSpec(
            name=name, members=_str_list(item, "members", path), label=_opt_str(item, "label", path)
        )

    allow_tbl = _opt_tbl(data, "allow_latest", "spec")
    _check_keys(allow_tbl, frozenset({"services"}), "allow_latest")
    allow_latest = frozenset(_str_list(allow_tbl, "services", "allow_latest"))

    services: dict[str, ServiceSpec] = {}
    for name, raw in _opt_tbl(data, "services", "spec").items():
        path = f"services.{name}"
        item = _tbl(raw, path)
        _check_keys(item, _SERVICE_KEYS, path)
        eps: list[EndpointSpec] = []
        for idx, ep_raw in enumerate(_lst(item.get("endpoints", []), f"{path}.endpoints")):
            ep_path = f"{path}.endpoints[{idx}]"
            ep = _tbl(ep_raw, ep_path)
            _check_keys(ep, _EP_KEYS, ep_path)
            kind = _opt_str(ep, "kind", ep_path, "tcp")
            if kind not in ENDPOINT_KINDS:
                raise SpecSchemaError(f"{ep_path}.kind: 非法 endpoint 类型 {kind!r}")
            cp = _opt_int(ep, "container_port", ep_path, 0)
            if not 1 <= cp <= 65535:
                raise SpecSchemaError(f"{ep_path}.container_port: 端口非法 {cp}")
            scheme = _opt_str(ep, "scheme", ep_path)
            if kind == "uri" and not scheme:
                raise SpecSchemaError(f"{ep_path}.scheme: kind='uri' 必须声明非空 scheme")
            eps.append(
                EndpointSpec(
                    kind=kind,
                    container_port=cp,
                    scheme=scheme,
                    path=_opt_str(ep, "path", ep_path),
                )
            )
        offsets: list[PortOffsetSpec] = []
        for idx, off_raw in enumerate(_lst(item.get("port_offsets", []), f"{path}.port_offsets")):
            off_path = f"{path}.port_offsets[{idx}]"
            off = _tbl(off_raw, off_path)
            _check_keys(off, _OFFSET_KEYS, off_path)
            base_port = _opt_int(off, "base", off_path)
            target_port = _opt_int(off, "target", off_path)
            for label, port in (("base", base_port), ("target", target_port)):
                if not 1 <= port <= 65535:
                    raise SpecSchemaError(f"{off_path}.{label}: 端口非法 {port}")
            if target_port <= base_port:
                raise SpecSchemaError(
                    f"{off_path}: target 必须大于 base（偏移需为正整数），实际 {base_port} -> {target_port}"
                )
            offsets.append(
                PortOffsetSpec(
                    base=base_port,
                    target=target_port,
                    label=_opt_str(off, "label", off_path, "端口偏移"),
                )
            )
        credential_var = _opt_str(item, "credential_var", path)
        if credential_var and credential_var not in _str_list(item, "required_secrets", path):
            raise SpecSchemaError(
                f"{path}.credential_var: 凭据变量 {credential_var!r} 必须同时列入 required_secrets"
            )
        services[name] = ServiceSpec(
            name=name,
            required_secrets=_str_list(item, "required_secrets", path),
            endpoints=tuple(eps),
            port_offsets=tuple(offsets),
            credential_var=credential_var,
        )

    return Spec(vars=variables, slots=slots, allow_latest=allow_latest, services=services)


def load_spec(path: Path) -> Spec:
    path = Path(path)
    if not path.is_file():
        raise SpecSchemaError(f"缺少领域清单文件：{path}")
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise SpecSchemaError(f"spec.toml 语法错误：{exc}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise SpecSchemaError(f"无法读取 spec.toml：{exc}") from None
    return parse_spec(_tbl(raw, "spec"))
