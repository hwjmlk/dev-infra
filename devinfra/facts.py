"""Compose 事实快照：服务、端口、变量与依赖图。"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias, cast

from .envfile import VAR_EXPR
from .errors import DevError

# `docker compose config --format json` 与测试构造的原始配置均为此 JSON 形状。
JsonValue: TypeAlias = (
    str | int | float | bool | None
    | list["JsonValue"] | dict[str, "JsonValue"]
)
JsonObject: TypeAlias = dict[str, JsonValue]

MIN_PYTHON = (3, 11)
MIN_COMPOSE = (2, 20)
MEMORY_RATIO = 0.9
CORE_GROUP = "core"

_KIND_RANK = {"plain": 1, "default": 2, "required": 3}


@dataclass(frozen=True)
class VarRef:
    name: str
    kind: str          # default / required / plain
    value: str = ""


@dataclass(frozen=True)
class Port:
    host: int
    container: int
    host_var: str = ""
    host_default: int = 0


@dataclass(frozen=True)
class Service:
    name: str
    image: str
    memory: int
    memory_label: str
    ports: tuple[Port, ...]
    depends: tuple[str, ...]
    profiles: tuple[str, ...] = ()
    has_healthcheck: bool = True
    has_logging: bool = True

    @property
    def group(self) -> str:
        return self.profiles[0] if self.profiles else CORE_GROUP

    def find_port(self, *, container: int | None = None,
                  host_var: str = "") -> "Port | None":
        """按容器端口或宿主机端口变量查第一条映射，无则 None。"""
        if container is not None:
            return next((p for p in self.ports if p.container == container), None)
        if host_var:
            return next((p for p in self.ports if p.host_var == host_var), None)
        return None


@dataclass(frozen=True)
class Facts:
    project: str
    services: dict[str, Service]
    variables: dict[str, VarRef]
    required: dict[str, str]
    port_vars: dict[str, int]
    groups: dict[str, list[str]]

    def default_targets(self) -> list[str]:
        return sorted(n for n, s in self.services.items() if not s.profiles)

    def expand(self, targets: list[str] | None) -> list[str]:
        refs = list(targets) if targets else self.default_targets()
        result: list[str] = []
        for target in refs:
            if target in self.services:
                names = [target]
            elif target in self.groups:
                names = self.groups[target]
            else:
                raise DevError(
                    (f"未知目标 {target!r}；可用服务：{', '.join(sorted(self.services))}；"
                     f"分组：{', '.join(sorted(self.groups))}"))
            for name in names:
                if name not in result:
                    result.append(name)
        return result

    def closure(self, selected: list[str]) -> list[str]:
        ordered: list[str] = []
        done: set[str] = set()
        path: list[str] = []

        def visit(name: str) -> None:
            if name in done:
                return
            if name in path:
                raise DevError(f"depends_on 存在环：{' -> '.join(path + [name])}")
            path.append(name)
            for dep in self.services[name].depends:
                if dep in self.services:
                    visit(dep)
            path.pop()
            done.add(name)
            ordered.append(name)

        for name in selected:
            visit(name)
        return ordered

    def profiles_for(self, selected: list[str]) -> list[str]:
        return sorted({p for s in selected for p in self.services[s].profiles})

    def reverse_dependents(self, selected: list[str], running: list[str]) -> list[str]:
        chosen = set(selected)
        result: list[str] = []
        for name in running:
            if name in chosen or name not in self.services:
                continue
            if set(self.closure([name])) & chosen:
                result.append(name)
        return sorted(result)


def parse_vars(text: str) -> list[VarRef]:
    """提取 Compose 变量引用；忽略 ``$$`` 转义。"""
    refs: list[VarRef] = []
    for match in VAR_EXPR.finditer(text):
        if match.group(0) == "$$":
            continue
        name = match.group("braced") or match.group("bare")
        if not name:
            continue
        op = match.group("op")
        arg = (match.group("arg") or "").strip()
        if op == "-":
            kind, value = "default", arg
        elif op == "?":
            kind, value = "required", arg
        else:
            # `${VAR:+alt}` 与普通 `${VAR}` 只是引用，不是必填变量。
            kind, value = "plain", ""
        refs.append(VarRef(name, kind, value))
    return refs


def _iter_strings(node: object) -> list[str]:
    out: list[str] = []
    stack: list[object] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            out.append(cur)
        elif isinstance(cur, dict):
            stack.extend(cast(dict[str, object], cur).values())
        elif isinstance(cur, list):
            stack.extend(cast(list[object], cur))
    return out


def collect_variables(raw: JsonObject) -> dict[str, VarRef]:
    variables: dict[str, VarRef] = {}
    services = raw.get("services")
    if not isinstance(services, dict):
        return variables
    for rawsvc in cast(dict[str, JsonValue], services).values():
        for leaf in _iter_strings(rawsvc or {}):
            for ref in parse_vars(leaf):
                cur = variables.get(ref.name)
                if cur is None or _KIND_RANK[ref.kind] > _KIND_RANK[cur.kind]:
                    variables[ref.name] = ref
    return variables


def format_memory(num_bytes: int) -> str:
    gb = num_bytes / (1024 ** 3)
    if gb >= 1:
        return f"{gb:.2f}".rstrip("0").rstrip(".") + "g"
    return f"{round(num_bytes / (1024 ** 2))}m"


def _split_top_level(text: str, sep: str = ":") -> list[str]:
    """在 ``${...}`` 与 ``[...]`` 分组之外按 ``sep`` 切分。"""
    parts: list[str] = []
    buf: list[str] = []
    brace_depth = 0
    bracket_depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char == "$" and index + 1 < len(text) and text[index + 1] == "{":
            brace_depth += 1
            buf.append("${")
            index += 2
            continue
        if char == "}" and brace_depth:
            brace_depth -= 1
            buf.append(char)
            index += 1
            continue
        if char == "[":
            bracket_depth += 1
        elif char == "]" and bracket_depth:
            bracket_depth -= 1
        if char == sep and brace_depth == 0 and bracket_depth == 0:
            parts.append("".join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    parts.append("".join(buf))
    return parts


def _parse_raw_port(text: str) -> tuple[int, str, int]:
    """把原始 compose 端口条目解析为 (容器端口, 宿主机变量, 宿主机默认端口)。"""
    spec = str(text).split("/", 1)[0]
    tokens = _split_top_level(spec)
    if not tokens:
        return 0, "", 0
    container_token = tokens[-1].strip()
    container = int(container_token) if container_token.isdigit() else 0
    host_token = tokens[-2].strip() if len(tokens) >= 2 else ""
    var_name, var_default = "", 0
    for ref in parse_vars(host_token):
        var_name = ref.name
        if ref.value.isdigit():
            var_default = int(ref.value)
        break
    return container, var_name, var_default


def _resolve_service_ports(rawsvc: JsonObject,
                           svc: JsonObject) -> tuple[tuple[Port, ...],
                                                     dict[str, int]]:
    """合并原始与插值后的端口列表，返回 (Port 元组, {端口变量: 默认端口})。

    容器端口与宿主机变量来自原始条目；宿主机实际端口取插值结果。
    """
    interp_by_target: dict[int, JsonObject] = {}
    interp_ports = svc.get("ports")
    if isinstance(interp_ports, list):
        for entry in cast(list[object], interp_ports):
            if isinstance(entry, dict):
                entry_obj = cast(JsonObject, entry)
                target = entry_obj.get("target")
                if target is not None:
                    interp_by_target[int(str(target))] = entry_obj
    ports: list[Port] = []
    port_vars: dict[str, int] = {}
    raw_ports = rawsvc.get("ports")
    if not isinstance(raw_ports, list):
        return tuple(ports), port_vars
    for entry in cast(list[object], raw_ports):
        if isinstance(entry, dict):
            entry_obj = cast(JsonObject, entry)
            published = str(entry_obj.get("published") or "")
            target = int(str(entry_obj.get("target") or 0))
            container, var, var_default = _parse_raw_port(f"{published}:{target}")
        else:
            container, var, var_default = _parse_raw_port(str(entry))
        if not container:
            continue
        resolved = interp_by_target.get(container)
        host = container
        if resolved is not None:
            pub = str(resolved.get("published") or "")
            if pub.isdigit():
                host = int(pub)
        ports.append(Port(host=host, container=container,
                          host_var=var, host_default=var_default))
        if var:
            port_vars.setdefault(var, var_default or host)
    return tuple(ports), port_vars


def _parse_memory(svc: JsonObject) -> int:
    try:
        return int(str(svc.get("mem_limit")))
    except (TypeError, ValueError):
        return 0


def _parse_depends(svc: JsonObject) -> tuple[str, ...]:
    depends_raw = svc.get("depends_on") or {}
    if isinstance(depends_raw, dict):
        deps: list[str] = []
        for dep, cfg in cast(dict[str, JsonValue], depends_raw).items():
            required = True
            if isinstance(cfg, dict):
                required = bool(cast(JsonObject, cfg).get("required", True))
            if required:
                deps.append(dep)
        return tuple(sorted(deps))
    if isinstance(depends_raw, list):
        return tuple(sorted(str(d) for d in cast(list[object], depends_raw)))
    return ()


def _build_service(name: str, rawsvc: JsonObject,
                   svc: JsonObject) -> tuple[Service, dict[str, int]]:
    """从原始/插值后的服务配置构建 Service（及端口变量映射）。"""
    ports, port_vars = _resolve_service_ports(rawsvc, svc)
    mem = _parse_memory(svc)
    profiles_raw = svc.get("profiles")
    profiles = (tuple(str(p) for p in cast(list[object], profiles_raw))
                if isinstance(profiles_raw, list) else ())
    service = Service(
        name=name,
        image=str(svc.get("image") or ""),
        memory=mem,
        memory_label=format_memory(mem) if mem else "—",
        ports=ports,
        depends=_parse_depends(svc),
        profiles=profiles,
        has_healthcheck="healthcheck" in svc,
        has_logging="logging" in svc,
    )
    return service, port_vars


def _services_map(config: JsonObject) -> dict[str, JsonValue]:
    services = config.get("services")
    if not isinstance(services, dict):
        return {}
    return cast(dict[str, JsonValue], services)


def build_facts(interpolated: JsonObject, raw: JsonObject) -> Facts:
    project = str(interpolated.get("name") or "")
    interp_services = _services_map(interpolated)
    raw_services = _services_map(raw)
    services: dict[str, Service] = {}
    variables = collect_variables(raw)
    port_vars: dict[str, int] = {}

    for name in sorted(raw_services):
        raw_svc = raw_services[name]
        interp_svc = interp_services.get(name)
        service, svc_port_vars = _build_service(
            name,
            cast(JsonObject, raw_svc) if isinstance(raw_svc, dict) else {},
            cast(JsonObject, interp_svc) if isinstance(interp_svc, dict) else {})
        services[name] = service
        port_vars.update(svc_port_vars)

    if not services:
        raise DevError("compose.yaml 中没有解析到任何服务")

    groups: dict[str, list[str]] = {}
    for name in sorted(services):
        for group in (services[name].profiles or (CORE_GROUP,)):
            groups.setdefault(group, []).append(name)

    required = {name: ref.value for name, ref in variables.items()
                if ref.kind == "required"}
    return Facts(project, services, variables, required, port_vars,
                 dict(sorted(groups.items())))


def compose_config(root: Path, no_interpolate: bool = False,
                   extra_env: dict[str, str] | None = None,
                   timeout: float = 30) -> JsonObject:
    root = Path(root).expanduser().resolve()
    compose_file = root / "compose.yaml"
    if not compose_file.is_file():
        raise DevError(f"缺少 {compose_file}")
    cmd = ["docker", "compose", "-f", str(compose_file),
           "--project-directory", str(root), "--profile", "*", "config"]
    if no_interpolate:
        cmd.append("--no-interpolate")
    cmd += ["--format", "json"]
    env = None
    if extra_env:
        env = {**os.environ, **{k: str(v) for k, v in extra_env.items()}}
    try:
        proc = subprocess.run(cmd, cwd=str(root), text=True, capture_output=True,
                              env=env, timeout=timeout)
    except FileNotFoundError:
        raise DevError("未找到 docker 命令") from None
    except subprocess.TimeoutExpired:
        raise DevError(f"docker compose config 超时（{timeout:g}s）") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DevError(f"docker compose config 失败：\n{detail}")
    try:
        parsed = cast(object, json.loads(proc.stdout))
    except json.JSONDecodeError as exc:
        raise DevError(f"docker compose config 输出无法解析：{exc}") from None
    if not isinstance(parsed, dict):
        raise DevError("docker compose config 输出不是 JSON 对象")
    return cast(JsonObject, parsed)


def load_facts(root: Path, extra_env: dict[str, str] | None = None) -> Facts:
    root = Path(root).expanduser().resolve()
    return build_facts(
        compose_config(root, extra_env=extra_env),
        compose_config(root, no_interpolate=True, extra_env=extra_env),
    )


def load_required(root: Path) -> dict[str, str]:
    variables = collect_variables(
        compose_config(Path(root), no_interpolate=True))
    return {name: ref.value for name, ref in variables.items()
            if ref.kind == "required"}
