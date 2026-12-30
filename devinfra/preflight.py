"""启动前预检与 doctor 体检：只产出需要用户处理的问题（FAIL / WARN），不刷 PASS 噪音。

纯函数规则（端口、内存、槽位、密钥、host）与外部探测分离，单测直接传普通 dict。
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
from dataclasses import dataclass
from typing import Any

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
# compose_env 依赖 `docker compose config --environment`，该子命令自 Compose 2.24.0 引入
MIN_COMPOSE_VERSION = (2, 24, 0)
# 仍占用宿主机端口与内存、不能视为已释放的容器状态
ACTIVE_STATES = frozenset({"running", "restarting", "paused"})
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_VAR_REF_RE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)")
_PORT_VAR_RE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*):-\d+\}:(\d+)")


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


def check_ports(
    bindings: list[tuple[str, int, str]],
    busy: dict[int, str],
    owned: dict[int, str],
    taken: set[int] | None = None,
) -> list[Issue]:
    """bindings: (服务名, 宿主端口, 端口变量名)；busy: 外部占用；owned: 本项目运行中端口归属。"""
    out: list[Issue] = []
    by_port: dict[int, list[str]] = {}
    for svc, port, _ in bindings:
        by_port.setdefault(port, []).append(svc)
    for port, svcs in sorted(by_port.items()):
        if len(set(svcs)) > 1:
            out.append(
                Issue(
                    "FAIL",
                    f"宿主机端口 {port} 被多个目标服务同时映射：{', '.join(sorted(set(svcs)))}",
                    "在 .env 中为它们设置不同的 *_PORT 变量",
                )
            )
    reported: set[tuple[str, int]] = set()
    for svc, port, var in bindings:
        if (svc, port) in reported:
            continue
        reported.add((svc, port))
        owner = owned.get(port)
        if owner is not None:
            if owner != svc:
                out.append(
                    Issue(
                        "FAIL",
                        f"宿主机端口 {port}（{svc}）已被本项目运行中的服务 {owner} 占用",
                        f"在 .env 中修改 {var or '对应端口变量'} 后重试",
                    )
                )
            continue
        desc = busy.get(port)
        if desc is None:
            continue
        cand = suggest_port(port, taken if taken is not None else (set(busy) | set(owned)))
        if var and cand:
            fix = f"在 .env 中设置 {var}={cand}"
        elif var:
            fix = f"更换 {var} 或停止占用进程"
        else:
            fix = "该端口在 compose.yaml 中是固定映射，需停止占用进程或修改 compose.yaml"
        out.append(Issue("FAIL", f"端口 {port}（服务 {svc}）已被 {desc} 占用", fix))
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
    return parse_dotenv(DOTENV_PATH.read_text(encoding="utf-8-sig"))


def host_settings(
    dotenv: dict[str, str], process_env: dict[str, str], defaults: dict[str, str]
) -> tuple[str, str, str]:
    """BIND_ADDR / INFRA_HOST / ROCKETMQ_HOST 的有效原始值（对齐 ${VAR:-default} 非空语义）。

    必须读原始值而不是 compose_env() 的回退结果，否则 .env 里写错的 BIND_ADDR=localhost
    会被只读降级值掩盖，导致预检放行后由 Compose 抛晦涩错误。
    """

    def pick(k: str) -> str:
        return process_env.get(k) or dotenv.get(k) or defaults.get(k, "")

    return pick("BIND_ADDR"), pick("INFRA_HOST"), pick("ROCKETMQ_HOST")


def docker_owner_map(published: list[tuple[int, str, str]]) -> dict[int, str]:
    """宿主机端口 -> 占用它的 Docker 容器描述（用于外部占用提示）。"""
    owners: dict[int, str] = {}
    for port, cname, proj in published:
        desc = f"Docker 容器 {cname}" + (f"（项目 {proj}）" if proj else "")
        owners.setdefault(port, desc)
    return owners


def project_owned_ports(
    published: list[tuple[int, str, str]],
    running_map: dict[str, dict[str, str]],
    project: str,
) -> dict[int, str]:
    """精确识别本项目运行中容器占用的端口 -> 服务名。

    项目名必须完全相等（不能用子串包含），否则 dev-infra-smoke 等前缀相同的项目会被误判为本项目，
    导致真实的外部端口冲突被跳过。
    """
    names = {info["name"]: svc for svc, info in running_map.items()}
    owned: dict[int, str] = {}
    for port, cname, proj in published:
        if proj == project:
            owned[port] = names.get(cname, "其他服务")
    return owned


def _listener_covers_bind(listener_ip: str, bind_addr: str) -> bool:
    """监听绑定 IP 是否与目标 bind_addr（IPv4）重叠：通配地址覆盖一切，具体 IP 只在绑定同地址时冲突。"""
    ip = listener_ip.strip("[]")
    if ip in ("*", "0.0.0.0", "::"):
        return True
    target = bind_addr or "0.0.0.0"
    if target == "0.0.0.0":
        return True
    return ip == target


def external_busy_ports(
    candidate_ports: set[int],
    bind_addr: str,
    listeners: dict[int, list[tuple[str, str, str]]] | None,
    docker_owners: dict[int, str],
    owned: dict[int, str],
    connectable_ports: set[int],
) -> dict[int, str]:
    """纯函数：在给定候选端口中筛出与 bind_addr 冲突的外部占用端口（本项目自身端口除外）。

    connectable_ports 由调用方用 TCP 连接探测预计算并传入：即使 lsof 因权限漏报某些进程，
    只要 127.0.0.1 能连上该端口依然判为占用。
    """
    busy: dict[int, str] = {}
    for port in sorted(candidate_ports):
        if port in owned:
            continue
        desc = ""
        if listeners is not None:
            for lip, cmd, pid in listeners.get(port, []):
                if not _listener_covers_bind(lip, bind_addr):
                    continue
                desc = f"进程 {cmd}（pid {pid}）"
                if (
                    any(h in cmd.lower() for h in ("com.docke", "docker", "vpnkit", "kiri"))
                    and port in docker_owners
                ):
                    desc = docker_owners[port]
                break
        if not desc and port in docker_owners:
            desc = docker_owners[port]
        if not desc and port in connectable_ports:
            desc = "本机监听进程（连接探测可达）"
        if desc:
            busy[port] = desc
    return busy


def compose_version_ok(version: str | None) -> bool:
    """要求 >= 2.24.0（2.x 分支）或 >= 3.0；兼容 3/4/5 主版本号。"""
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    if not m:
        return False
    major, minor, patch = (int(g) if g else 0 for g in m.groups())
    if major < 2:
        return False
    return (major, minor, patch) >= MIN_COMPOSE_VERSION


def unknown_dotenv_keys(
    keys: set[str], defaults: dict[str, str], secret_names: set[str]
) -> list[str]:
    known = set(defaults) | set(secret_names) | {"COMPOSE_PROJECT_NAME"}
    return sorted(keys - known)


# ==================== 编排入口（供 up / doctor 调用） ====================


def run_checks(
    spec: Spec,
    *,
    targets: list[str] | None = None,
    strict: bool = True,
    force: bool = False,
) -> list[Issue]:
    """strict=True 为 up 预检（只查本次目标所需密钥/端口/内存）；strict=False 为 doctor 全量体检。"""
    issues: list[Issue] = []

    # 1. .env 文件与权限（本地检查，不依赖 Docker）
    if not DOTENV_PATH.is_file():
        issues.append(Issue("FAIL", "缺少 .env 文件", "运行 ./dev init 生成强随机密钥（0600）"))
    else:
        mode = stat.S_IMODE(DOTENV_PATH.stat().st_mode)
        if mode & 0o077:
            issues.append(
                Issue("FAIL", f".env 权限过宽（{oct(mode)}），含明文密钥", "执行 chmod 600 .env")
            )
    dotenv = dotenv_values()

    # 2. Compose 与 Docker daemon 硬前置：失败即短路返回根因，绝不带着空配置继续级联误报
    version = docker.compose_version()
    if version is None:
        issues.append(
            Issue(
                "FAIL",
                "docker compose 子命令不可用（Compose 插件未安装或未接入当前 docker CLI），并非 compose.yaml 写错",
                docker.compose_missing_hint(),
            )
        )
        return issues
    if not compose_version_ok(version):
        issues.append(
            Issue(
                "FAIL",
                f"Docker Compose 版本过旧：{version}（需 >= "
                f"{'.'.join(str(x) for x in MIN_COMPOSE_VERSION)}，支持 2.x 与 5.x）",
                "升级 Docker Desktop / Kiri 或 Compose 插件",
            )
        )
        return issues
    mem_total = docker.docker_mem_total()
    if mem_total is None:
        issues.append(Issue("FAIL", "无法连接 Docker daemon", "启动 Docker Desktop / Kiri 后重试"))
        return issues

    # 3. 读取 compose 配置与插值环境（任一失败即短路，避免用空 defaults/values 误判变量与密钥）
    try:
        cfg = docker.compose_config()["services"]
        raw = docker.compose_config(raw=True)["services"]
        defaults = compose_var_defaults()
        values = docker.compose_env()
    except DevError as exc:
        issues.append(
            Issue(
                "FAIL",
                f"Compose 配置解析失败：{exc}",
                "根据上方报错修正 compose.yaml 或 .env（若是缺密钥变量，运行 ./dev init --force 补齐）",
            )
        )
        return issues

    if not EXAMPLE_PATH.is_file():
        issues.append(Issue("WARN", "缺少 .env.example 模板", "运行 ./dev init --example 生成"))
    else:
        expected_example = render_example(spec, defaults)
        if EXAMPLE_PATH.read_text(encoding="utf-8") != expected_example:
            issues.append(
                Issue(
                    "WARN",
                    ".env.example 与 spec.toml / compose.yaml 不同步",
                    "运行 ./dev init --example 重新生成（CI 会校验 git diff）",
                )
            )

    # 4. host / 项目名：读 .env/进程环境原始值，避免只读降级把写错的 host 掩盖掉
    bind_addr, infra_host, rmq_host = host_settings(dotenv, dict(os.environ), defaults)
    override = "COMPOSE_PROJECT_NAME" in dotenv or "COMPOSE_PROJECT_NAME" in os.environ
    issues += check_hosts(bind_addr, infra_host, rmq_host, override)
    unknown_keys = unknown_dotenv_keys(set(dotenv), defaults, set(spec.secrets))
    if unknown_keys:
        issues.append(
            Issue(
                "WARN",
                f".env 存在未识别的变量：{', '.join(unknown_keys)}（可能是拼写错误）",
                "确认拼写或删除无用变量；有效变量清单见 ./dev env",
            )
        )

    scope = targets if strict and targets else sorted(cfg)
    try:
        running_map = docker.project_containers()
    except DevError as exc:
        # 容器状态是互斥/内存/反向依赖保护的事实源；读取失败必须短路，不能当成“0 个运行容器”放行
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

    # 5. 密钥
    secret_names = required_secrets_for(raw, scope, spec) if strict else list(spec.secret_names)
    issues += check_secrets(values, spec.secrets, secret_names)

    # 6. 互斥槽位（先校验槽位成员引用有效，再查成员冲突）
    issues += check_slot_members(spec.slots, set(cfg))
    active = (active_names | set(targets or [])) if strict else active_names
    issues += check_slots(spec.slots, active, strict=strict)

    # 7. 镜像与匿名卷（批量 inspect 一次拿到全部镜像 VOLUME，避免逐服务起子进程）
    vol_scope = [s for s in scope if s in cfg]
    imgs = {s: str(cfg[s].get("image", "")) for s in vol_scope}
    issues += check_images(imgs)
    issues += check_anonymous_volumes(
        {s: cfg[s] for s in vol_scope}, docker.image_volumes_batch(list(imgs.values()))
    )

    # 8. 端口与内存（--force 只跳过这两项）
    if not force:
        # doctor 只检查活跃容器的端口冲突（未启动的可选 profile 服务端口被本机其它进程占用属正常）
        check_svcs = scope if strict else sorted(active_names)
        hints = port_var_hints(raw, check_svcs)
        bindings: list[tuple[str, int, str]] = []
        for s in check_svcs:
            for p in cfg[s].get("ports") or []:
                pub = str(p.get("published") or "")
                target = int(p.get("target", 0))
                if pub.isdigit() and int(pub) > 0 and target > 0:
                    bindings.append((s, int(pub), hints.get((s, target), "")))

        try:
            published = docker.published_ports()
        except DevError as exc:
            issues.append(
                Issue(
                    "FAIL",
                    f"无法读取 Docker 端口映射，端口冲突检查已中止：{exc}",
                    "确认 Docker daemon 正常后重试；状态未知时不放行端口冲突检查",
                )
            )
        else:
            docker_owners = docker_owner_map(published)
            owned = project_owned_ports(published, running_map, docker.project_name())

            listeners = docker.port_listeners()
            candidate_ports = {b[1] for b in bindings}
            connectable_ports = {
                p for p in candidate_ports if p not in owned and docker.port_connectable(p)
            }
            busy = external_busy_ports(
                candidate_ports, bind_addr, listeners, docker_owners, owned, connectable_ports
            )
            all_taken = set(listeners or {}) | set(docker_owners) | set(owned) | connectable_ports
            issues += check_ports(bindings, busy, owned, taken=all_taken)

        budget_svcs = (active_names | set(scope)) if strict else active_names
        svc_mem = {s: int(cfg[s].get("mem_limit") or 0) for s in budget_svcs}
        issues += check_memory(svc_mem, mem_total)

    # 9. Nacos 端口偏移提示（不注入派生环境变量，避免污染 compose config-hash）
    nacos_check = (not strict) or ("nacos" in (targets or []))
    if nacos_check:
        try:
            hp, gp = (
                int(values.get("NACOS_PORT") or "8848"),
                int(values.get("NACOS_GRPC_PORT") or "9848"),
            )
            if gp != hp + 1000:
                issues.append(
                    Issue(
                        "WARN",
                        f"Nacos 端口 {hp} 与 gRPC 端口 {gp} 不满足 +1000 默认约定",
                        f"若未特意自定义，建议在 .env 设置 NACOS_GRPC_PORT={hp + 1000}",
                    )
                )
        except ValueError:
            pass

    # 10. doctor 附加：MySQL 实际凭据一致性、RocketMQ 广播地址可解析性
    if not strict:
        if "mysql" in active_names and values.get("MYSQL_ROOT_PASSWORD"):
            cname = running_map["mysql"]["name"]
            ok = docker.mysql_auth_ok(cname, values["MYSQL_ROOT_PASSWORD"])
            if ok is False:
                issues.append(
                    Issue(
                        "WARN",
                        "运行中的 MySQL 实际 root 密码与 .env 中 MYSQL_ROOT_PASSWORD 不一致",
                        "若不需要保留本地数据：./dev down 后删除 mysql-data 卷（docker volume rm dev-infra_mysql-data），"
                        "再用 ./dev init --force --rotate 生成新密码并 ./dev up mysql",
                    )
                )
        # 仅显式配置了 ROCKETMQ_HOST 或 broker 正在运行才检查解析（默认 host.docker.internal 宿主不必可解析）
        rmq_explicit = bool(os.environ.get("ROCKETMQ_HOST") or dotenv.get("ROCKETMQ_HOST"))
        if (rmq_explicit or "rocketmq-broker" in active_names) and rmq_host:
            if not docker.host_resolvable(rmq_host):
                issues.append(
                    Issue(
                        "WARN",
                        f"宿主机无法解析 ROCKETMQ_HOST={rmq_host}",
                        "在 /etc/hosts 添加解析记录，或将 ROCKETMQ_HOST 改为宿主机 LAN IP",
                    )
                )

    return issues


def format_issues(issues: list[Issue]) -> str:
    lines: list[str] = []
    for i in issues:
        icon = "❌" if i.level == "FAIL" else "⚠️ "
        lines.append(f"{icon} {i.message}")
        if i.fix:
            lines.append(f"   建议：{i.fix}")
    return "\n".join(lines)
