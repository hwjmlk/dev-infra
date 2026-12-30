"""启动前预检与 doctor 体检：只产出需要用户处理的问题（FAIL / WARN），不刷 PASS 噪音。

纯函数规则（端口、内存、槽位、密钥、host）与外部探测分离，单测直接传普通 dict。
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
from dataclasses import dataclass
from typing import Any, NamedTuple

from . import docker
from .docker import DOTENV_PATH, EXAMPLE_PATH, DevError
from .envfile import (
    SecretSpec,
    SlotSpec,
    Spec,
    compose_var_defaults,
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


class PortBinding(NamedTuple):
    service: str
    port: int
    bind_ip: str
    var: str = ""


@dataclass(frozen=True)
class Issue:
    level: str  # "FAIL" | "WARN"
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
        dep_names = list(deps) if isinstance(deps, dict) else list(deps)
        queue.extend(d for d in dep_names if d not in seen)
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
            dep_names = set(deps) if isinstance(deps, dict) else set(deps)
            if dep_names & affected:
                affected.add(name)
                bad.add(name)
                changed = True
    return sorted(bad)


def _referenced_vars(node: Any) -> set[str]:
    if isinstance(node, str):
        return set(_VAR_REF_RE.findall(node))
    if isinstance(node, dict):
        out: set[str] = set()
        for v in node.values():
            out |= _referenced_vars(v)
        return out
    if isinstance(node, list):
        out = set()
        for v in node:
            out |= _referenced_vars(v)
        return out
    return set()


def required_secrets_for(raw_services: dict[str, Any], names: list[str], spec: Spec) -> list[str]:
    """服务原始字符串引用的 ${VAR} 与 spec.toml [secrets] 取交集，自动得到所需密钥。"""
    needed: set[str] = set()
    for n in names:
        if n in raw_services:
            needed |= _referenced_vars(raw_services[n]) & set(spec.secret_names)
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
    if ".." in value or any(lbl.startswith("-") or lbl.endswith("-") for lbl in value.split(".")):
        try:
            ipaddress.IPv4Address(value)
            return None
        except ValueError:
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


def check_slots(slots: dict[str, SlotSpec], active: set[str], *, strict: bool) -> list[Issue]:
    out: list[Issue] = []
    for slot in slots.values():
        hits = [m for m in slot.members if m in active]
        if len(hits) > 1:
            label = f"（{slot.label}）" if slot.label else ""
            out.append(
                Issue(
                    "FAIL" if strict else "WARN",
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
    wildcards = {"*", "0.0.0.0", "::"}
    if left in wildcards or right in wildcards:
        return True
    return left == right


def check_ports(
    bindings: list[PortBinding],
    busy: list[tuple[int, str, str]],
    owned: list[tuple[int, str, str]],
    taken: set[int] | None = None,
) -> list[Issue]:
    """检查端口冲突。busy / owned 元素均为 (宿主端口, 绑定 IP, 描述或服务名)。"""
    out: list[Issue] = []
    pair_seen: set[tuple[int, str, str]] = set()
    for i, a in enumerate(bindings):
        for b in bindings[i + 1 :]:
            if a.service == b.service or a.port != b.port:
                continue
            if not bind_ips_overlap(a.bind_ip, b.bind_ip):
                continue
            first, second = sorted((a.service, b.service))
            pair = (a.port, first, second)
            if pair in pair_seen:
                continue
            pair_seen.add(pair)
            out.append(
                Issue(
                    "FAIL",
                    f"宿主机端口 {pair[0]} 被多个目标服务同时映射：{', '.join(pair[1:])}",
                    "在 .env 中为它们设置不同的 *_PORT 变量",
                )
            )
    reported: set[tuple[str, int, str]] = set()
    default_taken = {b.port for b in bindings} | {p for p, _, _ in busy} | {p for p, _, _ in owned}
    unavailable = taken if taken is not None else default_taken
    for b in bindings:
        if (b.service, b.port, b.bind_ip) in reported:
            continue
        reported.add((b.service, b.port, b.bind_ip))
        owners = sorted(
            {name for op, oip, name in owned if op == b.port and bind_ips_overlap(oip, b.bind_ip)}
        )
        if owners:
            others = [name for name in owners if name != b.service]
            if others:
                out.append(
                    Issue(
                        "FAIL",
                        f"宿主机端口 {b.port}（{b.service}）已被本项目运行中的服务 {', '.join(others)} 占用",
                        f"在 .env 中修改 {b.var or '对应端口变量'} 后重试",
                    )
                )
            continue
        descs = [
            desc for bp, bip, desc in busy if bp == b.port and bind_ips_overlap(bip, b.bind_ip)
        ]
        if not descs:
            continue
        cand = suggest_port(b.port, unavailable)
        if b.var and cand:
            fix = f"在 .env 中设置 {b.var}={cand}"
        elif b.var:
            fix = f"更换 {b.var} 或停止占用进程"
        else:
            fix = "该端口在 compose.yaml 中是固定映射，需停止占用进程或修改 compose.yaml"
        out.append(Issue("FAIL", f"端口 {b.port}（服务 {b.service}）已被 {descs[0]} 占用", fix))
    return out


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


def external_docker_owners(
    published: list[docker.PublishedPort], project: str
) -> list[tuple[int, str, str]]:
    """其它 Docker 项目/非 compose 容器占用的端口：(宿主端口, 绑定 IP, 描述)。"""
    out: list[tuple[int, str, str]] = []
    for p in published:
        if p.project == project:
            continue
        desc = f"Docker 容器 {p.name}" + (f"（项目 {p.project}）" if p.project else "")
        out.append((p.port, p.bind_ip, desc))
    return out


def project_owned_ports(
    published: list[docker.PublishedPort],
    running_map: dict[str, dict[str, str]],
    project: str,
) -> list[tuple[int, str, str]]:
    """本项目运行中容器占用的端口 -> (宿主端口, 绑定 IP, 服务名)。

    项目名必须完全相等（不能用子串包含），否则 dev-infra-smoke 等前缀相同的项目会被误判为本项目，
    导致真实的外部端口冲突被跳过。
    """
    names = {info["name"]: svc for svc, info in running_map.items()}
    owned: list[tuple[int, str, str]] = []
    for p in published:
        if p.project == project:
            owned.append((p.port, p.bind_ip, names.get(p.name, "其他服务")))
    return owned


def external_busy_ports(
    bindings: list[PortBinding],
    listeners: dict[int, list[tuple[str, str, str]]] | None,
    docker_owners: list[tuple[int, str, str]],
    owned: list[tuple[int, str, str]],
    connectable: set[tuple[int, str]],
) -> list[tuple[int, str, str]]:
    """纯函数：筛出与目标绑定重叠的外部端口占用 (port, bind_ip, 描述)，本项目自身端口除外。

    docker_owners、owned、connectable 和 listeners 全部按绑定 IP 重叠过滤，不再用端口号无条件判忙。
    connectable 为 (port, bind_ip) 集合，由调用方对目标绑定地址做 TCP 探测预计算。
    """
    busy: dict[tuple[int, str], str] = {}
    for b in sorted(set(bindings)):
        if any(op == b.port and bind_ips_overlap(oip, b.bind_ip) for op, oip, _ in owned):
            continue
        desc = next(
            (
                d
                for op, oip, d in docker_owners
                if op == b.port and bind_ips_overlap(oip, b.bind_ip)
            ),
            "",
        )
        if not desc and listeners is not None:
            for lip, cmd, pid in listeners.get(b.port, []):
                if bind_ips_overlap(lip, b.bind_ip):
                    desc = f"进程 {cmd}（pid {pid}）"
                    break
        if not desc and (b.port, b.bind_ip) in connectable:
            desc = "本机监听进程（连接探测可达）"
        if desc:
            busy.setdefault((b.port, b.bind_ip), desc)
    return [(port, bip, desc) for (port, bip), desc in sorted(busy.items())]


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
    hp, gp = published[8848], published[9848]
    if gp == hp + 1000:
        return None
    return Issue(
        "WARN",
        f"Nacos 端口 {hp} 与 gRPC 端口 {gp} 不满足 +1000 默认约定",
        f"若未特意自定义，建议在 .env 设置 NACOS_GRPC_PORT={hp + 1000}",
    )


def compose_version_ok(version: str | None) -> bool:
    """要求 Compose 版本 >= 2.24.0（元组比较天然兼容 3/4/5 等高主版本号）。"""
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    if not m:
        return False
    major, minor, patch = (int(g) if g else 0 for g in m.groups())
    if major < 2:
        return False
    return (major, minor, patch) >= MIN_COMPOSE_VERSION


def unknown_dotenv_keys(keys: set[str], known_vars: set[str]) -> list[str]:
    return sorted(keys - set(known_vars))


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


def _secret_stage(
    spec: Spec,
    cfg: dict[str, Any],
    raw: dict[str, Any],
    scope: list[str],
    dotenv: dict[str, str],
    strict: bool,
) -> tuple[list[Issue], dict[str, str]]:
    """返回 (密钥问题列表, 全部已知密钥有效值映射供 doctor MySQL 验密复用)。"""
    secret_values = service_secret_values(cfg, raw, set(spec.secret_names))
    for name in spec.secret_names:
        if not secret_values.get(name):
            secret_values[name] = os.environ.get(name) or dotenv.get(name) or ""
    needed = required_secrets_for(raw, scope, spec) if strict else list(spec.secret_names)
    return check_secrets(secret_values, spec.secrets, needed), secret_values


def _slot_stage(
    spec: Spec,
    cfg: dict[str, Any],
    active_names: set[str],
    targets: list[str] | None,
    strict: bool,
) -> list[Issue]:
    out = check_slot_members(spec.slots, set(cfg))
    active = (active_names | set(targets or [])) if strict else active_names
    out += check_slots(spec.slots, active, strict=strict)
    return out


def _image_volume_stage(cfg: dict[str, Any], scope: list[str]) -> list[Issue]:
    vol_scope = [s for s in scope if s in cfg]
    imgs = {s: str(cfg[s].get("image", "")) for s in vol_scope}
    out = check_images(imgs)
    out += check_anonymous_volumes(
        {s: cfg[s] for s in vol_scope}, docker.image_volumes_batch(list(imgs.values()))
    )
    return out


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
    running_map: dict[str, dict[str, str]],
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
    for b in bindings:
        if any(op == b.port and bind_ips_overlap(oip, b.bind_ip) for op, oip, _ in owned):
            continue
        host = b.bind_ip.strip("[]")
        probe_host = "127.0.0.1" if host in ("", "*", "0.0.0.0", "::") else host
        if docker.port_connectable(b.port, probe_host):
            connectable.add((b.port, b.bind_ip))
    busy = external_busy_ports(bindings, listeners, docker_owners, owned, connectable)
    # 把本次目标服务的候选端口也计入 unavailable，防止给 A 的建议端口撞上 B 的空闲目标端口
    all_taken = set(listeners or {}) | {p.port for p in published} | {b.port for b in bindings}
    return check_ports(bindings, busy, owned, taken=all_taken)


def _doctor_extra_stage(
    secret_values: dict[str, str],
    active_names: set[str],
    running_map: dict[str, dict[str, str]],
    dotenv: dict[str, str],
    rmq_host: str,
) -> list[Issue]:
    out: list[Issue] = []
    mysql_pw = secret_values.get("MYSQL_ROOT_PASSWORD", "")
    if "mysql" in active_names and mysql_pw:
        ok = docker.mysql_auth_ok(running_map["mysql"]["name"], mysql_pw)
        if ok is False:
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


def run_checks(
    spec: Spec,
    *,
    targets: list[str] | None = None,
    strict: bool = True,
    force: bool = False,
) -> list[Issue]:
    """strict=True 为 up 预检（只查本次目标所需密钥/端口/内存）；strict=False 为 doctor 全量体检。"""
    # 1. .env 文件权限与内容（本地检查；读取失败给单条根因，不带着空 dict 级联误报密钥缺失）
    issues: list[Issue] = []
    dotenv: dict[str, str] = {}
    if not DOTENV_PATH.is_file():
        issues.append(Issue("FAIL", "缺少 .env 文件", "运行 ./dev init 生成强随机密钥（0600）"))
    else:
        mode = stat.S_IMODE(DOTENV_PATH.stat().st_mode)
        if mode & 0o077:
            issues.append(
                Issue("FAIL", f".env 权限过宽（{oct(mode)}），含明文密钥", "执行 chmod 600 .env")
            )
        try:
            dotenv = dotenv_values()
        except DevError as exc:
            issues.append(Issue("FAIL", f".env 内容读取失败：{exc}", "确认 .env 为合法 UTF-8 文本"))
            return issues

    # 2. Compose 与 Docker daemon 硬前置：失败即短路返回根因，绝不带着空配置继续级联误报
    prereq_issues, mem_total = _compose_hard_prerequisites()
    issues += prereq_issues
    if prereq_issues or mem_total is None:
        return issues

    # 3. compose 插值与原始配置快照（任一失败即短路）
    try:
        cfg = docker.compose_config()["services"]
        raw = docker.compose_config(raw=True)["services"]
        defaults = compose_var_defaults()
    except DevError as exc:
        issues.append(
            Issue(
                "FAIL",
                f"Compose 配置解析失败：{exc}",
                "根据上方报错修正 compose.yaml 或 .env（若是缺密钥变量，运行 ./dev init --force 补齐）",
            )
        )
        return issues

    # 4. 模板、host 与未知变量（host 读原始值，避免只读降级把写错的 BIND_ADDR 掩盖掉）
    issues += _template_issues(spec, defaults)
    bind_addr, infra_host, rmq_host = host_settings(dotenv, dict(os.environ), defaults)
    override = "COMPOSE_PROJECT_NAME" in dotenv or "COMPOSE_PROJECT_NAME" in os.environ
    issues += check_hosts(bind_addr, infra_host, rmq_host, override)
    known_vars = (
        set(defaults) | _referenced_vars(raw) | set(spec.secret_names) | {"COMPOSE_PROJECT_NAME"}
    )
    unknown_keys = unknown_dotenv_keys(set(dotenv), known_vars)
    if unknown_keys:
        issues.append(
            Issue(
                "WARN",
                f".env 存在未识别的变量：{', '.join(unknown_keys)}（可能是拼写错误）",
                "确认拼写或删除无用变量；有效变量清单见 ./dev env",
            )
        )

    # 5. 运行中容器状态是互斥/内存/反向依赖的事实源；读取失败 fail-closed 短路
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
        return issues
    active_names = {
        s for s, info in running_map.items() if info["state"] in ACTIVE_STATES and s in cfg
    }
    scope = targets if strict and targets else sorted(cfg)

    # 6. 密钥、互斥槽位、镜像与匿名卷
    secret_issues, secret_values = _secret_stage(spec, cfg, raw, scope, dotenv, strict)
    issues += secret_issues
    issues += _slot_stage(spec, cfg, active_names, targets, strict)
    issues += _image_volume_stage(cfg, scope)

    # 7. 端口与内存（--force 只跳过这两项）
    if not force:
        check_svcs = scope if strict else sorted(active_names)
        issues += _port_stage(cfg, raw, check_svcs, running_map)
        budget_svcs = (active_names | set(scope)) if strict else active_names
        svc_mem = {s: int(cfg[s].get("mem_limit") or 0) for s in budget_svcs}
        issues += check_memory(svc_mem, mem_total)

    # 8. Nacos 偏移与 doctor 附加检查
    nacos_issue = nacos_port_offset_issue(cfg.get("nacos"))
    if nacos_issue and ((not strict) or ("nacos" in (targets or []))):
        issues.append(nacos_issue)
    if not strict:
        issues += _doctor_extra_stage(secret_values, active_names, running_map, dotenv, rmq_host)

    return issues


def format_issues(issues: list[Issue]) -> str:
    lines: list[str] = []
    for i in issues:
        icon = "❌" if i.level == "FAIL" else "⚠️ "
        lines.append(f"{icon} {i.message}")
        if i.fix:
            lines.append(f"   建议：{i.fix}")
    return "\n".join(lines)
