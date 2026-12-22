"""策略检查与启动前校验。"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import re
import socket
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from .catalog import Catalog
from .docker_cli import (
    DOCKER_PROXY_HINTS,
    compose_version,
    docker_container_for_port,
    docker_mem_total,
    list_listeners,
    project_owned_ports,
    running_services,
    socket_listener,
)
from .envfile import SENSITIVE_NAME, Env, parse_env_file
from .facts import (
    MIN_COMPOSE,
    MIN_PYTHON,
    MEMORY_RATIO,
    Facts,
    format_memory,
)

MIN_SECRET_LEN = 12
WEAK_WORDS = {"123456", "password", "admin", "root", "secret", "changeme"}
KNOWN_DEFAULTS = {
    "serveridentity", "security", "nacos", "identity", "default",
    "secretkey012345678901234567890123456789012345678901234567890123456789",
    "minioadmin", "minio123456", "rustfsadmin", "rustfs123456",
    "admin", "root", "guest", "changeme", "password", "123456",
}
_URL_SAFE_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
_DIGITS_RE = re.compile(r"\d+")
# RFC 主机名/IPv4 形态，validate_infra_host / validate_rocketmq_host 共用
_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


@dataclass
class CheckResult:
    name: str
    status: str          # PASS / WARN / FAIL / INFO
    message: str
    fix: str = ""


def parse_version(text: str | None) -> tuple[int, ...]:
    if not text:
        return ()
    return tuple(int(m.group(0)) for m in _DIGITS_RE.finditer(text))[:3]


def compose_version_ok(version: str | None) -> bool:
    parsed = parse_version(version)
    if len(parsed) < 2:
        return False
    if parsed[0] >= 3:
        return True
    return (parsed[0], parsed[1]) >= MIN_COMPOSE


def check_runtime(mem_total: int | None = None,
                  version: str | None = None) -> list[CheckResult]:
    results: list[CheckResult] = []
    if sys.version_info >= MIN_PYTHON:
        results.append(CheckResult("Python", "PASS", sys.version.split()[0]))
    else:
        results.append(CheckResult(
            "Python", "FAIL",
            f"需要 Python >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}，当前 {sys.version.split()[0]}",
            "安装 Python 3.11+ 后重试"))
    mem = docker_mem_total() if mem_total is None else mem_total
    if mem is None:
        results.append(CheckResult("Docker daemon", "FAIL", "无法连接 Docker daemon",
                                   "启动 Docker Desktop / Kiri 后重试"))
    else:
        results.append(CheckResult("Docker daemon", "PASS",
                                   f"可达，VM 内存 {format_memory(mem)}"))
    ver = compose_version() if version is None else version
    if compose_version_ok(ver):
        results.append(CheckResult("Docker Compose", "PASS", ver or ""))
    else:
        results.append(CheckResult(
            "Docker Compose", "FAIL",
            f"需要 >= {MIN_COMPOSE[0]}.{MIN_COMPOSE[1]}，当前 {ver or '未安装'}",
            "升级 Docker Compose 后重试"))
    return results


def _weak_reason(value: str, name: str = "") -> str | None:
    low = value.lower()
    if "change-me" in low or "changeme" in low:
        return "仍是模板占位符"
    if low in KNOWN_DEFAULTS:
        return f"是公知默认值 {value!r}"
    if len(value) < MIN_SECRET_LEN:
        return f"长度不足 {MIN_SECRET_LEN} 位"
    if value.isdigit():
        return "纯数字"
    if len(set(value)) < 6:
        return "字符种类过少"
    for word in sorted(WEAK_WORDS):
        if word in low:
            return f"包含常见弱口令片段 {word!r}"
    if name == "NACOS_AUTH_TOKEN":
        try:
            decoded = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            return "不是合法 Base64（Nacos token 要求 Base64 且 >=32 字节）"
        if len(decoded) < 32:
            return "解码后不足 32 字节（Nacos token 要求 >=32 字节）"
    if name == "MONGO_ROOT_PASSWORD" and not _URL_SAFE_RE.match(value):
        return "含 URL 特殊字符，会破坏 mongo-express 连接串"
    return None


def validate_host_value(name: str, value: str) -> str | None:
    """主机名/IPv4 变量校验（INFRA_HOST / ROCKETMQ_HOST 共用）。"""
    if not value:
        return None
    if len(value) > 253 or not _HOSTNAME_RE.match(value):
        return f"{name} 必须是合法主机名或 IPv4（不能包含空白、/、|、&、: 等字符）"
    try:
        _ = ipaddress.IPv4Address(value)
    except ValueError:
        # 主机名标签不能以 '-' 开头/结尾，且不允许 '..'。
        if ".." in value or any(label.startswith("-") or label.endswith("-")
                                for label in value.split(".")):
            return f"{name} 主机名格式非法"
    return None


def validate_infra_host(value: str) -> str | None:
    """INFRA_HOST 不是合法主机名/IPv4 时返回错误信息。"""
    return validate_host_value("INFRA_HOST", value)


def validate_rocketmq_host(value: str) -> str | None:
    """ROCKETMQ_HOST 不是合法主机名/IPv4 时返回错误信息。"""
    return validate_host_value("ROCKETMQ_HOST", value)


def validate_bind_addr(value: str) -> str | None:
    """BIND_ADDR 只接受 IPv4（Compose 端口语法不接受主机名/localhost）。"""
    if not value:
        return None
    try:
        _ = ipaddress.IPv4Address(value)
    except ValueError:
        return "BIND_ADDR 必须是 IPv4 地址（如 127.0.0.1、0.0.0.0）"
    return None


def is_loopback_bind(value: str) -> bool:
    try:
        return ipaddress.IPv4Address(value).is_loopback
    except ValueError:
        return False


def _is_loopback_host(value: str) -> bool:
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def host_env_errors(env: Env) -> list[str]:
    """在调用 docker compose config 之前校验主机/绑定类变量。"""
    errors: list[str] = []
    for name, validator in (
        ("BIND_ADDR", validate_bind_addr),
        ("INFRA_HOST", validate_infra_host),
        ("ROCKETMQ_HOST", validate_rocketmq_host),
    ):
        value = env.get(name) or ""
        err = validator(value)
        if err:
            errors.append(err)
    return errors


def _check_example_template(root: Path, required: dict[str, str],
                            ) -> CheckResult | None:
    """校验 .env.example 覆盖全部必填密钥。"""
    example_path = Path(root) / ".env.example"
    if not example_path.is_file():
        return CheckResult(".env.example", "FAIL", "缺少 .env.example",
                           "恢复只列必填密钥的模板文件")
    example_keys = set(parse_env_file(example_path))
    missing_example = sorted(set(required) - example_keys)
    if missing_example:
        return CheckResult(
            ".env.example", "WARN",
            f"模板缺少必填变量：{', '.join(missing_example)}",
            "在 .env.example 中补充对应说明与占位值")
    return CheckResult(".env.example", "PASS",
                       f"覆盖全部 {len(required)} 项必填密钥")


def _check_env_file_permissions(path: Path) -> CheckResult:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        return CheckResult(".env 权限", "FAIL", f"权限过宽：{oct(mode)}",
                           "chmod 600 .env")
    return CheckResult(".env 权限", "PASS", oct(mode))


def _check_required_secrets(env: Env, required: dict[str, str],
                            ) -> CheckResult | None:
    """逐项检查必填密钥：缺失与弱值合并为一条结果。"""
    missing: list[str] = []
    weak: list[str] = []
    for name in sorted(required):
        value = env.get(name)
        if value is None or value == "":
            missing.append(name)
            continue
        reason = _weak_reason(value, name)
        if reason:
            weak.append(f"{name}（{reason}）")
    if missing:
        return CheckResult(
            "必填密钥", "FAIL", f"缺少 {len(missing)} 项：{', '.join(missing)}",
            "运行 ./dev init（已有 .env 时按提示补齐）")
    if weak:
        return CheckResult(
            "密钥强度", "FAIL", f"弱密钥：{'; '.join(weak)}",
            "改成强随机串（openssl rand -hex 24）并同步更新对应服务密码")
    return CheckResult("必填密钥", "PASS",
                       f"{len(required)} 项齐全且非弱值")


def _check_compose_variable_hygiene(env: Env, facts: Facts,
                                    ) -> list[CheckResult]:
    """compose 变量视角：敏感默认值、未强制必填、多余键、项目名覆盖。"""
    results: list[CheckResult] = []

    weak_defaults = sorted(
        name for name, ref in facts.variables.items()
        if ref.kind == "default" and SENSITIVE_NAME.search(name))
    if weak_defaults:
        results.append(CheckResult(
            "敏感默认值", "WARN",
            f"compose 中这些敏感变量仍带默认值：{', '.join(weak_defaults)}",
            "改成 ${VAR:?提示} 强制在 .env 中显式设置"))

    sensitive_plain = sorted(
        name for name, ref in facts.variables.items()
        if ref.kind == "plain" and SENSITIVE_NAME.search(name))
    if sensitive_plain:
        results.append(CheckResult(
            "敏感变量强制", "WARN",
            f"compose 中这些敏感变量未用 :? 强制必填：{', '.join(sensitive_plain)}",
            "改成 ${VAR:?提示}，./dev env 仍会按名称脱敏"))

    known = set(facts.variables)
    unknown = sorted(set(env.file_values) - known)
    if unknown:
        results.append(CheckResult(".env 多余键", "WARN",
                                   f"compose.yaml 未引用：{', '.join(unknown)}",
                                   "确认无用后可删除"))

    project_name_sources: list[str] = []
    if "COMPOSE_PROJECT_NAME" in env.file_values:
        project_name_sources.append(".env")
    if "COMPOSE_PROJECT_NAME" in env.process_values:
        project_name_sources.append("进程环境")
    if project_name_sources:
        results.append(CheckResult(
            "项目名覆盖", "WARN",
            (f"{'/'.join(project_name_sources)} 设置了 COMPOSE_PROJECT_NAME，"
             "会覆盖 compose.yaml 的 name 并改变卷前缀"),
            "删除该变量，项目名由 compose.yaml 顶层 name 决定"))

    overridden = sorted(
        name for name in known
        if name in env.file_values
        and facts.variables[name].kind == "default"
        and env.file_values[name] != facts.variables[name].value)
    if overridden:
        results.append(CheckResult(
            "环境覆盖", "INFO",
            (f"{len(overridden)} 个变量由 .env 覆盖了 compose 默认值："
             f"{', '.join(overridden)}")))
    return results


def _check_bind_and_host(env: Env) -> list[CheckResult]:
    """BIND_ADDR、INFRA_HOST、ROCKETMQ_HOST 的合法性及组合暴露面提示。"""
    results: list[CheckResult] = []
    bind = env.get("BIND_ADDR") or ""
    bind_err = validate_bind_addr(bind)
    bind_ok = bool(bind) and not bind_err
    if bind_err:
        results.append(CheckResult("BIND_ADDR", "FAIL", bind_err,
                                   "改成 127.0.0.1（仅本机）或 0.0.0.0（局域网）"))
    elif bind_ok and not is_loopback_bind(bind):
        results.append(CheckResult(
            "端口绑定", "WARN",
            f"BIND_ADDR={bind}：数据库与管理台将暴露到非回环网卡",
            "仅在本机使用时改为 127.0.0.1；共享时确认防火墙与访问控制"))

    infra = env.get("INFRA_HOST") or ""
    infra_err = validate_infra_host(infra)
    if infra_err:
        results.append(CheckResult("INFRA_HOST", "FAIL", infra_err,
                                   "设为宿主机 LAN IP（如 192.168.1.100）或删除"))
    elif infra and (not bind or is_loopback_bind(bind)):
        results.append(CheckResult(
            "局域网地址", "WARN",
            f"已设置 INFRA_HOST={infra}，但端口仍只绑定回环地址",
            "局域网访问需同时设置 BIND_ADDR=0.0.0.0 并 ./dev up 重建容器"))
    elif bind_ok and not is_loopback_bind(bind) and (
            not infra or _is_loopback_host(infra)):
        results.append(CheckResult(
            "局域网地址", "WARN",
            (f"BIND_ADDR={bind} 已暴露到非回环网卡，但 INFRA_HOST 仍为 "
             f"{infra or '默认 localhost'}，Kafka/RocketMQ 广播地址仍是回环"),
            "局域网访问请同时设置 INFRA_HOST=<宿主机 LAN IP>"))

    rmq = env.get("ROCKETMQ_HOST") or ""
    rmq_err = validate_rocketmq_host(rmq)
    if rmq_err:
        results.append(CheckResult("ROCKETMQ_HOST", "FAIL", rmq_err,
                                   ("设为宿主机可解析的地址，或删除使用默认 "
                                    "host.docker.internal")))
    elif rmq and _is_loopback_host(rmq):
        results.append(CheckResult(
            "ROCKETMQ_HOST", "WARN",
            f"ROCKETMQ_HOST={rmq}：容器内 rocketmq-dashboard 无法访问 broker",
            ("删除以使用默认 host.docker.internal，并在宿主机 /etc/hosts 添加 "
             "127.0.0.1 host.docker.internal；或设为宿主机 LAN IP 且 BIND_ADDR=0.0.0.0")))
    return results


def check_rocketmq_host(env: Env, running: list[str] | None = None
                        ) -> list[CheckResult]:
    """宿主机能否解析 RocketMQ broker 广播地址（显式设置或 broker 运行时检查）。"""
    explicit = bool(env.get("ROCKETMQ_HOST"))
    broker_running = running is not None and "rocketmq-broker" in running
    if not explicit and not broker_running:
        return []
    host = env.get("ROCKETMQ_HOST") or "host.docker.internal"
    try:
        _ = socket.getaddrinfo(host, None)
    except OSError:
        return [CheckResult(
            "RocketMQ 地址", "WARN",
            f"宿主机无法解析 {host}，宿主机上的 Java 客户端连不上 broker",
            ("在宿主机 /etc/hosts 添加 127.0.0.1 host.docker.internal；"
             "或设置 ROCKETMQ_HOST=<宿主机 LAN IP> 并 BIND_ADDR=0.0.0.0"))]
    return [CheckResult("RocketMQ 地址", "PASS", f"宿主机可解析 {host}")]


def check_env_file(root: Path, env: Env, facts: Facts) -> list[CheckResult]:
    results: list[CheckResult] = []
    required = facts.required
    if not required:
        return [CheckResult(".env.example", "FAIL", "缺少必填密钥模板或模板为空",
                            "恢复 .env.example（只列必填密钥）")]

    example = _check_example_template(root, required)
    if example:
        results.append(example)

    path = Path(root) / ".env"
    if not path.is_file():
        results.append(CheckResult(".env", "FAIL", "缺少 .env",
                                   "运行 ./dev init 生成（随机密钥，0600）"))
    else:
        results.append(_check_env_file_permissions(path))
        if env.parse_issues:
            results.append(CheckResult(
                ".env 格式", "WARN",
                f"发现 {len(env.parse_issues)} 处解析问题："
                + "；".join(env.parse_issues[:3]),
                "检查 .env 引号、转义与 '=' 语法"))
        secret = _check_required_secrets(env, required)
        if secret:
            results.append(secret)

    results += _check_compose_variable_hygiene(env, facts)
    results += _check_bind_and_host(env)
    return results


def check_invariants(facts: Facts) -> list[CheckResult]:
    failures: list[CheckResult] = []
    for name, svc in sorted(facts.services.items()):
        if len(svc.profiles) > 1:
            failures.append(CheckResult(
                f"服务 {name}", "FAIL",
                f"写了多个 profile：{list(svc.profiles)}（约定每个服务只写一个）",
                "只保留一个 profile，分组以它为准"))
        if not svc.image:
            failures.append(CheckResult(f"服务 {name}", "FAIL", "缺少 image",
                                        "在 compose.yaml 中补充 image"))
        if svc.memory <= 0:
            failures.append(CheckResult(
                f"服务 {name}", "FAIL", "缺少或非法 mem_limit",
                "补充 mem_limit，内存预算检查才能生效"))
        if not svc.has_healthcheck:
            failures.append(CheckResult(
                f"服务 {name}", "FAIL", "缺少 healthcheck",
                "补充 healthcheck，或显式写 healthcheck: {disable: true}"))
        if not svc.has_logging:
            failures.append(CheckResult(
                f"服务 {name}", "FAIL", "缺少 logging 轮转配置",
                "加上 logging: *common-logging 防止日志撑爆磁盘"))
    if failures:
        return failures
    return [CheckResult("compose 约定", "PASS",
                        f"{len(facts.services)} 个服务均满足 profile/mem_limit/healthcheck/logging 约定")]


def catalog_issues(catalog: Catalog, facts: Facts) -> list[CheckResult]:
    failures: list[CheckResult] = []
    for name in sorted(set(catalog.services) - set(facts.services)):
        failures.append(CheckResult(
            f"catalog {name}", "FAIL", "catalog.toml 登记了 compose 中不存在的服务",
            "删除该项或同步 compose.yaml"))
    missing = sorted(set(facts.services) - set(catalog.services))
    if missing:
        failures.append(CheckResult(
            "catalog 覆盖", "WARN",
            f"以下服务未在 catalog.toml 登记展示元数据：{', '.join(missing)}",
            "补充 URI/UI 或空表 [services.<name>]"))
    for name, meta in sorted(catalog.services.items()):
        svc = facts.services.get(name)
        if svc is None:
            continue
        if meta.uri:
            if meta.uri_container_port is not None:
                found = svc.find_port(container=meta.uri_container_port) is not None
                target = f"container {meta.uri_container_port}"
            elif meta.uri_port_var:
                found = svc.find_port(host_var=meta.uri_port_var) is not None
                target = meta.uri_port_var
            else:
                found = bool(svc.ports)
                target = "ports"
            if not found:
                failures.append(CheckResult(
                    f"catalog {name}", "FAIL",
                    f"URI 端口 {target} 在 compose 中不存在",
                    "修正 catalog.toml 的 uri_port_var/uri_container_port"))
        if meta.ui is not None:
            if svc.find_port(host_var=meta.ui.port_var) is None:
                failures.append(CheckResult(
                    f"catalog {name}", "FAIL",
                    f"UI 端口变量 {meta.ui.port_var} 不在 compose 端口映射中",
                    "修正 catalog.toml 的 ui.port_var"))
    for group, names in sorted(catalog.conflicts.items()):
        for name in names:
            if name not in facts.services:
                failures.append(CheckResult(
                    f"catalog 互斥组 {group}", "FAIL",
                    f"引用了不存在的服务 {name}", "修正 catalog.toml"))
    for name in sorted(catalog.allow_latest):
        if name not in facts.services:
            failures.append(CheckResult(
                "catalog allow_latest", "FAIL",
                f"引用了不存在的服务 {name}", "修正 catalog.toml"))
    if failures:
        return failures
    return [CheckResult("catalog", "PASS",
                        f"元数据覆盖 {len(catalog.services)} 个服务且与 compose 一致")]


def conflict_errors(catalog: Catalog, selected: list[str]) -> list[str]:
    errors: list[str] = []
    chosen = set(selected)
    for group, names in sorted(catalog.conflicts.items()):
        hit = [n for n in names if n in chosen]
        if len(hit) > 1:
            errors.append(f"互斥冲突：{' 与 '.join(hit)} 同属互斥组 {group}，不能同时启动")
    return errors


def check_ports(facts: Facts, services: list[str] | None = None,
                listeners: dict[int, tuple[str, str]] | None = None) -> list[CheckResult]:
    names = services if services is not None else sorted(facts.services)
    failures: list[CheckResult] = []
    owners: dict[int, list[tuple[str, str]]] = {}
    for name in names:
        for port in facts.services[name].ports:
            owners.setdefault(port.host, []).append((name, port.host_var))
    for host, items in sorted(owners.items()):
        if len(items) > 1:
            detail = "、".join(
                f"{n}" + (f"（{v}）" if v else "（固定端口）") for n, v in items)
            failures.append(CheckResult(
                f"端口 {host}", "FAIL",
                f"宿主机端口 {host} 被本项目多个服务映射：{detail}",
                "在 .env 里给这些服务设置不同的 *_PORT"))
    owned = project_owned_ports(facts.project)
    if listeners is None:
        listeners = list_listeners()
    checked = 0
    for name in names:
        for port in facts.services[name].ports:
            checked += 1
            if port.host in owned:
                if owned[port.host] == name:
                    continue
                failures.append(CheckResult(
                    f"端口 {name}:{port.host}", "FAIL",
                    f"宿主机端口 {port.host} 已被本项目服务 {owned[port.host]} 占用",
                    "检查 .env 中对应 *_PORT 变量是否重复"))
                continue
            listener = listeners.get(port.host) if listeners is not None \
                else socket_listener(port.host)
            if listener is None:
                continue
            cmd, pid = listener
            if any(h in cmd.lower() for h in DOCKER_PROXY_HINTS):
                owner = docker_container_for_port(port.host) or "其他 Docker 容器"
            else:
                owner = f"进程 {cmd}" + (f"（pid {pid}）" if pid else "")
            fix = (f"在 .env 中设置 {port.host_var} 为其他端口" if port.host_var
                   else "该端口固定不可覆盖，需停止占用进程")
            failures.append(CheckResult(
                f"端口 {name}:{port.host}", "FAIL",
                f"宿主机端口 {port.host} 已被{owner}占用", fix))
    if failures:
        return failures
    return [CheckResult("端口", "PASS", f"无冲突（检查 {checked} 个端口）")]


def _unpinned(image: str) -> bool:
    last = image.rsplit("/", 1)[-1]
    return ":" not in last or image.endswith(":latest")


def check_images(facts: Facts, catalog: Catalog,
                 selected: list[str] | None = None) -> list[CheckResult]:
    names = selected if selected is not None else sorted(facts.services)
    unpinned = [name for name in names
                if _unpinned(str(facts.services[name].image))]
    bad = [name for name in unpinned if name not in catalog.allow_latest]
    if bad:
        exempt = [n for n in unpinned if n in catalog.allow_latest]
        extra = f"（豁免：{', '.join(exempt)}）" if exempt else ""
        return [CheckResult("镜像版本", "FAIL",
                            f"禁止 latest / 无 tag：{', '.join(bad)}{extra}",
                            ("在 compose.yaml 中钉到具体版本，"
                             "或在 catalog.toml 的 allow_latest 中登记"))]
    return [CheckResult("镜像版本", "PASS",
                        f"无违规 latest（豁免：{', '.join(unpinned) or '无'}）")]


def check_memory(facts: Facts, selected: list[str] | None = None,
                 mem_total: int | None = None) -> list[CheckResult]:
    if mem_total is None:
        mem_total = docker_mem_total()
    if mem_total is None:
        return [CheckResult("内存预算", "FAIL", "无法获取 Docker VM 内存",
                            "确认 Docker daemon 可达")]
    budget = int(mem_total * MEMORY_RATIO)
    running = [s for s in running_services(facts.project) if s in facts.services]
    target = list(dict.fromkeys(running + list(selected or [])))
    used = sum(facts.services[s].memory for s in target)
    detail = ", ".join(f"{s}={facts.services[s].memory_label}" for s in target) or "无"
    if used > budget:
        lines = [
            (f"内存预算超限：合计 {format_memory(used)} > 预算 {format_memory(budget)}"
             f"（VM {format_memory(mem_total)} × {MEMORY_RATIO}）"),
            f"  当前运行：{', '.join(running) or '无'}",
            f"  本次选择：{', '.join(selected or []) or '无'}",
            f"  明细：{detail}",
            "  建议：改用单个服务（如 ./dev up kafka kafka-ui）或先 ./dev down；--force 可越过检查",
        ]
        return [CheckResult("内存预算", "FAIL", "\n".join(lines),
                            "减少选择或先 ./dev down")]
    return [CheckResult("内存预算", "PASS",
                        (f"已用/计划 {format_memory(used)} ≤ 预算 {format_memory(budget)}"
                         f"（{detail}）"))]


def _failures(results: list[CheckResult]) -> list[str]:
    return [
        f"{res.name}: {res.message}" + (f"（{res.fix}）" if res.fix else "")
        for res in results if res.status == "FAIL"]


def preflight_up(root: Path, facts: Facts, env: Env, catalog: Catalog,
                 selected: list[str], force: bool = False) -> list[str]:
    errors = _failures(check_runtime())
    errors += _failures(check_env_file(root, env, facts))
    errors += _failures(check_invariants(facts))
    errors += _failures(catalog_issues(catalog, facts))
    errors += _failures(check_images(facts, catalog, selected))
    if force:
        return errors
    errors += _failures(check_ports(facts, selected))
    errors += _failures(check_memory(facts, selected))
    return errors

