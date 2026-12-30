"""启动前预检与 doctor 体检：只产出需要用户处理的问题（FAIL / WARN），不刷 PASS 噪音。

纯函数规则（端口、内存、槽位、密钥、host）与外部探测分离，单测直接传普通 dict。
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple

from . import docker
from .docker import DOTENV_PATH, EXAMPLE_PATH, DevError, MysqlAuthStatus
from .envfile import (
    SecretSpec,
    SlotSpec,
    Spec,
    compose_var_defaults,
    iter_strings,
    parse_dotenv,
    render_example,
    weak_secret_reason,
)

MEMORY_RATIO = 0.9
# ./dev env 展示的 `docker compose config --environment` 自 Compose 2.24.0 引入
MIN_COMPOSE_VERSION = (2, 24, 0)
# 仍占用宿主机端口与内存、不能视为已释放的容器状态
ACTIVE_STATES = frozenset({"running", "restarting", "paused"})
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_VAR_REF_RE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)")
_PURE_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}$")
_PORT_VAR_RE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*):-\d+\}:(\d+)")
_WILDCARD_HOSTS = frozenset({"", "*", "0.0.0.0", "::"})


class PortBinding(NamedTuple):
    service: str
    port: int
    bind_ip: str
    var: str = ""


class PortUsage(NamedTuple):
    port: int
    bind_ip: str
    description: str


@dataclass(frozen=True)
class Issue:
    level: Literal["FAIL", "WARN"]
    message: str
    fix: str = ""


# ==================== 纯函数：目标选择与依赖关系 ====================


def group_map(services: dict[str, Any]) -> dict[str, list[str]]:
    """分组 = profile 名；无 profile 的服务归入默认组 core。"""
    groups: dict[str, list[str]] = {}
    for name, svc in services.items():
        profiles = [p for p in (svc.get("profiles") or []) if isinstance(p, str)]
        if not profiles:
            groups.setdefault("core", []).append(name)
        for p in profiles:
            groups.setdefault(p, []).append(name)
    return {g: sorted(names) for g, names in groups.items()}


def expand_targets(targets: list[str], services: dict[str, Any]) -> list[str]:
    """服务名优先于分组名；空列表默认 core 组。"""
    groups = group_map(services)
    out: list[str] = []
    for t in targets or ["core"]:
        if t in services:
            names = [t]
        elif t in groups:
            names = groups[t]
        else:
            valid = ", ".join(sorted(list(groups) + list(services)))
            raise docker.UsageError(f"未知服务或分组：{t}\n可选：{valid}")
        for n in names:
            if n not in out:
                out.append(n)
    return out


def dep_closure(names: list[str], services: dict[str, Any]) -> list[str]:
    """depends_on 传递闭包（仅用于预检范围：Compose 启动时会自己拉依赖）。"""
    seen: list[str] = []
    queue = list(names)
    while queue:
        n = queue.pop(0)
        if n in seen or n not in services:
            continue
        seen.append(n)
        deps = services[n].get("depends_on") or {}
        queue.extend(d for d in deps if d not in seen)
    return seen


def reverse_dependents(
    targets: list[str], services: dict[str, Any], running: set[str]
) -> list[str]:
    """正在运行且（传递）依赖被停目标的服务名，用于 down/stop 保护。"""
    bad: set[str] = set()
    changed = True
    affected = set(targets)
    while changed:
        changed = False
        for name in running:
            if name in affected or name not in services:
                continue
            deps = services[name].get("depends_on") or {}
            if set(deps) & affected:
                affected.add(name)
                bad.add(name)
                changed = True
    return sorted(bad)


def _referenced_vars(node: Any) -> set[str]:
    return {m.group(1) for text in iter_strings(node) for m in _VAR_REF_RE.finditer(text)}


def required_secrets_for(raw_services: dict[str, Any], names: list[str], spec: Spec) -> list[str]:
    """服务原始字符串引用的 ${VAR} 与 spec.toml [secrets] 取交集，自动得到所需密钥。"""
    secret_names = set(spec.secret_names)
    needed: set[str] = set()
    for n in names:
        if n in raw_services:
            needed |= _referenced_vars(raw_services[n]) & secret_names
    return [k for k in spec.secret_names if k in needed]


def port_var_hints(raw_services: dict[str, Any], names: list[str]) -> dict[tuple[str, int], str]:
    """{(service, container_port): 环境变量名}，从原始端口串如 ${MYSQL_PORT:-3306}:3306 提取。"""
    hints: dict[tuple[str, int], str] = {}
    for n in names:
        for entry in raw_services.get(n, {}).get("ports") or []:
            m = _PORT_VAR_RE.search(str(entry))
            if m:
                hints[(n, int(m.group(2)))] = m.group(1)
    return hints


# ==================== 纯函数：规则检查 ====================


def validate_bind_addr(value: str) -> str | None:
    if not value:
        return None
    try:
        ipaddress.IPv4Address(value)
        return None
    except ValueError:
        return "BIND_ADDR 必须是 IPv4 地址（如 127.0.0.1、0.0.0.0），不支持 localhost"


def is_loopback_ip(value: str) -> bool:
    try:
        return ipaddress.IPv4Address(value).is_loopback
    except ValueError:
        return False


def is_loopback_host(value: str) -> bool:
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def validate_host(name: str, value: str) -> str | None:
    if not value:
        return None
    if len(value) > 253 or not _HOSTNAME_RE.match(value):
        return f"{name} 必须是合法主机名或 IPv4（不能含空白、/、: 等字符）"
    # 能走到这里的不可能是含 .. 或 - 开头的合法 IPv4，无需再 try IPv4Address 兜底
    if ".." in value or any(lbl.startswith("-") or lbl.endswith("-") for lbl in value.split(".")):
        return f"{name} 主机名格式非法"
    return None


def check_hosts(
    bind_addr: str, infra_host: str, rmq_host: str, project_override: bool
) -> list[Issue]:
    out: list[Issue] = []
    bind_err = validate_bind_addr(bind_addr)
    if bind_err:
        out.append(Issue("FAIL", bind_err, "在 .env 设为 127.0.0.1（仅本机）或 0.0.0.0（局域网）"))
    elif bind_addr and not is_loopback_ip(bind_addr):
        out.append(
            Issue(
                "WARN",
                f"BIND_ADDR={bind_addr}：数据库与管理台将暴露到非回环网卡（ES/Kibana 等未开启鉴权）",
                "仅本机使用请改回 127.0.0.1；局域网共享请确认防火墙与访问控制",
            )
        )

    for name, val in (("INFRA_HOST", infra_host), ("ROCKETMQ_HOST", rmq_host)):
        err = validate_host(name, val)
        if err:
            out.append(Issue("FAIL", err, "删除该变量使用默认值，或改为合法 IPv4/主机名"))
    if (
        infra_host
        and (not bind_addr or is_loopback_ip(bind_addr))
        and not is_loopback_host(infra_host)
    ):
        out.append(
            Issue(
                "WARN",
                f"已设置 INFRA_HOST={infra_host}，但 BIND_ADDR 仍为回环地址",
                "局域网访问需同时设置 BIND_ADDR=0.0.0.0",
            )
        )
    if (
        not bind_err
        and bind_addr
        and not is_loopback_ip(bind_addr)
        and (not infra_host or is_loopback_host(infra_host))
    ):
        out.append(
            Issue(
                "WARN",
                f"BIND_ADDR={bind_addr} 已暴露局域网，但 INFRA_HOST={infra_host or 'localhost'}",
                "局域网客户端连接请同时设置 INFRA_HOST=<宿主机 LAN IP>",
            )
        )
    if rmq_host and is_loopback_host(rmq_host):
        out.append(
            Issue(
                "WARN",
                f"ROCKETMQ_HOST={rmq_host}：容器内 dashboard 无法用它访问 broker",
                "删除以使用默认 host.docker.internal",
            )
        )
    if project_override:
        out.append(
            Issue(
                "WARN",
                "设置了 COMPOSE_PROJECT_NAME（工具已用 -p 固定项目名，该变量不会生效）",
                "删除 .env 或 shell 中的 COMPOSE_PROJECT_NAME 以免混淆",
            )
        )
    return out


def check_secrets(
    values: dict[str, str], specs: dict[str, SecretSpec], names: list[str]
) -> list[Issue]:
    missing: list[str] = []
    weak: list[str] = []
    for name in names:
        val = values.get(name, "")
        if not val:
            missing.append(name)
        else:
            reason = weak_secret_reason(val, specs[name])
            if reason:
                weak.append(f"{name}（{reason}）")
    out: list[Issue] = []
    if missing:
        out.append(
            Issue(
                "FAIL",
                f"缺少密钥：{', '.join(missing)}",
                "运行 ./dev init 生成强随机密钥（已有 .env 时加 --force 只补缺失项）",
            )
        )
    if weak:
        out.append(
            Issue(
                "FAIL",
                "弱密钥：" + "；".join(weak),
                "在 .env 中改为强随机串；若只改 .env 不改库内密码，需重建对应数据卷",
            )
        )
    return out


def check_slot_members(slots: dict[str, SlotSpec], known_services: set[str]) -> list[Issue]:
    """槽位成员必须真实存在于 compose.yaml，否则拼错成员名会静默绕过互斥保护。"""
    bad = [
        f"{slot.name}: {', '.join(m for m in slot.members if m not in known_services)}"
        for slot in slots.values()
        if any(m not in known_services for m in slot.members)
    ]
    if not bad:
        return []
    return [
        Issue(
            "FAIL",
            f"spec.toml 互斥槽位引用了 compose.yaml 中不存在的服务：{'; '.join(bad)}",
            "修正 spec.toml [slots.*] 的 members 列表",
        )
    ]


def check_slots(
    slots: dict[str, SlotSpec],
    active: set[str],
    *,
    level: Literal["FAIL", "WARN"] = "FAIL",
) -> list[Issue]:
    out: list[Issue] = []
    for slot in slots.values():
        hits = [m for m in slot.members if m in active]
        if len(hits) > 1:
            label = f"（{slot.label}）" if slot.label else ""
            out.append(
                Issue(
                    level,
                    f"互斥槽位 {slot.name}{label} 冲突：{', '.join(hits)} 不能同时启用/运行",
                    f"只选一个，多余的先 ./dev stop / down（冲突：{', '.join(hits)}）",
                )
            )
    return out


def suggest_port(base: int, unavailable: set[int]) -> int | None:
    for off in (10000, 1000, 100, 10, 1):
        cand = base + off
        if 1 <= cand <= 65535 and cand not in unavailable:
            return cand
    return None


def bind_ips_overlap(a: str, b: str) -> bool:
    """两个绑定 IP 是否重叠：通配地址覆盖一切，具体 IP 只在相同时冲突。"""
    left = (a or "0.0.0.0").strip("[]")
    right = (b or "0.0.0.0").strip("[]")
    if left in _WILDCARD_HOSTS or right in _WILDCARD_HOSTS:
        return True
    return left == right


def _overlapping_descs(port: int, bind_ip: str, entries: Iterable[PortUsage]) -> list[str]:
    """entries 中与 (port, bind_ip) 同端口且绑定地址重叠的描述列表。"""
    return [
        desc
        for entry_port, entry_ip, desc in entries
        if entry_port == port and bind_ips_overlap(entry_ip, bind_ip)
    ]


def check_ports(
    bindings: list[PortBinding],
    busy: list[PortUsage],
    owned: list[PortUsage],
    taken: set[int] | None = None,
) -> list[Issue]:
    """检查端口冲突。busy / owned 元素均为 PortUsage(宿主端口, 绑定 IP, 描述或服务名)。"""
    unavailable = taken if taken is not None else _default_unavailable(bindings, busy, owned)
    return _check_service_port_conflicts(bindings) + _check_external_port_conflicts(
        bindings, busy, owned, unavailable
    )


def _default_unavailable(
    bindings: list[PortBinding], busy: list[PortUsage], owned: list[PortUsage]
) -> set[int]:
    return (
        {binding.port for binding in bindings}
        | {port for port, _, _ in busy}
        | {port for port, _, _ in owned}
    )


def _check_service_port_conflicts(bindings: list[PortBinding]) -> list[Issue]:
    by_port: dict[int, list[PortBinding]] = {}
    for binding in bindings:
        by_port.setdefault(binding.port, []).append(binding)

    issues: list[Issue] = []
    reported_pairs: set[tuple[str, str]] = set()
    for port, candidates in by_port.items():
        for i, left in enumerate(candidates):
            for right in candidates[i + 1 :]:
                first, second = sorted((left.service, right.service))
                pair = (first, second)
                if left.service == right.service or pair in reported_pairs:
                    continue
                if not bind_ips_overlap(left.bind_ip, right.bind_ip):
                    continue
                reported_pairs.add(pair)
                issues.append(
                    Issue(
                        "FAIL",
                        f"宿主机端口 {port} 被多个目标服务同时映射：{', '.join(pair)}",
                        "在 .env 中为它们设置不同的 *_PORT 变量",
                    )
                )
    return issues


def _check_external_port_conflicts(
    bindings: list[PortBinding],
    busy: list[PortUsage],
    owned: list[PortUsage],
    unavailable: set[int],
) -> list[Issue]:
    issues: list[Issue] = []
    reported: set[tuple[str, int, str]] = set()
    for binding in bindings:
        key = (binding.service, binding.port, binding.bind_ip)
        if key in reported:
            continue
        reported.add(key)
        owners = sorted(set(_overlapping_descs(binding.port, binding.bind_ip, owned)))
        if owners:
            others = [name for name in owners if name != binding.service]
            if others:
                issues.append(
                    Issue(
                        "FAIL",
                        f"宿主机端口 {binding.port}（{binding.service}）已被本项目运行中的服务 "
                        f"{', '.join(others)} 占用",
                        f"在 .env 中修改 {binding.var or '对应端口变量'} 后重试",
                    )
                )
            continue
        descs = _overlapping_descs(binding.port, binding.bind_ip, busy)
        if not descs:
            continue
        candidate = suggest_port(binding.port, unavailable)
        if binding.var and candidate:
            fix = f"在 .env 中设置 {binding.var}={candidate}"
        elif binding.var:
            fix = f"更换 {binding.var} 或停止占用进程"
        else:
            fix = "该端口在 compose.yaml 中是固定映射，需停止占用进程或修改 compose.yaml"
        issues.append(
            Issue("FAIL", f"端口 {binding.port}（服务 {binding.service}）已被 {descs[0]} 占用", fix)
        )
    return issues


def check_memory(svc_mem: dict[str, int], mem_total: int | None) -> list[Issue]:
    if mem_total is None:
        return [Issue("FAIL", "无法获取 Docker VM 内存", "确认 Docker Desktop / Kiri 已启动")]
    budget = int(mem_total * MEMORY_RATIO)
    used = sum(svc_mem.values())
    if used > budget:
        detail = ", ".join(f"{s}={docker.format_mem(m)}" for s, m in sorted(svc_mem.items()))
        return [
            Issue(
                "FAIL",
                f"内存预算超限：{docker.format_mem(used)} > 预算 {docker.format_mem(budget)}"
                f"（Docker VM {docker.format_mem(mem_total)} × 0.9）\n    明细：{detail}",
                "减少本次启动的服务，或先 ./dev stop/down 释放运行中的服务（--force 可跳过端口与内存检查）",
            )
        ]
    return []


def check_images(images: dict[str, str]) -> list[Issue]:
    out: list[Issue] = []
    for svc, img in sorted(images.items()):
        last = img.rsplit("/", 1)[-1]
        if ":" not in last or img.endswith(":latest"):
            out.append(
                Issue(
                    "WARN",
                    f"服务 {svc} 镜像未固定版本：{img}",
                    "在 compose.yaml 中钉到具体版本 tag",
                )
            )
    return out


def check_anonymous_volumes(
    services_cfg: dict[str, dict[str, Any]], image_vols: dict[str, list[str]]
) -> list[Issue]:
    """检查 compose 匿名卷与已拉取镜像未覆盖的 VOLUME；纯函数便于测试。"""
    out: list[Issue] = []
    for name, svc in sorted(services_cfg.items()):
        mounts = svc.get("volumes") or []
        tmpfs_targets = {str(t).split(":")[0] for t in (svc.get("tmpfs") or [])}
        targets = tmpfs_targets | {
            str(m.get("target")) for m in mounts if isinstance(m, dict) and m.get("target")
        }
        anon = [
            str(m.get("target", "?"))
            for m in mounts
            if isinstance(m, dict) and m.get("type") == "volume" and not m.get("source")
        ]
        img = str(svc.get("image", ""))
        uncovered = sorted(p for p in image_vols.get(img, []) if p not in targets)
        if anon:
            out.append(
                Issue(
                    "FAIL",
                    f"服务 {name} 在 compose 中挂载了匿名卷：{', '.join(anon)}",
                    "改用命名卷（名称:/路径）或 tmpfs",
                )
            )
        if uncovered:
            out.append(
                Issue(
                    "FAIL",
                    f"服务 {name} 的镜像 {img} 声明了 VOLUME，但未用命名卷或 tmpfs 覆盖：{', '.join(uncovered)}",
                    "在 compose.yaml 中为这些路径挂载命名卷或 tmpfs，否则每次重建都会产生匿名卷",
                )
            )
    return out


def dotenv_values() -> dict[str, str]:
    """读取 .env 原始键值（复用 envfile.parse_dotenv，保证与 init 解析规则完全一致）。"""
    if not DOTENV_PATH.is_file():
        return {}
    try:
        text = DOTENV_PATH.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise DevError(f"读取 {DOTENV_PATH.name} 失败：{exc}") from None
    except UnicodeDecodeError as exc:
        raise DevError(f"{DOTENV_PATH.name} 不是合法 UTF-8 编码：{exc}") from None
    return parse_dotenv(text)


def host_settings(
    dotenv: dict[str, str], process_env: dict[str, str], defaults: dict[str, str]
) -> tuple[str, str, str]:
    """BIND_ADDR / INFRA_HOST / ROCKETMQ_HOST 的有效原始值（对齐 ${VAR:-default} 非空语义）。

    必须读原始值而不是只读降级结果，否则 .env 里写错的 BIND_ADDR=localhost
    会被只读降级值掩盖，导致预检放行后由 Compose 抛晦涩错误。
    """

    def pick(k: str) -> str:
        return process_env.get(k) or dotenv.get(k) or defaults.get(k, "")

    return pick("BIND_ADDR"), pick("INFRA_HOST"), pick("ROCKETMQ_HOST")


def external_docker_owners(published: list[docker.PublishedPort], project: str) -> list[PortUsage]:
    """其它 Docker 项目/非 compose 容器占用的端口：PortUsage(宿主端口, 绑定 IP, 描述)。"""
    out: list[PortUsage] = []
    for item in published:
        if item.project == project:
            continue
        desc = f"Docker 容器 {item.name}" + (f"（项目 {item.project}）" if item.project else "")
        out.append(PortUsage(item.port, item.bind_ip, desc))
    return out


def project_owned_ports(
    published: list[docker.PublishedPort],
    running_map: dict[str, docker.ContainerInfo],
    project: str,
) -> list[PortUsage]:
    """本项目运行中容器占用的端口 -> PortUsage(宿主端口, 绑定 IP, 服务名)。

    项目名必须完全相等（不能用子串包含），否则 dev-infra-smoke 等前缀相同的项目会被误判为本项目，
    导致真实的外部端口冲突被跳过。
    """
    names = {info.name: service for service, info in running_map.items()}
    owned: list[PortUsage] = []
    for item in published:
        if item.project == project:
            service = names.get(item.name, "其他服务")
            owned.append(PortUsage(item.port, item.bind_ip, service))
    return owned


def external_busy_ports(
    bindings: list[PortBinding],
    listeners: dict[int, list[docker.PortListener]] | None,
    docker_owners: list[PortUsage],
    owned: list[PortUsage],
    connectable: set[tuple[int, str]],
) -> list[PortUsage]:
    """纯函数：筛出与目标绑定重叠的外部端口占用，本项目自身端口除外。

    docker_owners、owned、connectable 和 listeners 全部按绑定 IP 重叠过滤，不再用端口号无条件判忙。
    connectable 为 (port, bind_ip) 集合，由调用方对目标绑定地址做 TCP 探测预计算。
    """
    busy: dict[tuple[int, str], str] = {}
    for binding in sorted(set(bindings)):
        if _overlapping_descs(binding.port, binding.bind_ip, owned):
            continue
        owners = _overlapping_descs(binding.port, binding.bind_ip, docker_owners)
        desc = owners[0] if owners else ""
        if not desc and listeners is not None:
            for lip, cmd, pid in listeners.get(binding.port, []):
                if bind_ips_overlap(lip, binding.bind_ip):
                    desc = f"进程 {cmd}（pid {pid}）"
                    break
        if not desc and (binding.port, binding.bind_ip) in connectable:
            desc = "本机监听进程（连接探测可达）"
        if desc:
            busy.setdefault((binding.port, binding.bind_ip), desc)
    return [PortUsage(port, bind_ip, desc) for (port, bind_ip), desc in sorted(busy.items())]


def service_secret_values(
    services_cfg: dict[str, Any],
    raw_services: dict[str, Any],
    secret_names: set[str],
) -> dict[str, str]:
    """从 Compose 服务 environment 结构化提取插值后的密钥值（支持源变量名与容器键名不同）。

    Compose JSON 把值里的 `$` 逐字转义为 `$$`，还原 `.replace("$$", "$")` 即得容器实际拿到的值，
    且 JSON 原生支持换行、引号等特殊字符，不会像按行拆 `config --environment` 那样截断或伪造键。
    """
    wanted = set(secret_names)
    found: dict[str, str] = {}
    for svc_name in sorted(services_cfg):
        raw_env = (raw_services.get(svc_name) or {}).get("environment") or {}
        cfg_env = (services_cfg.get(svc_name) or {}).get("environment") or {}
        if not isinstance(raw_env, dict) or not isinstance(cfg_env, dict):
            continue
        for key, expr in raw_env.items():
            if not isinstance(expr, str):
                continue
            m = _PURE_ENV_REF_RE.match(expr.strip())
            if not m or m.group(1) not in wanted:
                continue
            val = cfg_env.get(key)
            if isinstance(val, str) and val:
                found.setdefault(m.group(1), val.replace("$$", "$"))
    return found


def nacos_port_offset_issue(nacos_cfg: dict[str, Any] | None) -> Issue | None:
    """按实际发布的宿主机端口检查 Nacos HTTP(8848) 与 gRPC(9848) 的 +1000 默认偏移。"""
    if not nacos_cfg:
        return None
    published: dict[int, int] = {}
    for p in nacos_cfg.get("ports") or []:
        if not isinstance(p, dict) or p.get("protocol", "tcp") != "tcp":
            continue
        target = p.get("target")
        pub = str(p.get("published") or "")
        if isinstance(target, int) and target in (8848, 9848) and pub.isdigit() and int(pub) > 0:
            published[target] = int(pub)
    if 8848 not in published or 9848 not in published:
        return None
    http_port, grpc_port = published[8848], published[9848]
    if grpc_port == http_port + 1000:
        return None
    return Issue(
        "WARN",
        f"Nacos 端口 {http_port} 与 gRPC 端口 {grpc_port} 不满足 +1000 默认约定",
        f"若未特意自定义，建议在 .env 设置 NACOS_GRPC_PORT={http_port + 1000}",
    )


def compose_version_ok(version: str | None) -> bool:
    """要求 Compose 版本 >= 2.24.0（元组比较天然兼容 3/4/5 等高主版本号）。"""
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    if not m:
        return False
    return tuple(int(g or 0) for g in m.groups()) >= MIN_COMPOSE_VERSION


# ==================== 阶段函数与编排入口（供 up / doctor 调用） ====================


def _compose_hard_prerequisites() -> tuple[list[Issue], int | None]:
    """Compose 插件、版本与 daemon 内存硬前置；返回 (问题列表, 内存字节数)，有问题时调用方短路。"""
    version = docker.compose_version()
    if version is None:
        return (
            [
                Issue(
                    "FAIL",
                    "docker compose 子命令不可用（Compose 插件未安装或未接入当前 docker CLI），并非 compose.yaml 写错",
                    docker.compose_missing_hint(),
                )
            ],
            None,
        )
    if not compose_version_ok(version):
        min_ver = ".".join(str(x) for x in MIN_COMPOSE_VERSION)
        return (
            [
                Issue(
                    "FAIL",
                    f"Docker Compose 版本过旧：{version}（需 >= {min_ver}，支持 2.x 与 5.x）",
                    "升级 Docker Desktop / Kiri 或 Compose 插件",
                )
            ],
            None,
        )
    mem_total = docker.docker_mem_total()
    if mem_total is None:
        return [Issue("FAIL", "无法连接 Docker daemon", "启动 Docker Desktop / Kiri 后重试")], None
    return [], mem_total


def _template_issues(spec: Spec, defaults: dict[str, str]) -> list[Issue]:
    if not EXAMPLE_PATH.is_file():
        return [Issue("WARN", "缺少 .env.example 模板", "运行 ./dev init --example 生成")]
    try:
        current = EXAMPLE_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        return [
            Issue("WARN", f"无法读取 .env.example：{exc}", "运行 ./dev init --example 重新生成")
        ]
    if current != render_example(spec, defaults):
        return [
            Issue(
                "WARN",
                ".env.example 与 spec.toml / compose.yaml 不同步",
                "运行 ./dev init --example 重新生成（CI 会校验 git diff）",
            )
        ]
    return []


def _image_volume_stage(cfg: dict[str, Any], scope: list[str]) -> list[Issue]:
    vol_scope = [s for s in scope if s in cfg]
    imgs = {s: str(cfg[s].get("image", "")) for s in vol_scope}
    return check_images(imgs) + check_anonymous_volumes(
        {s: cfg[s] for s in vol_scope}, docker.image_volumes_batch(list(imgs.values()))
    )


def _port_bindings(
    cfg: dict[str, Any], raw: dict[str, Any], check_svcs: list[str]
) -> list[PortBinding]:
    hints = port_var_hints(raw, check_svcs)
    bindings: list[PortBinding] = []
    for s in check_svcs:
        for p in cfg[s].get("ports") or []:
            if p.get("protocol", "tcp") != "tcp":
                continue
            pub = str(p.get("published") or "")
            target = p.get("target")
            target_port = (
                target
                if isinstance(target, int)
                else (int(str(target)) if str(target).isdigit() else 0)
            )
            bip = str(p.get("host_ip") or "0.0.0.0")
            if pub.isdigit() and int(pub) > 0 and target_port > 0:
                bindings.append(PortBinding(s, int(pub), bip, hints.get((s, target_port), "")))
    return bindings


def _port_stage(
    cfg: dict[str, Any],
    raw: dict[str, Any],
    check_svcs: list[str],
    running_map: dict[str, docker.ContainerInfo],
) -> list[Issue]:
    bindings = _port_bindings(cfg, raw, check_svcs)
    try:
        published = docker.published_ports()
    except DevError as exc:
        return [
            Issue(
                "FAIL",
                f"无法读取 Docker 端口映射，端口冲突检查已中止：{exc}",
                "确认 Docker daemon 正常后重试；状态未知时不放行端口冲突检查",
            )
        ]
    project = docker.project_name()
    docker_owners = external_docker_owners(published, project)
    owned = project_owned_ports(published, running_map, project)
    listeners = docker.port_listeners()
    connectable: set[tuple[int, str]] = set()
    for binding in bindings:
        if _overlapping_descs(binding.port, binding.bind_ip, owned):
            continue
        host = binding.bind_ip.strip("[]")
        probe_host = "127.0.0.1" if host in _WILDCARD_HOSTS else host
        if docker.port_connectable(binding.port, probe_host):
            connectable.add((binding.port, binding.bind_ip))
    busy = external_busy_ports(bindings, listeners, docker_owners, owned, connectable)
    # 把本次目标服务的候选端口也计入 unavailable，防止给 A 的建议端口撞上 B 的空闲目标端口
    all_taken = set(listeners or {}) | {p.port for p in published} | {b.port for b in bindings}
    return check_ports(bindings, busy, owned, taken=all_taken)


def _doctor_extra_stage(
    secret_values: dict[str, str],
    active_names: set[str],
    running_map: dict[str, docker.ContainerInfo],
    dotenv: dict[str, str],
    rmq_host: str,
) -> list[Issue]:
    out: list[Issue] = []
    mysql_pw = secret_values.get("MYSQL_ROOT_PASSWORD", "")
    if "mysql" in active_names and mysql_pw:
        status = docker.mysql_auth_status(running_map["mysql"].name, mysql_pw)
        if status is MysqlAuthStatus.WRONG_PASSWORD:
            out.append(
                Issue(
                    "WARN",
                    "运行中的 MySQL 实际 root 密码与 .env 中 MYSQL_ROOT_PASSWORD 不一致",
                    "若不需要保留本地数据：./dev down 后删除 mysql-data 卷（docker volume rm dev-infra_mysql-data），"
                    "再用 ./dev init --force --rotate 生成新密码并 ./dev up mysql",
                )
            )
    # 仅显式配置了 ROCKETMQ_HOST 或 broker 正在运行才检查解析（默认 host.docker.internal 宿主不必可解析）
    rmq_explicit = bool(os.environ.get("ROCKETMQ_HOST") or dotenv.get("ROCKETMQ_HOST"))
    if (
        (rmq_explicit or "rocketmq-broker" in active_names)
        and rmq_host
        and not docker.host_resolvable(rmq_host)
    ):
        out.append(
            Issue(
                "WARN",
                f"宿主机无法解析 ROCKETMQ_HOST={rmq_host}",
                "在 /etc/hosts 添加解析记录，或将 ROCKETMQ_HOST 改为宿主机 LAN IP",
            )
        )
    return out


@dataclass(frozen=True)
class CheckSnapshot:
    """一次预检/体检共享的只读配置与运行态快照，避免各阶段重复读取外部状态。"""

    spec: Spec
    dotenv: dict[str, str]
    defaults: dict[str, str]
    services: dict[str, Any]
    raw_services: dict[str, Any]
    running_map: dict[str, docker.ContainerInfo]
    active_names: set[str]
    mem_total: int
    rmq_host: str


def _read_dotenv_issues() -> tuple[dict[str, str] | None, list[Issue]]:
    """读取 .env 权限与内容；文件缺失返回空 dict 允许继续，内容读取失败返回 None 表示短路。"""
    if not DOTENV_PATH.is_file():
        return {}, [Issue("FAIL", "缺少 .env 文件", "运行 ./dev init 生成强随机密钥（0600）")]
    mode = stat.S_IMODE(DOTENV_PATH.stat().st_mode)
    permission_issues: list[Issue] = []
    if mode & 0o077:
        permission_issues.append(
            Issue("FAIL", f".env 权限过宽（{oct(mode)}），含明文密钥", "执行 chmod 600 .env")
        )
    try:
        return dotenv_values(), permission_issues
    except DevError as exc:
        permission_issues.append(
            Issue("FAIL", f".env 内容读取失败：{exc}", "确认 .env 为合法 UTF-8 文本")
        )
        return None, permission_issues


def _compose_snapshot_issues() -> tuple[
    dict[str, Any], dict[str, Any], dict[str, str], list[Issue]
]:
    try:
        services = docker.compose_config()["services"]
        raw_services = docker.compose_config(raw=True)["services"]
        defaults = compose_var_defaults()
    except DevError as exc:
        return (
            {},
            {},
            {},
            [
                Issue(
                    "FAIL",
                    f"Compose 配置解析失败：{exc}",
                    "根据上方报错修正 compose.yaml 或 .env（若是缺密钥变量，运行 ./dev init --force 补齐）",
                )
            ],
        )
    return services, raw_services, defaults, []


def _host_and_unknown_var_issues(
    spec: Spec, dotenv: dict[str, str], defaults: dict[str, str], raw_services: dict[str, Any]
) -> list[Issue]:
    # host 读原始值，避免只读降级把写错的 BIND_ADDR 掩盖掉
    issues = _template_issues(spec, defaults)
    bind_addr, infra_host, rmq_host = host_settings(dotenv, dict(os.environ), defaults)
    override = "COMPOSE_PROJECT_NAME" in dotenv or "COMPOSE_PROJECT_NAME" in os.environ
    issues += check_hosts(bind_addr, infra_host, rmq_host, override)
    known_vars = (
        set(defaults)
        | _referenced_vars(raw_services)
        | set(spec.secret_names)
        | {"COMPOSE_PROJECT_NAME"}
    )
    unknown_keys = sorted(set(dotenv) - known_vars)
    if unknown_keys:
        issues.append(
            Issue(
                "WARN",
                f".env 存在未识别的变量：{', '.join(unknown_keys)}（可能是拼写错误）",
                "确认拼写或删除无用变量；有效变量清单见 ./dev env",
            )
        )
    return issues


def _load_check_snapshot(spec: Spec) -> tuple[CheckSnapshot | None, list[Issue]]:
    """顺序采集共享快照；任一根因失败即短路返回已收集的问题，不带着空数据级联误报。"""
    dotenv, issues = _read_dotenv_issues()
    if dotenv is None:
        return None, issues

    prereq_issues, mem_total = _compose_hard_prerequisites()
    issues += prereq_issues
    if prereq_issues or mem_total is None:
        return None, issues

    services, raw_services, defaults, compose_issues = _compose_snapshot_issues()
    issues += compose_issues
    if compose_issues:
        return None, issues

    issues += _host_and_unknown_var_issues(spec, dotenv, defaults, raw_services)
    _, _, rmq_host = host_settings(dotenv, dict(os.environ), defaults)

    try:
        running_map = docker.project_containers()
    except DevError as exc:
        issues.append(
            Issue(
                "FAIL",
                f"无法读取本项目容器状态，保护性检查已中止：{exc}",
                "确认 Docker daemon 正常后重试；状态未知时不降级放行",
            )
        )
        return None, issues
    active_names = {
        name
        for name, info in running_map.items()
        if info.state in ACTIVE_STATES and name in services
    }
    return (
        CheckSnapshot(
            spec=spec,
            dotenv=dotenv,
            defaults=defaults,
            services=services,
            raw_services=raw_services,
            running_map=running_map,
            active_names=active_names,
            mem_total=mem_total,
            rmq_host=rmq_host,
        ),
        issues,
    )


def _resolved_secret_values(snapshot: CheckSnapshot) -> dict[str, str]:
    values = service_secret_values(
        snapshot.services, snapshot.raw_services, set(snapshot.spec.secret_names)
    )
    for name in snapshot.spec.secret_names:
        if not values.get(name):
            values[name] = os.environ.get(name) or snapshot.dotenv.get(name) or ""
    return values


def _slot_and_volume_issues(
    snapshot: CheckSnapshot,
    scope: list[str],
    slot_active: set[str],
    conflict_level: Literal["FAIL", "WARN"],
) -> list[Issue]:
    slots = snapshot.spec.slots
    return (
        check_slot_members(slots, set(snapshot.services))
        + check_slots(slots, slot_active, level=conflict_level)
        + _image_volume_stage(snapshot.services, scope)
    )


def _port_and_memory_issues(
    snapshot: CheckSnapshot, check_svcs: list[str], budget_svcs: set[str]
) -> list[Issue]:
    svc_mem = {name: int(snapshot.services[name].get("mem_limit") or 0) for name in budget_svcs}
    return _port_stage(
        snapshot.services, snapshot.raw_services, check_svcs, snapshot.running_map
    ) + check_memory(svc_mem, snapshot.mem_total)


def check_startup(spec: Spec, targets: list[str], *, force: bool = False) -> list[Issue]:
    """up 预检：只查本次目标所需的密钥/端口/内存，互斥槽位冲突按 FAIL 阻断。"""
    snapshot, issues = _load_check_snapshot(spec)
    if snapshot is None:
        return issues

    scope = targets if targets else sorted(snapshot.services)
    secret_values = _resolved_secret_values(snapshot)
    needed = required_secrets_for(snapshot.raw_services, scope, spec)
    issues += check_secrets(secret_values, spec.secrets, needed)
    issues += _slot_and_volume_issues(
        snapshot, scope, snapshot.active_names | set(targets), conflict_level="FAIL"
    )
    # --force 只跳过端口与内存检查
    if not force:
        issues += _port_and_memory_issues(snapshot, scope, snapshot.active_names | set(scope))
    nacos_issue = nacos_port_offset_issue(snapshot.services.get("nacos"))
    if nacos_issue and "nacos" in targets:
        issues.append(nacos_issue)
    return issues


def check_doctor(spec: Spec) -> list[Issue]:
    """doctor 全量体检：查全部密钥与活跃服务端口/内存，互斥冲突与运行态一致性只给 WARN。"""
    snapshot, issues = _load_check_snapshot(spec)
    if snapshot is None:
        return issues

    secret_values = _resolved_secret_values(snapshot)
    issues += check_secrets(secret_values, spec.secrets, list(spec.secret_names))
    issues += _slot_and_volume_issues(
        snapshot, sorted(snapshot.services), snapshot.active_names, conflict_level="WARN"
    )
    issues += _port_and_memory_issues(
        snapshot, sorted(snapshot.active_names), snapshot.active_names
    )
    nacos_issue = nacos_port_offset_issue(snapshot.services.get("nacos"))
    if nacos_issue:
        issues.append(nacos_issue)
    issues += _doctor_extra_stage(
        secret_values,
        snapshot.active_names,
        snapshot.running_map,
        snapshot.dotenv,
        snapshot.rmq_host,
    )
    return issues


def format_issues(issues: list[Issue], secrets: Iterable[str] = ()) -> str:
    lines: list[str] = []
    for i in issues:
        icon = "❌" if i.level == "FAIL" else "⚠️ "
        lines.append(f"{icon} {docker.redact(i.message, secrets)}")
        if i.fix:
            lines.append(f"   建议：{docker.redact(i.fix, secrets)}")
    return "\n".join(lines)
