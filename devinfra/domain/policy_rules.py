"""声明式策略规则实现（纯函数，零 IO）：每条规则只消费收窄后的 RuleView。"""

from __future__ import annotations

from .findings import make_finding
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


def _check_runtime(v: RuleView) -> list[Finding]:
    rt = v.runtime
    out: list[Finding] = []
    if rt.python_ok:
        out.append(make_finding("python.ok", Severity.PASS, subject=rt.python_version))
    else:
        out.append(
            make_finding(
                "python.bad",
                Severity.FAIL,
                context={"version": rt.python_version, "min": f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}"},
            )
        )
    if rt.docker_mem_total is None:
        out.append(make_finding("docker.down", Severity.FAIL))
    else:
        out.append(
            make_finding(
                "docker.ok", Severity.PASS, context={"mem": format_memory(rt.docker_mem_total)}
            )
        )
    if rt.compose_version_ok:
        out.append(
            make_finding("compose.version_ok", Severity.PASS, subject=rt.compose_version or "")
        )
    else:
        out.append(
            make_finding(
                "compose.version_bad",
                Severity.FAIL,
                context={
                    "version": rt.compose_version or "未安装",
                    "min": f"{MIN_COMPOSE[0]}.{MIN_COMPOSE[1]}",
                },
            )
        )
    return out


def _check_compose_model(v: RuleView) -> list[Finding]:
    if not v.model_error:
        return [make_finding("model.ok", Severity.PASS, context={"count": len(v.model.services)})]
    return [make_finding("model.invalid", Severity.FAIL, context={"error": v.model_error})]


def _check_env_files(v: RuleView) -> list[Finding]:
    spec = v.spec
    files = v.files
    out: list[Finding] = []
    if not files.example_exists:
        out.append(make_finding("env.example_missing", Severity.FAIL))
    elif set(spec.secret_names) - files.example_keys:
        out.append(
            make_finding(
                "env.example_incomplete",
                Severity.FAIL,
                context={"missing": sorted(set(spec.secret_names) - files.example_keys)},
            )
        )
    else:
        out.append(
            make_finding("env.example_ok", Severity.PASS, context={"count": len(spec.secret_names)})
        )

    if not files.dotenv_exists:
        out.append(make_finding("dotenv.missing", Severity.FAIL))
    elif files.dotenv_mode is None or (files.dotenv_mode & 0o077):
        out.append(
            make_finding(
                "dotenv.perm_wide", Severity.FAIL, context={"mode": oct(files.dotenv_mode or 0)}
            )
        )
    else:
        out.append(make_finding("dotenv.perm_ok", Severity.PASS, subject=oct(files.dotenv_mode)))
    return out


def _check_secrets(v: RuleView) -> list[Finding]:
    targets = (
        v.spec.required_secrets_for(v.targets) if v.is_preflight else list(v.spec.secret_names)
    )
    if not targets:
        return []
    missing: list[str] = []
    weak: list[dict[str, str]] = []
    for name in targets:
        vspec = v.spec.vars[name]
        value = _secret_value(v, name)
        if not value:
            missing.append(name)
            continue
        reason = weak_secret_reason(value, vspec)
        if reason:
            weak.append({"name": name, "reason": reason})

    out: list[Finding] = []
    if missing:
        out.append(
            make_finding(
                "secret.missing",
                Severity.FAIL,
                context={
                    "missing": missing,
                    "scoped": v.is_preflight,
                    "dotenv_exists": v.files.dotenv_exists,
                },
            )
        )
    if weak:
        out.append(make_finding("secret.strength", Severity.FAIL, context={"weak": weak}))
    if not out:
        out.append(
            make_finding(
                "secret.ok",
                Severity.PASS,
                context={"count": len(targets), "scoped": v.is_preflight},
            )
        )
    return out


def _check_hosts(v: RuleView) -> list[Finding]:
    out: list[Finding] = []
    bind = _effective_setting(v, "BIND_ADDR")
    bind_err = validate_bind_addr(bind)
    bind_ok = bool(bind) and not bind_err
    if bind_err:
        out.append(
            make_finding(
                "host.bind_invalid", Severity.FAIL, subject=bind, context={"reason": bind_err}
            )
        )
    elif bind_ok and not is_loopback_ip(bind):
        out.append(make_finding("host.bind_exposed", Severity.WARN, subject=bind))

    infra = _effective_setting(v, "INFRA_HOST")
    infra_err = validate_host_value("INFRA_HOST", infra)
    if infra_err:
        out.append(
            make_finding(
                "host.infra_invalid", Severity.FAIL, subject=infra, context={"reason": infra_err}
            )
        )
    elif infra and (not bind or is_loopback_ip(bind)) and infra != "localhost":
        out.append(make_finding("host.lan_host_loopback_bind", Severity.WARN, subject=infra))
    elif bind_ok and not is_loopback_ip(bind) and (not infra or is_loopback_host(infra)):
        out.append(
            make_finding(
                "host.nonloopback_bind_local_infra",
                Severity.WARN,
                context={"bind": bind, "infra": infra or "localhost"},
            )
        )

    rmq = _effective_setting(v, "ROCKETMQ_HOST")
    rmq_err = validate_host_value("ROCKETMQ_HOST", rmq)
    if rmq_err:
        out.append(
            make_finding(
                "host.rmq_invalid", Severity.FAIL, subject=rmq, context={"reason": rmq_err}
            )
        )
    elif rmq and is_loopback_host(rmq):
        out.append(make_finding("host.rmq_loopback", Severity.WARN, subject=rmq))

    env_keys = v.settings.env_file_keys
    in_file = "COMPOSE_PROJECT_NAME" in env_keys
    in_proc = "COMPOSE_PROJECT_NAME" in v.files.process_env_keys
    if in_file or in_proc:
        out.append(
            make_finding(
                "project_name.override",
                Severity.FAIL if v.is_preflight else Severity.WARN,
                context={"in_file": in_file, "in_proc": in_proc},
            )
        )
    return out


def _check_dotenv_hygiene(v: RuleView) -> list[Finding]:
    if not v.files.dotenv_exists:
        return []
    out: list[Finding] = []
    unknown = sorted(v.settings.env_file_keys - set(v.spec.vars))
    if unknown:
        out.append(make_finding("dotenv.unknown_keys", Severity.WARN, context={"keys": unknown}))
    sensitive_default = sorted(
        name
        for name, var in v.spec.vars.items()
        if var.kind is VarKind.STRING and SENSITIVE_NAME.search(name) and var.default
    )
    if sensitive_default:
        out.append(
            make_finding(
                "env.sensitive_default", Severity.WARN, context={"keys": sensitive_default}
            )
        )
    return out


def _check_slots(v: RuleView) -> list[Finding]:
    running = set(v.running_services)
    active_set: set[str] = running | set(v.targets)  # doctor 下 v.targets 为空集，自然只看 running
    out: list[Finding] = []
    for slot in v.spec.slots.values():
        hits = [m for m in slot.members if m in active_set]
        if len(hits) > 1:
            out.append(
                make_finding(
                    "slot.conflict",
                    Severity.FAIL if v.is_preflight else Severity.WARN,
                    subject=slot.name,
                    context={"slot": slot.name, "members": hits, "label": slot.label},
                )
            )
    if not out:
        out.append(make_finding("slot.ok", Severity.PASS, context={"count": len(v.spec.slots)}))
    return out


def _check_invariants(v: RuleView) -> list[Finding]:
    failures: list[Finding] = []
    for name in v.targets:
        svc = v.model.services[name]
        if len(svc.profiles) > 1:
            failures.append(
                make_finding(
                    "invariant.violation",
                    Severity.FAIL,
                    subject=name,
                    context={"kind": "profile", "profiles": list(svc.profiles)},
                )
            )
        if not svc.image:
            failures.append(
                make_finding(
                    "invariant.violation", Severity.FAIL, subject=name, context={"kind": "image"}
                )
            )
        if svc.memory <= 0:
            failures.append(
                make_finding(
                    "invariant.violation", Severity.FAIL, subject=name, context={"kind": "mem"}
                )
            )
        if not svc.has_healthcheck:
            failures.append(
                make_finding(
                    "invariant.violation", Severity.FAIL, subject=name, context={"kind": "health"}
                )
            )
        if not svc.has_logging:
            failures.append(
                make_finding(
                    "invariant.violation", Severity.FAIL, subject=name, context={"kind": "logging"}
                )
            )
    if failures:
        return failures
    return [
        make_finding(
            "invariant.ok",
            Severity.PASS,
            context={"count": len(v.targets), "scope_all": not v.is_preflight},
        )
    ]


def _check_spec_integrity(v: RuleView) -> list[Finding]:
    spec, m = v.spec, v.model
    fails: list[Finding] = []
    extra_meta = sorted(set(spec.services) - set(m.services))
    missing_meta = sorted(set(m.services) - set(spec.services))
    if extra_meta or missing_meta:
        fails.append(
            make_finding(
                "spec.service_coverage",
                Severity.FAIL,
                context={"extra": extra_meta, "missing": missing_meta},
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
                    make_finding(
                        "spec.endpoint_port",
                        Severity.FAIL,
                        subject=name,
                        context={"port": ep.container_port},
                    )
                )
        for sec in sspec.required_secrets:
            vspec = spec.vars.get(sec)
            if vspec is None or not vspec.is_secret:
                fails.append(
                    make_finding(
                        "spec.secret_ref", Severity.FAIL, subject=name, context={"secret": sec}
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
                make_finding(
                    "spec.required_secrets",
                    Severity.FAIL,
                    subject=name,
                    context={"secrets": missing_required},
                )
            )
        for off in sspec.port_offsets:
            if off.base not in container_ports or off.target not in container_ports:
                fails.append(
                    make_finding(
                        "spec.offset_port",
                        Severity.FAIL,
                        subject=name,
                        context={"base": off.base, "target": off.target},
                    )
                )

    for slot in spec.slots.values():
        if len(set(slot.members)) < 2:
            fails.append(
                make_finding(
                    "spec.slot",
                    Severity.FAIL,
                    subject=slot.name,
                    context={"reason_kind": "too_few", "members": list(slot.members)},
                )
            )
        bad = [s for s in slot.members if s not in m.services]
        if bad:
            fails.append(
                make_finding(
                    "spec.slot",
                    Severity.FAIL,
                    subject=slot.name,
                    context={"reason_kind": "unknown_service", "services": bad},
                )
            )

    bad_latest = sorted(a for a in spec.allow_latest if a not in m.services)
    if bad_latest:
        fails.append(
            make_finding("spec.allow_latest", Severity.FAIL, context={"services": bad_latest})
        )

    referenced = set(m.referenced_vars) - {"COMPOSE_PROJECT_NAME"}
    declared = set(spec.vars)
    undeclared, unused = sorted(referenced - declared), sorted(declared - referenced)
    if undeclared:
        fails.append(
            make_finding("spec.undeclared_vars", Severity.FAIL, context={"vars": undeclared})
        )
    if unused:
        fails.append(make_finding("spec.unused_vars", Severity.WARN, context={"vars": unused}))
    if fails:
        return fails
    return [make_finding("spec.ok", Severity.PASS, context={"count": len(m.services)})]


def _check_images(v: RuleView) -> list[Finding]:
    unpinned = [n for n in v.targets if is_unpinned_image(v.model.services[n].image)]
    bad = [n for n in unpinned if n not in v.spec.allow_latest]
    exempt = [n for n in unpinned if n in v.spec.allow_latest]
    if bad:
        return [
            make_finding("image.unpinned", Severity.FAIL, context={"bad": bad, "exempt": exempt})
        ]
    return [make_finding("image.ok", Severity.PASS, context={"exempt": exempt})]


def _check_volumes(v: RuleView) -> list[Finding]:
    """避免匿名卷：拦截 compose 显式匿名挂载、镜像 VOLUME 未被命名卷/tmpfs 覆盖，并提示运行中匿名卷。"""
    if v.image_volumes_error:
        return [
            make_finding(
                "volume.unknown",
                Severity.WARN,
                context={"error": v.image_volumes_error},
            )
        ]
    out: list[Finding] = []
    for name in v.targets:
        svc = v.model.services[name]
        if svc.anonymous_volumes:
            out.append(
                make_finding(
                    "volume.anonymous",
                    Severity.FAIL,
                    subject=name,
                    context={
                        "service": name,
                        "source": "compose",
                        "targets": list(svc.anonymous_volumes),
                    },
                )
            )
        image_vols = v.image_volumes.get(svc.image)
        if image_vols is not None:
            uncovered = sorted(p for p in image_vols if p not in svc.mount_targets)
            if uncovered:
                out.append(
                    make_finding(
                        "volume.anonymous",
                        Severity.FAIL,
                        subject=name,
                        context={
                            "service": name,
                            "source": "image",
                            "image": svc.image,
                            "targets": uncovered,
                        },
                    )
                )
        for c in v.containers:
            if c.service == name and c.anonymous_volumes:
                out.append(
                    make_finding(
                        "volume.anonymous_runtime",
                        Severity.WARN,
                        subject=name,
                        context={
                            "service": name,
                            "container": c.name,
                            "volumes": list(c.anonymous_volumes),
                        },
                    )
                )
    if not out:
        out.append(
            make_finding("volume.ok", Severity.PASS, context={"count": len(v.targets)})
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


def _check_ports(v: RuleView) -> list[Finding]:
    names = v.targets
    out: list[Finding] = []
    owners: dict[int, list[dict[str, object]]] = {}
    for name in names:
        for p in v.model.services[name].ports:
            owners.setdefault(p.host_port, []).append(
                {"service": name, "container_port": p.container_port}
            )
    for host, items in sorted(owners.items()):
        if len(items) > 1:
            out.append(
                make_finding(
                    "port.internal_dup",
                    Severity.FAIL,
                    subject=str(host),
                    context={"host_port": host, "items": items},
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
                out.append(
                    make_finding(
                        "port.project_dup",
                        Severity.FAIL,
                        subject=f"{name}:{hp}",
                        context={
                            "service": name,
                            "host_port": hp,
                            "owner": owner_svc,
                            "var": var_name,
                        },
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
            out.append(
                make_finding(
                    "port.external_busy",
                    Severity.FAIL,
                    subject=f"{name}:{hp}",
                    context={
                        "service": name,
                        "host_port": hp,
                        "owner_desc": owner_desc,
                        "var": var_name,
                        "suggestion": _suggest_free_port(hp, v),
                    },
                )
            )
    if not out:
        out.append(make_finding("port.ok", Severity.PASS, context={"count": checked}))
    return out


def _check_port_offsets(v: RuleView) -> list[Finding]:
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
                out.append(
                    make_finding(
                        "port.offset_mismatch",
                        Severity.WARN,
                        subject=off.label,
                        context={
                            "service": name,
                            "label": off.label,
                            "base_port": base_port.host_port,
                            "target_port": target_port.host_port,
                            "expected": expected,
                            "offset": off.offset,
                            "var": tv.var if tv else "",
                        },
                    )
                )
    if out or checked == 0:
        return out
    return [make_finding("port.offset_ok", Severity.PASS, context={"count": checked})]


def _check_memory(v: RuleView) -> list[Finding]:
    mem_total = v.runtime.docker_mem_total
    if mem_total is None:
        return [make_finding("memory.unavailable", Severity.FAIL)]
    budget = int(mem_total * MEMORY_RATIO)
    running = [s for s in v.running_services if s in v.model.services]
    selected = list(v.targets)
    target = list(dict.fromkeys(running + selected))
    used = sum(v.model.services[s].memory for s in target)
    detail = ", ".join(f"{s}={v.model.services[s].memory_label}" for s in target) or "无"
    if used > budget:
        return [
            make_finding(
                "memory.over_budget",
                Severity.FAIL,
                context={
                    "used": format_memory(used),
                    "budget": format_memory(budget),
                    "vm": format_memory(mem_total),
                    "running": running,
                    "selected": selected,
                    "detail": detail,
                    "can_force": v.is_preflight,
                },
            )
        ]
    return [
        make_finding(
            "memory.ok",
            Severity.PASS,
            context={
                "used": format_memory(used),
                "budget": format_memory(budget),
                "detail": detail,
            },
        )
    ]


def _check_host_resolution(v: RuleView) -> list[Finding]:
    explicit = bool(v.settings.get("ROCKETMQ_HOST"))
    broker_running = "rocketmq-broker" in v.running_services
    if not explicit and not broker_running:
        return []
    host = _effective_setting(v, "ROCKETMQ_HOST") or "host.docker.internal"
    if not v.network.resolvable_hosts.get(host, False):
        return [make_finding("rmq.dns_unresolvable", Severity.WARN, subject=host)]
    return [make_finding("rmq.dns_ok", Severity.PASS, subject=host)]


def _check_credentials(v: RuleView) -> list[Finding]:
    """运行中服务的实际凭据与 .env 声明是否一致（由观测分片按 spec.credential_var 预先探测）。"""
    out: list[Finding] = []
    for service, ok in sorted(v.credential_checks.items()):
        sspec = v.spec.services.get(service)
        var = sspec.credential_var if sspec is not None else ""
        out.append(
            make_finding(
                "credential.ok" if ok else "credential.mismatch",
                Severity.PASS if ok else Severity.WARN,
                subject=service,
                context={"var": var or "凭据变量"},
            )
        )
    return out


