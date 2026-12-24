"""声明式策略规则实现（纯函数，零 IO）：每条规则只消费收窄后的 RuleView，直接构造带文案的 Finding。"""

from __future__ import annotations

from .models import (
    MEMORY_RATIO,
    MIN_COMPOSE,
    MIN_PYTHON,
    Finding,
    format_memory,
)
from .policy_types import RuleView
from .settings import (
    SENSITIVE_NAME,
    is_loopback_host,
    is_loopback_ip,
    is_unpinned_image,
    validate_bind_addr,
    validate_host_value,
    weak_secret_reason,
)
from .values import Severity, VarKind

DOCKER_PROXY_HINTS = ("com.docke", "docker", "vpnkit", "kiri")


def _f(
    code: str,
    severity: Severity,
    title: str,
    message: str,
    *,
    fix: str = "",
    subject: str = "",
) -> Finding:
    return Finding(
        code=code, severity=severity, title=title, message=message, subject=subject, fix=fix
    )


# ==================== 内部小工具 ====================


def _effective_setting(view: RuleView, key: str) -> str:
    vspec = view.spec.vars.get(key)
    default = vspec.default if vspec else ""
    return view.settings.get(key, default)


def _secret_value(view: RuleView, key: str) -> str:
    sec = view.settings.get_secret(key)
    if sec is not None:
        return sec.expose()
    vspec = view.spec.vars.get(key)
    return vspec.default if vspec else ""


# ==================== 各规则纯函数（输入已收窄的 RuleView） ====================


def check_runtime(v: RuleView) -> list[Finding]:
    rt = v.runtime
    out: list[Finding] = []
    if rt.python_ok:
        out.append(_f("python.ok", Severity.PASS, "Python", rt.python_version))
    else:
        out.append(
            _f(
                "python.bad",
                Severity.FAIL,
                "Python",
                f"需要 Python >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}，当前 {rt.python_version}",
                fix="安装 Python 3.11+ 后重试",
            )
        )
    if rt.docker_mem_total is None:
        out.append(
            _f(
                "docker.down",
                Severity.FAIL,
                "Docker daemon",
                "无法连接 Docker daemon",
                fix="启动 Docker Desktop / Kiri 后重试",
            )
        )
    else:
        out.append(
            _f(
                "docker.ok",
                Severity.PASS,
                "Docker daemon",
                f"可达，VM 内存 {format_memory(rt.docker_mem_total)}",
            )
        )
    if rt.compose_version_ok:
        out.append(
            _f("compose.version_ok", Severity.PASS, "Docker Compose", rt.compose_version or "")
        )
    else:
        out.append(
            _f(
                "compose.version_bad",
                Severity.FAIL,
                "Docker Compose",
                f"需要 >= {MIN_COMPOSE[0]}.{MIN_COMPOSE[1]}，当前 {rt.compose_version or '未安装'}",
                fix="升级 Docker Compose 后重试",
            )
        )
    return out


def check_compose_model(v: RuleView) -> list[Finding]:
    if not v.model_error:
        return [_f("model.ok", Severity.PASS, "compose 配置", f"{len(v.model.services)} 个服务")]
    return [
        _f(
            "model.invalid",
            Severity.FAIL,
            "compose 配置",
            "无法读取 compose 配置" + (f"\n根因：{v.model_error}" if v.model_error else ""),
            fix="确认 docker 命令可用、compose.yaml 与 .env 端口/BIND_ADDR 合法",
        )
    ]


def check_env_files(v: RuleView) -> list[Finding]:
    spec, files = v.spec, v.files
    out: list[Finding] = []
    missing_ex = sorted(set(spec.secret_names) - files.example_keys)
    if not files.example_exists:
        out.append(
            _f(
                "env.example_missing",
                Severity.FAIL,
                ".env.example",
                "缺少 .env.example",
                fix="运行 ./dev init --example 重新生成模板",
            )
        )
    elif missing_ex:
        out.append(
            _f(
                "env.example_incomplete",
                Severity.FAIL,
                ".env.example",
                f"模板缺少密钥变量：{', '.join(missing_ex)}",
                fix="运行 ./dev init --example 同步模板",
            )
        )
    else:
        out.append(
            _f(
                "env.example_ok",
                Severity.PASS,
                ".env.example",
                f"覆盖全部 {len(spec.secret_names)} 项密钥变量",
            )
        )

    if not files.dotenv_exists:
        out.append(
            _f(
                "dotenv.missing",
                Severity.FAIL,
                ".env",
                "缺少 .env",
                fix="运行 ./dev init 生成（随机密钥，0600）",
            )
        )
    elif files.dotenv_mode is None or (files.dotenv_mode & 0o077):
        out.append(
            _f(
                "dotenv.perm_wide",
                Severity.FAIL,
                ".env 权限",
                f"权限过宽：{oct(files.dotenv_mode or 0)}",
                fix="chmod 600 .env",
            )
        )
    else:
        out.append(_f("dotenv.perm_ok", Severity.PASS, ".env 权限", oct(files.dotenv_mode)))
    return out


def check_secrets(v: RuleView) -> list[Finding]:
    targets = (
        v.spec.required_secrets_for(v.targets) if v.is_preflight else list(v.spec.secret_names)
    )
    if not targets:
        return []
    missing: list[str] = []
    weak: list[str] = []
    for name in targets:
        vspec = v.spec.vars[name]
        value = _secret_value(v, name)
        if not value:
            missing.append(name)
            continue
        reason = weak_secret_reason(value, vspec)
        if reason:
            weak.append(f"{name}（{reason}）")

    scope_label = "本次服务所需" if v.is_preflight else ""
    title = "服务所需密钥" if v.is_preflight else "必填密钥"
    out: list[Finding] = []
    if missing:
        fix = (
            "运行 ./dev init 生成完整 .env（不要用占位密码启动）"
            if not v.files.dotenv_exists
            else f"在 .env 中补齐 {', '.join(missing)}，或运行 ./dev init --force 补齐缺失项"
        )
        out.append(
            _f(
                "secret.missing",
                Severity.FAIL,
                title,
                f"{scope_label}缺少 {len(missing)} 项密钥：{', '.join(missing)}",
                fix=fix,
            )
        )
    if weak:
        out.append(
            _f(
                "secret.strength",
                Severity.FAIL,
                "密钥强度",
                "弱密钥：" + "; ".join(weak),
                fix="手动改为强随机串；MySQL 在线改密推荐 ./dev rotate-secret mysql"
                + "（init --force --rotate-secrets 仅重写 .env 文件，不改库内密码）",
            )
        )
    if not out:
        out.append(
            _f(
                "secret.ok",
                Severity.PASS,
                title,
                f"{scope_label}{len(targets)} 项密钥齐全且强度合规",
            )
        )
    return out


def check_hosts(v: RuleView) -> list[Finding]:
    out: list[Finding] = []
    bind = _effective_setting(v, "BIND_ADDR")
    bind_err = validate_bind_addr(bind)
    bind_ok = bool(bind) and not bind_err
    if bind_err:
        out.append(
            _f(
                "host.bind_invalid",
                Severity.FAIL,
                "BIND_ADDR",
                bind_err or f"BIND_ADDR={bind} 非法",
                fix="改成 127.0.0.1（仅本机）或 0.0.0.0（局域网）",
                subject=bind,
            )
        )
    elif bind_ok and not is_loopback_ip(bind):
        out.append(
            _f(
                "host.bind_exposed",
                Severity.WARN,
                "端口绑定",
                f"BIND_ADDR={bind}：数据库与管理台将暴露到非回环网卡",
                fix="仅在本机使用时改为 127.0.0.1；共享时确认防火墙与访问控制",
                subject=bind,
            )
        )

    infra = _effective_setting(v, "INFRA_HOST")
    infra_err = validate_host_value("INFRA_HOST", infra)
    if infra_err:
        out.append(
            _f(
                "host.infra_invalid",
                Severity.FAIL,
                "INFRA_HOST",
                infra_err or f"INFRA_HOST={infra} 非法",
                fix="设为宿主机 LAN IP（如 192.168.1.100）或删除",
                subject=infra,
            )
        )
    elif infra and (not bind or is_loopback_ip(bind)) and infra != "localhost":
        out.append(
            _f(
                "host.lan_host_loopback_bind",
                Severity.WARN,
                "局域网地址",
                f"已设置 INFRA_HOST={infra}，但端口仍只绑定回环地址",
                fix="局域网访问需同时设置 BIND_ADDR=0.0.0.0 并 ./dev up 重建容器",
                subject=infra,
            )
        )
    elif bind_ok and not is_loopback_ip(bind) and (not infra or is_loopback_host(infra)):
        out.append(
            _f(
                "host.nonloopback_bind_local_infra",
                Severity.WARN,
                "局域网地址",
                f"BIND_ADDR={bind} 已暴露到非回环网卡，但 INFRA_HOST 仍为 {infra or 'localhost'}",
                fix="局域网访问请同时设置 INFRA_HOST=<宿主机 LAN IP>",
            )
        )

    rmq = _effective_setting(v, "ROCKETMQ_HOST")
    rmq_err = validate_host_value("ROCKETMQ_HOST", rmq)
    if rmq_err:
        out.append(
            _f(
                "host.rmq_invalid",
                Severity.FAIL,
                "ROCKETMQ_HOST",
                rmq_err or f"ROCKETMQ_HOST={rmq} 非法",
                fix="设为宿主机可解析的地址，或删除使用默认 host.docker.internal",
                subject=rmq,
            )
        )
    elif rmq and is_loopback_host(rmq):
        out.append(
            _f(
                "host.rmq_loopback",
                Severity.WARN,
                "ROCKETMQ_HOST",
                f"ROCKETMQ_HOST={rmq}：容器内 rocketmq-dashboard 无法访问 broker",
                fix="删除以使用默认 host.docker.internal，并在宿主机 /etc/hosts 添加 127.0.0.1 host.docker.internal；"
                + "或设为宿主机 LAN IP 且 BIND_ADDR=0.0.0.0",
                subject=rmq,
            )
        )

    env_keys = v.settings.env_file_keys
    in_file = "COMPOSE_PROJECT_NAME" in env_keys
    in_proc = "COMPOSE_PROJECT_NAME" in v.files.process_env_keys
    if in_file or in_proc:
        parts = [name for flag, name in ((in_file, ".env"), (in_proc, "进程环境")) if flag]
        out.append(
            _f(
                "project_name.override",
                Severity.FAIL if v.is_preflight else Severity.WARN,
                "项目名覆盖",
                f"{'/'.join(parts)} 设置了 COMPOSE_PROJECT_NAME，会覆盖 compose.yaml 的 name 并改变卷前缀",
                fix="删除该变量，项目名由 compose.yaml 顶层 name 决定",
            )
        )
    return out


def check_dotenv_hygiene(v: RuleView) -> list[Finding]:
    if not v.files.dotenv_exists:
        return []
    out: list[Finding] = []
    unknown = sorted(v.settings.env_file_keys - set(v.spec.vars))
    if unknown:
        out.append(
            _f(
                "dotenv.unknown_keys",
                Severity.WARN,
                ".env 多余键",
                f"未在 spec.toml 声明：{', '.join(unknown)}",
                fix="确认拼写或删除无用变量",
            )
        )
    sensitive_default = sorted(
        name
        for name, var in v.spec.vars.items()
        if var.kind is VarKind.STRING and SENSITIVE_NAME.search(name) and var.default
    )
    if sensitive_default:
        out.append(
            _f(
                "env.sensitive_default",
                Severity.WARN,
                "敏感默认值",
                f"spec 中声明的敏感字符串带默认值：{', '.join(sensitive_default)}",
                fix="将密码/令牌类变量 kind 设为 secret",
            )
        )
    return out


def check_slots(v: RuleView) -> list[Finding]:
    running = set(v.running_services)
    active_set: set[str] = running | (set(v.targets) if v.is_preflight else set())
    out: list[Finding] = []
    for slot in v.spec.slots.values():
        hits = [m for m in slot.members if m in active_set]
        if len(hits) > 1:
            label_s = f"（{slot.label}）" if slot.label else ""
            sev = Severity.FAIL if v.is_preflight else Severity.WARN
            msg = (
                f"互斥冲突：{' 与 '.join(hits)} 同属槽位 {slot.name}{label_s}，不能同时运行"
                if v.is_preflight
                else f"当前运行的服务中 {' 与 '.join(hits)} 同属互斥槽位 {slot.name}{label_s}"
            )
            fix = (
                "只选择一个实现（对象存储在 minio 与 rustfs 间二选一）"
                if v.is_preflight
                else "停止多余实现：./dev stop <服务>"
            )
            out.append(
                _f(
                    "slot.conflict",
                    sev,
                    f"互斥槽位 {slot.name}",
                    msg,
                    fix=fix,
                    subject=slot.name,
                )
            )
    if not out:
        out.append(_f("slot.ok", Severity.PASS, "互斥槽位", f"{len(v.spec.slots)} 个槽位无冲突"))
    return out


def check_invariants(v: RuleView) -> list[Finding]:
    failures: list[Finding] = []
    messages = {
        "profile": ("写了多个 profile（约定只写一个）", "只保留一个 profile"),
        "image": ("缺少 image", "在 compose.yaml 中补充 image"),
        "mem": ("缺少或非法 mem_limit", "补充 mem_limit，内存预算检查才能生效"),
        "health": ("缺少 healthcheck", "补充 healthcheck，或显式写 healthcheck: {disable: true}"),
        "logging": ("缺少 logging 轮转配置", "加上 logging: *common-logging 防止日志撑爆磁盘"),
    }
    for name in v.targets:
        svc = v.model.services[name]
        bad: list[str] = []
        if len(svc.profiles) > 1:
            bad.append("profile")
        if not svc.image:
            bad.append("image")
        if svc.memory <= 0:
            bad.append("mem")
        if not svc.has_healthcheck:
            bad.append("health")
        if not svc.has_logging:
            bad.append("logging")
        for kind in bad:
            msg, fix = messages[kind]
            if kind == "profile":
                msg = f"写了多个 profile：{list(svc.profiles)}（约定只写一个）"
            failures.append(
                _f("invariant.violation", Severity.FAIL, f"服务 {name}", msg, fix=fix, subject=name)
            )
    if failures:
        return failures
    scope = "全部" if not v.is_preflight else "本次"
    return [
        _f(
            "invariant.ok",
            Severity.PASS,
            "compose 约定",
            f"{scope} {len(v.targets)} 个服务均满足 profile/mem_limit/healthcheck/logging 约定",
        )
    ]


def check_spec_integrity(v: RuleView) -> list[Finding]:
    spec, m = v.spec, v.model
    fails: list[Finding] = []
    extra_meta = sorted(set(spec.services) - set(m.services))
    missing_meta = sorted(set(m.services) - set(spec.services))
    if extra_meta or missing_meta:
        detail: list[str] = []
        if extra_meta:
            detail.append(f"spec 中多余服务：{', '.join(extra_meta)}")
        if missing_meta:
            detail.append(f"未在 spec 登记的服务：{', '.join(missing_meta)}")
        fails.append(
            _f(
                "spec.service_coverage",
                Severity.FAIL,
                "spec 服务覆盖",
                "；".join(detail) or "spec 与 compose 服务清单不一致",
                fix="同步 spec.toml [services.*] 与 compose.yaml",
            )
        )

    for name, sspec in sorted(spec.services.items()):
        svc = m.services.get(name)
        if svc is None:
            continue
        container_ports = {p.container_port for p in svc.ports}
        for ep in sspec.endpoints:
            if ep.container_port not in container_ports:
                fails.append(
                    _f(
                        "spec.endpoint_port",
                        Severity.FAIL,
                        f"spec {name}",
                        f"endpoint 引用的容器端口 {ep.container_port} 不在 compose 端口映射中",
                        fix="修正 spec.toml 的 container_port",
                        subject=name,
                    )
                )
        for sec in sspec.required_secrets:
            vspec = spec.vars.get(sec)
            if vspec is None or not vspec.is_secret:
                fails.append(
                    _f(
                        "spec.secret_ref",
                        Severity.FAIL,
                        f"spec {name}",
                        f"required_secrets 引用了未声明的密钥变量 {sec}",
                        fix="在 spec.toml [vars.*] 中声明该变量（kind = secret）",
                        subject=name,
                    )
                )
        referenced_secrets = sorted(
            var
            for var in svc.referenced_vars
            if (vspec := spec.vars.get(var)) is not None and vspec.is_secret
        )
        missing_required = [sec for sec in referenced_secrets if sec not in sspec.required_secrets]
        if missing_required:
            fails.append(
                _f(
                    "spec.required_secrets",
                    Severity.FAIL,
                    f"spec {name}",
                    f"compose 引用了未列入 required_secrets 的密钥：{', '.join(missing_required)}",
                    fix="在 spec.toml 对应服务下补充 required_secrets（预检按此拦截缺失密钥）",
                    subject=name,
                )
            )
        for off in sspec.port_offsets:
            if off.base not in container_ports or off.target not in container_ports:
                fails.append(
                    _f(
                        "spec.offset_port",
                        Severity.FAIL,
                        f"spec {name}",
                        f"port_offsets 引用的端口 {off.base}/{off.target} 不在 compose 中",
                        fix="修正 spec.toml 的 port_offsets",
                        subject=name,
                    )
                )

    for slot in spec.slots.values():
        if len(set(slot.members)) < 2:
            fails.append(
                _f(
                    "spec.slot",
                    Severity.FAIL,
                    f"互斥槽位 {slot.name}",
                    f"槽位至少需要 2 个不同服务：{', '.join(slot.members)}",
                    fix="补充成员或删除该槽位",
                    subject=slot.name,
                )
            )
        bad = [s for s in slot.members if s not in m.services]
        if bad:
            fails.append(
                _f(
                    "spec.slot",
                    Severity.FAIL,
                    f"互斥槽位 {slot.name}",
                    f"引用了 compose 中不存在的服务：{', '.join(bad)}",
                    fix="修正 spec.toml [slots.*]",
                    subject=slot.name,
                )
            )

    bad_latest = sorted(a for a in spec.allow_latest if a not in m.services)
    if bad_latest:
        fails.append(
            _f(
                "spec.allow_latest",
                Severity.FAIL,
                "allow_latest",
                f"引用了不存在的服务：{', '.join(bad_latest)}",
                fix="修正 spec.toml [allow_latest]",
            )
        )

    referenced = set(m.referenced_vars) - {"COMPOSE_PROJECT_NAME"}
    declared = set(spec.vars)
    undeclared, unused = sorted(referenced - declared), sorted(declared - referenced)
    if undeclared:
        fails.append(
            _f(
                "spec.undeclared_vars",
                Severity.FAIL,
                "compose 未声明变量",
                f"compose.yaml 引用了未在 spec.toml 声明的变量：{', '.join(undeclared)}",
                fix="在 spec.toml [vars.*] 中补充声明，或移除 compose.yaml 中的引用",
            )
        )
    if unused:
        fails.append(
            _f(
                "spec.unused_vars",
                Severity.WARN,
                "spec 冗余变量",
                f"spec.toml 声明了但 compose.yaml 未引用的变量：{', '.join(unused)}",
                fix="确认是否漏写 compose 插值引用，或清理 spec.toml",
            )
        )
    if fails:
        return fails
    return [
        _f(
            "spec.ok",
            Severity.PASS,
            "spec 一致性",
            f"spec.toml 与 compose.yaml 引用一致（{len(m.services)} 个服务）",
        )
    ]


def check_images(v: RuleView) -> list[Finding]:
    unpinned = [n for n in v.targets if is_unpinned_image(v.model.services[n].image)]
    bad = [n for n in unpinned if n not in v.spec.allow_latest]
    exempt = [n for n in unpinned if n in v.spec.allow_latest]
    extra = f"（豁免：{', '.join(exempt)}）" if exempt else ""
    if bad:
        return [
            _f(
                "image.unpinned",
                Severity.FAIL,
                "镜像版本",
                f"禁止 latest / 无 tag：{', '.join(bad)}{extra}",
                fix="在 compose.yaml 中钉到具体版本，或在 spec.toml allow_latest 登记",
            )
        ]
    return [
        _f(
            "image.ok",
            Severity.PASS,
            "镜像版本",
            f"无违规 latest（豁免：{', '.join(exempt) or '无'}）",
        )
    ]


def check_volumes(v: RuleView) -> list[Finding]:
    """避免匿名卷：拦截 compose 显式匿名挂载、镜像 VOLUME 未被命名卷/tmpfs 覆盖，并提示运行中匿名卷。"""
    if v.image_volumes_error:
        return [
            _f(
                "volume.unknown",
                Severity.WARN,
                "数据卷",
                f"无法读取镜像声明的 VOLUME，匿名卷检查未完成：{v.image_volumes_error}",
                fix="确认 Docker daemon 可达后重试 ./dev doctor",
            )
        ]
    out: list[Finding] = []
    for name in v.targets:
        svc = v.model.services[name]
        if svc.anonymous_volumes:
            out.append(
                _f(
                    "volume.anonymous",
                    Severity.FAIL,
                    f"服务 {name}",
                    f"compose.yaml 声明了匿名卷挂载：{', '.join(svc.anonymous_volumes)}，每次启动都会生成新的匿名卷",
                    fix="改为命名卷（volumes: - 名称:/容器路径）或 tmpfs",
                    subject=name,
                )
            )
        image_vols = v.image_volumes.get(svc.image)
        if image_vols is not None:
            uncovered = sorted(p for p in image_vols if p not in svc.mount_targets)
            if uncovered:
                out.append(
                    _f(
                        "volume.anonymous",
                        Severity.FAIL,
                        f"服务 {name}",
                        f"镜像 {svc.image} 声明了 VOLUME，但未用命名卷或 tmpfs 覆盖：{', '.join(uncovered)}，"
                        + "启动时会创建匿名卷",
                        fix="在 compose.yaml 为这些路径挂载命名卷（volumes）或 tmpfs",
                        subject=name,
                    )
                )
        for c in v.containers:
            if c.service == name and c.anonymous_volumes:
                container = f" {c.name}" if c.name else ""
                out.append(
                    _f(
                        "volume.anonymous_runtime",
                        Severity.WARN,
                        f"匿名卷 ({name})",
                        f"运行中容器{container}存在匿名卷挂载：{', '.join(c.anonymous_volumes)}",
                        fix="用命名卷或 tmpfs 覆盖后重建容器，并清理遗留匿名卷（docker volume prune 或 ./dev clean）",
                        subject=name,
                    )
                )
    if not out:
        out.append(
            _f(
                "volume.ok",
                Severity.PASS,
                "数据卷",
                f"检查 {len(v.targets)} 个服务：无匿名卷声明或未覆盖的镜像 VOLUME",
            )
        )
    return out


def _suggest_free_port(base: int, v: RuleView) -> int | None:
    owned = v.project_owned_ports
    net = v.network
    for offset in (10000, 1000, 100, 10, 1):
        cand = base + offset
        if not 1 <= cand <= 65535:
            continue
        if cand in owned or cand in net.extra_busy_ports or cand in net.docker_port_owners:
            continue
        if net.listeners is not None and cand in net.listeners:
            continue
        return cand
    return None


def check_ports(v: RuleView) -> list[Finding]:
    names = v.targets
    out: list[Finding] = []
    owners: dict[int, list[str]] = {}
    for name in names:
        for p in v.model.services[name].ports:
            owners.setdefault(p.host_port, []).append(f"{name}（容器端口 {p.container_port}）")
    for host, items in sorted(owners.items()):
        if len(items) > 1:
            out.append(
                _f(
                    "port.internal_dup",
                    Severity.FAIL,
                    f"端口 {host}",
                    f"宿主机端口 {host} 被本项目多个服务映射：{'、'.join(items)}",
                    fix="在 .env 里给这些服务设置不同的宿主机端口变量",
                    subject=str(host),
                )
            )

    owned = v.project_owned_ports
    checked = 0
    for name in names:
        svc = v.model.services[name]
        for port in svc.ports:
            hp = port.host_port
            checked += 1
            pv = v.model.port_var_for(name, port.container_port)
            var_name = pv.var if pv else ""
            if hp in owned:
                owner_svc = owned[hp]
                if owner_svc == name:
                    continue
                fix = (
                    f"在 .env 中设置 {var_name} 为其他端口"
                    if var_name
                    else "调整 compose 端口映射或停止冲突服务"
                )
                out.append(
                    _f(
                        "port.project_dup",
                        Severity.FAIL,
                        f"端口 {name}:{hp}",
                        f"宿主机端口 {hp} 已被本项目服务 {owner_svc} 占用",
                        fix=fix,
                        subject=f"{name}:{hp}",
                    )
                )
                continue
            listener = v.network.listeners.get(hp) if v.network.listeners is not None else None
            if listener is None:
                if hp in v.network.extra_busy_ports:
                    owner_desc = "其他进程"
                else:
                    continue
            else:
                cmd, pid = listener
                owner_desc = f"进程 {cmd}（pid {pid}）" if pid else f"进程 {cmd}"
            cmd_low = listener[0].lower() if listener else ""
            if any(h in cmd_low for h in DOCKER_PROXY_HINTS) or listener is None:
                owner_desc = v.network.docker_port_owners.get(hp, owner_desc)
            suggestion = _suggest_free_port(hp, v)
            hint = (
                f"例如 {var_name}={suggestion}"
                if isinstance(suggestion, int)
                else f"为 {var_name} 指定其他可用端口"
            )
            fix = (
                f"在 .env 中修改端口后执行 ./dev up（{hint}）"
                if var_name
                else "该端口固定不可覆盖，需停止占用进程"
            )
            out.append(
                _f(
                    "port.external_busy",
                    Severity.FAIL,
                    f"端口 {name}:{hp}",
                    f"宿主机端口 {hp} 已被 {owner_desc} 占用",
                    fix=fix,
                    subject=f"{name}:{hp}",
                )
            )
    if not out:
        out.append(_f("port.ok", Severity.PASS, "端口", f"无冲突（检查 {checked} 个端口）"))
    return out


def check_port_offsets(v: RuleView) -> list[Finding]:
    out: list[Finding] = []
    checked = 0
    for name in v.targets:
        sspec = v.spec.services.get(name)
        if sspec is None:
            continue
        svc = v.model.services[name]
        for off in sspec.port_offsets:
            base_port = svc.port_for_container(off.base)
            target_port = svc.port_for_container(off.target)
            if base_port is None or target_port is None:
                continue
            checked += 1
            expected = base_port.host_port + off.offset
            if target_port.host_port != expected:
                tv = v.model.port_var_for(name, off.target)
                var_name = tv.var if tv else ""
                fix = (
                    f"运行 ./dev doctor --fix-ports（或下次 up 加 --auto-fix-ports）将 {var_name} 自动修正为 {expected}；"
                    + f"若 .env 未设置 {var_name} 则会自动派生，无需手填"
                    if var_name
                    else f"将目标端口调整为 {expected}"
                )
                out.append(
                    _f(
                        "port.offset_mismatch",
                        Severity.WARN,
                        off.label or "端口偏移",
                        f"宿主机端口 {base_port.host_port} 与 {target_port.host_port} "
                        + f"不满足 +{off.offset} 偏移，客户端默认会连接 {expected}",
                        fix=fix,
                        subject=off.label,
                    )
                )
    if out or checked == 0:
        return out
    return [
        _f("port.offset_ok", Severity.PASS, "端口偏移约定", f"{checked} 项声明式端口偏移关系均满足")
    ]


def check_memory(v: RuleView) -> list[Finding]:
    mem_total = v.runtime.docker_mem_total
    if mem_total is None:
        return [
            _f(
                "memory.unavailable",
                Severity.FAIL,
                "内存预算",
                "无法获取 Docker VM 内存",
                fix="确认 Docker daemon 可达",
            )
        ]
    budget = int(mem_total * MEMORY_RATIO)
    running = [s for s in v.running_services if s in v.model.services]
    selected = list(v.targets) if v.is_preflight else []
    target = list(dict.fromkeys(running + selected))
    used = sum(v.model.services[s].memory for s in target)
    detail = ", ".join(f"{s}={v.model.services[s].memory_label}" for s in target) or "无"
    if used > budget:
        msg = "\n".join(
            [
                f"内存预算超限：合计 {format_memory(used)} > 预算 {format_memory(budget)}（VM {format_memory(mem_total)} × 0.9）",
                f"  当前运行：{', '.join(running) or '无'}",
                f"  本次选择：{', '.join(selected) or '无'}",
                f"  明细：{detail}",
                "  建议：改用单个服务（如 ./dev up kafka kafka-ui）或先 ./dev down",
            ]
        )
        fix = (
            "减少选择或先 ./dev down（--force 可跳过端口与内存检查）"
            if v.is_preflight
            else "减少选择或先 ./dev down"
        )
        return [_f("memory.over_budget", Severity.FAIL, "内存预算", msg, fix=fix)]
    return [
        _f(
            "memory.ok",
            Severity.PASS,
            "内存预算",
            f"已用/计划 {format_memory(used)} ≤ 预算 {format_memory(budget)}（{detail}）",
        )
    ]


def check_host_resolution(v: RuleView) -> list[Finding]:
    explicit = bool(v.settings.get("ROCKETMQ_HOST"))
    broker_running = "rocketmq-broker" in v.running_services
    if not explicit and not broker_running:
        return []
    host = _effective_setting(v, "ROCKETMQ_HOST") or "host.docker.internal"
    if not v.network.resolvable_hosts.get(host, False):
        return [
            _f(
                "rmq.dns_unresolvable",
                Severity.WARN,
                "RocketMQ 地址",
                f"宿主机无法解析 {host}，宿主机上的 Java 客户端连不上 broker",
                fix="在宿主机 /etc/hosts 添加 127.0.0.1 host.docker.internal；或设置 ROCKETMQ_HOST=<宿主机 LAN IP> 并 BIND_ADDR=0.0.0.0",
                subject=host,
            )
        ]
    return [_f("rmq.dns_ok", Severity.PASS, "RocketMQ 地址", f"宿主机可解析 {host}", subject=host)]


def check_credentials(v: RuleView) -> list[Finding]:
    """运行中服务的实际凭据与 .env 声明是否一致（由观测分片按 spec.credential_var 预先探测）。"""
    out: list[Finding] = []
    for service, ok in sorted(v.credential_checks.items()):
        sspec = v.spec.services.get(service)
        var = (sspec.credential_var if sspec is not None else "") or "凭据变量"
        if ok:
            out.append(
                _f(
                    "credential.ok",
                    Severity.PASS,
                    f"凭据一致性 ({service})",
                    f"运行中服务实际接受 .env 中的 {var} 密码",
                    subject=service,
                )
            )
        else:
            out.append(
                _f(
                    "credential.mismatch",
                    Severity.WARN,
                    f"凭据一致性 ({service})",
                    f"运行中容器的实际密码与 .env 中 {var} 不一致（配置可能正确但连不上库）",
                    fix=f"若知道真实旧密码：./dev rotate-secret {service} --old-password <真实旧密码> 在线对齐；"
                    + "否则确认原密码或备份后重置数据卷",
                    subject=service,
                )
            )
    return out
