"""Finding 文案注册表：内置字符串码 -> (标题, 消息, 修复提示)。

由 findings.py 末尾导入以完成注册；formatter 仍通过 FORMATTERS[code] 查找。
"""

from __future__ import annotations

from .findings import _bool, _fmt, _int, _list, _names, _str, _str_dicts
from .models import Finding
from .values import Severity


# ==================== 内置文案注册 ====================


@_fmt("python.ok")
def _python_ok(f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("Python", f.subject, "")


@_fmt("python.bad")
def _python_bad(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "Python",
        f"需要 Python >= {_str(ctx, 'min')}，当前 {_str(ctx, 'version')}",
        "安装 Python 3.11+ 后重试",
    )


@_fmt("docker.ok")
def _docker_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("Docker daemon", f"可达，VM 内存 {_str(ctx, 'mem')}", "")


@_fmt("docker.down")
def _docker_down(_f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("Docker daemon", "无法连接 Docker daemon", "启动 Docker Desktop / Kiri 后重试")


@_fmt("compose.version_ok")
def _compose_ok(f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("Docker Compose", f.subject, "")


@_fmt("compose.version_bad")
def _compose_bad(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "Docker Compose",
        f"需要 >= {_str(ctx, 'min')}，当前 {_str(ctx, 'version')}",
        "升级 Docker Compose 后重试",
    )


@_fmt("model.ok")
def _model_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("compose 配置", f"{_int(ctx, 'count')} 个服务", "")


@_fmt("model.invalid")
def _model_invalid(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    err = _str(ctx, "error")
    return (
        "compose 配置",
        "无法读取 compose 配置" + (f"\n根因：{err}" if err else ""),
        "确认 docker 命令可用、compose.yaml 与 .env 端口/BIND_ADDR 合法",
    )


@_fmt("env.example_ok")
def _example_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (".env.example", f"覆盖全部 {_int(ctx, 'count')} 项密钥变量", "")


@_fmt("env.example_missing")
def _example_missing(_f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return (".env.example", "缺少 .env.example", "运行 ./dev init --example 重新生成模板")


@_fmt("env.example_incomplete")
def _example_incomplete(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        ".env.example",
        f"模板缺少密钥变量：{', '.join(_names(ctx, 'missing'))}",
        "运行 ./dev init --example 同步模板",
    )


@_fmt("dotenv.missing")
def _dotenv_missing(_f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return (".env", "缺少 .env", "运行 ./dev init 生成（随机密钥，0600）")


@_fmt("dotenv.perm_ok")
def _dotenv_perm_ok(f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return (".env 权限", f.subject, "")


@_fmt("dotenv.perm_wide")
def _dotenv_perm_wide(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (".env 权限", f"权限过宽：{_str(ctx, 'mode')}", "chmod 600 .env")


@_fmt("secret.ok")
def _secret_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    scope_label = "本次服务所需" if _bool(ctx, "scoped") else ""
    return (
        "密钥" if _bool(ctx, "scoped") else "必填密钥",
        f"{scope_label}{_int(ctx, 'count')} 项密钥齐全且强度合规",
        "",
    )


@_fmt("secret.missing")
def _secret_missing(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    missing = _names(ctx, "missing")
    scope_label = "本次服务所需" if _bool(ctx, "scoped") else ""
    fix = (
        "运行 ./dev init 生成完整 .env（不要用占位密码启动）"
        if not _bool(ctx, "dotenv_exists")
        else f"在 .env 中补齐 {', '.join(missing)}，或运行 ./dev init --force 补齐缺失项"
    )
    return (
        "服务所需密钥" if _bool(ctx, "scoped") else "必填密钥",
        f"{scope_label}缺少 {len(missing)} 项密钥：{', '.join(missing)}",
        fix,
    )


@_fmt("secret.strength")
def _secret_weak(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    weak = _str_dicts(ctx, "weak")
    return (
        "密钥强度",
        "弱密钥：" + "; ".join(f"{w.get('name', '')}（{w.get('reason', '')}）" for w in weak),
        "手动改为强随机串；MySQL 在线改密推荐 ./dev rotate-secret mysql"
        + "（init --force --rotate-secrets 仅重写 .env 文件，不改库内密码）",
    )


@_fmt("host.bind_invalid")
def _bind_invalid(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "BIND_ADDR",
        _str(ctx, "reason") or f"BIND_ADDR={f.subject} 非法",
        "改成 127.0.0.1（仅本机）或 0.0.0.0（局域网）",
    )


@_fmt("host.bind_exposed")
def _bind_exposed(f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "端口绑定",
        f"BIND_ADDR={f.subject}：数据库与管理台将暴露到非回环网卡",
        "仅在本机使用时改为 127.0.0.1；共享时确认防火墙与访问控制",
    )


@_fmt("host.infra_invalid")
def _infra_invalid(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "INFRA_HOST",
        _str(ctx, "reason") or f"INFRA_HOST={f.subject} 非法",
        "设为宿主机 LAN IP（如 192.168.1.100）或删除",
    )


@_fmt("host.lan_host_loopback_bind")
def _lan_loopback(f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "局域网地址",
        f"已设置 INFRA_HOST={f.subject}，但端口仍只绑定回环地址",
        "局域网访问需同时设置 BIND_ADDR=0.0.0.0 并 ./dev up 重建容器",
    )


@_fmt("host.nonloopback_bind_local_infra")
def _nonloop_infra(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "局域网地址",
        f"BIND_ADDR={_str(ctx, 'bind')} 已暴露到非回环网卡，"
        + f"但 INFRA_HOST 仍为 {_str(ctx, 'infra')}",
        "局域网访问请同时设置 INFRA_HOST=<宿主机 LAN IP>",
    )


@_fmt("host.rmq_invalid")
def _rmq_invalid(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "ROCKETMQ_HOST",
        _str(ctx, "reason") or f"ROCKETMQ_HOST={f.subject} 非法",
        "设为宿主机可解析的地址，或删除使用默认 host.docker.internal",
    )


@_fmt("host.rmq_loopback")
def _rmq_loopback(f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "ROCKETMQ_HOST",
        f"ROCKETMQ_HOST={f.subject}：容器内 rocketmq-dashboard 无法访问 broker",
        "删除以使用默认 host.docker.internal，并在宿主机 /etc/hosts 添加 127.0.0.1 host.docker.internal；"
        + "或设为宿主机 LAN IP 且 BIND_ADDR=0.0.0.0",
    )


@_fmt("project_name.override")
def _proj_override(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    parts: list[str] = []
    if _bool(ctx, "in_file"):
        parts.append(".env")
    if _bool(ctx, "in_proc"):
        parts.append("进程环境")
    return (
        "项目名覆盖",
        f"{'/'.join(parts)} 设置了 COMPOSE_PROJECT_NAME，会覆盖 compose.yaml 的 name 并改变卷前缀",
        "删除该变量，项目名由 compose.yaml 顶层 name 决定",
    )


@_fmt("dotenv.unknown_keys")
def _unknown_keys(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        ".env 多余键",
        f"未在 spec.toml 声明：{', '.join(_names(ctx, 'keys'))}",
        "确认拼写或删除无用变量",
    )


@_fmt("env.sensitive_default")
def _sensitive_default(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "敏感默认值",
        f"spec 中声明的敏感字符串带默认值：{', '.join(_names(ctx, 'keys'))}",
        "将密码/令牌类变量 kind 设为 secret",
    )


@_fmt("slot.ok")
def _slot_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("互斥槽位", f"{_int(ctx, 'count')} 个槽位无冲突", "")


@_fmt("slot.conflict")
def _slot_conflict(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    label_s = f"（{_str(ctx, 'label')}）" if _str(ctx, "label") else ""
    members_s = " 与 ".join(_names(ctx, "members"))
    slot = _str(ctx, "slot")
    if f.severity is Severity.FAIL:
        return (
            f"互斥槽位 {slot}",
            f"互斥冲突：{members_s} 同属槽位 {slot}{label_s}，不能同时运行",
            "只选择一个实现（对象存储在 minio 与 rustfs 间二选一）",
        )
    return (
        f"互斥槽位 {slot}",
        f"当前运行的服务中 {members_s} 同属互斥槽位 {slot}{label_s}",
        "停止多余实现：./dev stop <服务>",
    )


@_fmt("invariant.violation")
def _invariant_bad(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    kind = _str(ctx, "kind")
    if kind == "profile":
        msg, fix = (
            f"写了多个 profile：{list(_list(ctx, 'profiles'))}（约定只写一个）",
            "只保留一个 profile",
        )
    elif kind == "image":
        msg, fix = "缺少 image", "在 compose.yaml 中补充 image"
    elif kind == "mem":
        msg, fix = "缺少或非法 mem_limit", "补充 mem_limit，内存预算检查才能生效"
    elif kind == "health":
        msg, fix = "缺少 healthcheck", "补充 healthcheck，或显式写 healthcheck: {disable: true}"
    else:
        msg, fix = "缺少 logging 轮转配置", "加上 logging: *common-logging 防止日志撑爆磁盘"
    return (f"服务 {f.subject}", msg, fix)


@_fmt("invariant.ok")
def _invariant_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    scope = "全部" if _bool(ctx, "scope_all") else "本次"
    return (
        "compose 约定",
        f"{scope} {_int(ctx, 'count')} 个服务均满足 profile/mem_limit/healthcheck/logging 约定",
        "",
    )


@_fmt("spec.service_coverage")
def _spec_cov(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    extra, missing = _names(ctx, "extra"), _names(ctx, "missing")
    detail: list[str] = []
    if extra:
        detail.append(f"spec 中多余服务：{', '.join(extra)}")
    if missing:
        detail.append(f"未在 spec 登记的服务：{', '.join(missing)}")
    return (
        "spec 服务覆盖",
        "；".join(detail) or "spec 与 compose 服务清单不一致",
        "同步 spec.toml [services.*] 与 compose.yaml",
    )


@_fmt("spec.endpoint_port")
def _spec_ep(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        f"spec {f.subject}",
        f"endpoint 引用的容器端口 {_int(ctx, 'port')} 不在 compose 端口映射中",
        "修正 spec.toml 的 container_port",
    )


@_fmt("spec.secret_ref")
def _spec_sec(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        f"spec {f.subject}",
        f"required_secrets 引用了未声明的密钥变量 {_str(ctx, 'secret')}",
        "在 spec.toml [vars.*] 中声明该变量（kind = secret）",
    )


@_fmt("spec.required_secrets")
def _spec_required_secrets(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        f"spec {f.subject}",
        f"compose 引用了未列入 required_secrets 的密钥：{', '.join(_names(ctx, 'secrets'))}",
        "在 spec.toml 对应服务下补充 required_secrets（预检按此拦截缺失密钥）",
    )


@_fmt("spec.offset_port")
def _spec_off(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        f"spec {f.subject}",
        f"port_offsets 引用的端口 {_int(ctx, 'base')}/{_int(ctx, 'target')} 不在 compose 中",
        "修正 spec.toml 的 port_offsets",
    )


@_fmt("spec.slot")
def _spec_slot(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    if _str(ctx, "reason_kind") == "too_few":
        return (
            f"互斥槽位 {f.subject}",
            f"槽位至少需要 2 个不同服务：{', '.join(_names(ctx, 'members'))}",
            "补充成员或删除该槽位",
        )
    return (
        f"互斥槽位 {f.subject}",
        f"引用了 compose 中不存在的服务：{', '.join(_names(ctx, 'services'))}",
        "修正 spec.toml [slots.*]",
    )


@_fmt("spec.allow_latest")
def _spec_latest(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "allow_latest",
        f"引用了不存在的服务：{', '.join(_names(ctx, 'services'))}",
        "修正 spec.toml [allow_latest]",
    )


@_fmt("spec.undeclared_vars")
def _spec_undecl(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "compose 未声明变量",
        f"compose.yaml 引用了未在 spec.toml 声明的变量：{', '.join(_names(ctx, 'vars'))}",
        "在 spec.toml [vars.*] 中补充声明，或移除 compose.yaml 中的引用",
    )


@_fmt("spec.unused_vars")
def _spec_unused(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "spec 冗余变量",
        f"spec.toml 声明了但 compose.yaml 未引用的变量：{', '.join(_names(ctx, 'vars'))}",
        "确认是否漏写 compose 插值引用，或清理 spec.toml",
    )


@_fmt("spec.ok")
def _spec_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("spec 一致性", f"spec.toml 与 compose.yaml 引用一致（{_int(ctx, 'count')} 个服务）", "")


@_fmt("image.unpinned")
def _img_unpinned(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    exempt = _names(ctx, "exempt")
    extra = f"（豁免：{', '.join(exempt)}）" if exempt else ""
    return (
        "镜像版本",
        f"禁止 latest / 无 tag：{', '.join(_names(ctx, 'bad'))}{extra}",
        "在 compose.yaml 中钉到具体版本，或在 spec.toml allow_latest 登记",
    )


@_fmt("image.ok")
def _img_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("镜像版本", f"无违规 latest（豁免：{', '.join(_names(ctx, 'exempt')) or '无'}）", "")


@_fmt("volume.anonymous")
def _volume_anonymous(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    targets = ", ".join(_names(ctx, "targets"))
    if _str(ctx, "source") == "image":
        return (
            f"服务 {f.subject}",
            f"镜像 {_str(ctx, 'image')} 声明了 VOLUME，但未用命名卷或 tmpfs 覆盖：{targets}，"
            + "启动时会创建匿名卷",
            "在 compose.yaml 为这些路径挂载命名卷（volumes）或 tmpfs",
        )
    return (
        f"服务 {f.subject}",
        f"compose.yaml 声明了匿名卷挂载：{targets}，每次启动都会生成新的匿名卷",
        "改为命名卷（volumes: - 名称:/容器路径）或 tmpfs",
    )


@_fmt("volume.anonymous_runtime")
def _volume_anonymous_runtime(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    vols = ", ".join(_names(ctx, "volumes"))
    container = _str(ctx, "container")
    return (
        f"匿名卷 ({f.subject})",
        f"运行中容器{f' {container}' if container else ''}存在匿名卷挂载：{vols}",
        "用命名卷或 tmpfs 覆盖后重建容器，并清理遗留匿名卷（docker volume prune 或 ./dev clean）",
    )


@_fmt("volume.ok")
def _volume_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("数据卷", f"检查 {_int(ctx, 'count')} 个服务：无匿名卷声明或未覆盖的镜像 VOLUME", "")


@_fmt("volume.unknown")
def _volume_unknown(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "数据卷",
        f"无法读取镜像声明的 VOLUME，匿名卷检查未完成：{_str(ctx, 'error')}",
        "确认 Docker daemon 可达后重试 ./dev doctor",
    )


@_fmt("port.internal_dup")
def _port_internal_dup(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    items = _str_dicts(ctx, "items")
    items_text = "、".join(
        f"{i.get('service', '')}（容器端口 {i.get('container_port', '')}）" for i in items
    )
    return (
        f"端口 {_str(ctx, 'host_port')}",
        f"宿主机端口 {_str(ctx, 'host_port')} 被本项目多个服务映射：{items_text}",
        "在 .env 里给这些服务设置不同的宿主机端口变量",
    )


@_fmt("port.project_dup")
def _port_proj_dup(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    var_name = _str(ctx, "var")
    return (
        f"端口 {f.subject}",
        f"宿主机端口 {_int(ctx, 'host_port')} 已被本项目服务 {_str(ctx, 'owner')} 占用",
        f"在 .env 中设置 {var_name} 为其他端口"
        if var_name
        else "调整 compose 端口映射或停止冲突服务",
    )


@_fmt("port.external_busy")
def _port_busy(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    var_name = _str(ctx, "var")
    suggestion = ctx.get("suggestion")
    if var_name:
        hint = (
            f"例如 {var_name}={suggestion}"
            if isinstance(suggestion, int)
            else f"为 {var_name} 指定其他可用端口"
        )
        fix = f"在 .env 中修改端口后执行 ./dev up（{hint}）"
    else:
        fix = "该端口固定不可覆盖，需停止占用进程"
    return (
        f"端口 {f.subject}",
        f"宿主机端口 {_int(ctx, 'host_port')} 已被 {_str(ctx, 'owner_desc')} 占用",
        fix,
    )


@_fmt("port.ok")
def _port_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("端口", f"无冲突（检查 {_int(ctx, 'count')} 个端口）", "")


@_fmt("port.waived")
def _port_waived(_f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("端口检查", "已因 --force 跳过端口冲突检查", "")


@_fmt("port.offset_mismatch")
def _offset_mismatch(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    label_s = _str(ctx, "label") or "端口偏移"
    var_name = _str(ctx, "var")
    expected = _int(ctx, "expected")
    fix = (
        (
            f"运行 ./dev doctor --fix-ports（或下次 up 加 --auto-fix-ports）将 {var_name} 自动修正为 {expected}；"
            f"若 .env 未设置 {var_name} 则会自动派生，无需手填"
        )
        if var_name
        else f"将目标端口调整为 {expected}"
    )
    return (
        label_s,
        f"宿主机端口 {_int(ctx, 'base_port')} 与 {_int(ctx, 'target_port')} "
        + f"不满足 +{_int(ctx, 'offset')} 偏移，客户端默认会连接 {expected}",
        fix,
    )


@_fmt("port.offset_ok")
def _offset_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("端口偏移约定", f"{_int(ctx, 'count')} 项声明式端口偏移关系均满足", "")


@_fmt("memory.waived")
def _mem_waived(_f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("内存预算", "已因 --force 跳过内存预算检查", "")


@_fmt("memory.unavailable")
def _mem_unavail(_f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("内存预算", "无法获取 Docker VM 内存", "确认 Docker daemon 可达")


@_fmt("memory.over_budget")
def _mem_over(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    msg = "\n".join(
        [
            f"内存预算超限：合计 {_str(ctx, 'used')} > 预算 {_str(ctx, 'budget')}（VM {_str(ctx, 'vm')} × 0.9）",
            f"  当前运行：{', '.join(_names(ctx, 'running')) or '无'}",
            f"  本次选择：{', '.join(_names(ctx, 'selected')) or '无'}",
            f"  明细：{_str(ctx, 'detail')}",
            "  建议：改用单个服务（如 ./dev up kafka kafka-ui）或先 ./dev down",
        ]
    )
    fix = (
        "减少选择或先 ./dev down（--force 可跳过端口与内存检查）"
        if _bool(ctx, "can_force")
        else "减少选择或先 ./dev down"
    )
    return ("内存预算", msg, fix)


@_fmt("memory.ok")
def _mem_ok(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "内存预算",
        f"已用/计划 {_str(ctx, 'used')} ≤ 预算 {_str(ctx, 'budget')}（{_str(ctx, 'detail')}）",
        "",
    )


@_fmt("rmq.dns_ok")
def _dns_ok(f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return ("RocketMQ 地址", f"宿主机可解析 {f.subject}", "")


@_fmt("rmq.dns_unresolvable")
def _dns_bad(f: Finding, _ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "RocketMQ 地址",
        f"宿主机无法解析 {f.subject}，宿主机上的 Java 客户端连不上 broker",
        "在宿主机 /etc/hosts 添加 127.0.0.1 host.docker.internal；或设置 ROCKETMQ_HOST=<宿主机 LAN IP> 并 BIND_ADDR=0.0.0.0",
    )


@_fmt("precondition.changed")
def _precond_changed(_f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        "执行前状态守卫",
        f"计划基于的观测状态已失效：{_str(ctx, 'reason')}",
        "直接重新运行刚才的命令（系统会在新锁内重新观测与预检）",
    )


@_fmt("credential.mismatch")
def _cred_mismatch(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    var = _str(ctx, "var") or "MYSQL_ROOT_PASSWORD"
    return (
        f"凭据一致性 ({f.subject})",
        f"运行中容器的实际密码与 .env 中 {var} 不一致（配置可能正确但连不上库）",
        f"若知道真实旧密码：./dev rotate-secret {f.subject} --old-password <真实旧密码> 在线对齐；"
        + "否则确认原密码或备份后重置数据卷",
    )


@_fmt("credential.ok")
def _cred_ok(f: Finding, ctx: dict[str, object]) -> tuple[str, str, str]:
    return (
        f"凭据一致性 ({f.subject})",
        f"运行中服务实际接受 .env 中的 {_str(ctx, 'var')} 密码",
        "",
    )


