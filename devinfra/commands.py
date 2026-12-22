"""子命令实现与输出格式化。"""

from __future__ import annotations

import base64
import json
import os
import secrets
import shlex
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .catalog import Catalog
from .checks import (
    CheckResult,
    catalog_issues,
    check_env_file,
    check_images,
    check_invariants,
    check_memory,
    check_ports,
    check_rocketmq_host,
    check_runtime,
    conflict_errors,
    preflight_up,
    validate_infra_host,
)
from .docker_cli import (
    compose,
    compose_services,
    compose_up_cmd,
    placeholder_env,
    project_containers,
    run_cmd,
    running_services,
)
from .envfile import (
    SENSITIVE_NAME,
    Env,
    mask,
    parse_env_file,
    secret_descriptions,
)
from .errors import DevError
from .facts import Facts, format_memory, load_required


def print_json(data: object) -> None:
    """统一的 JSON 输出口径：中文原样、两格缩进。"""
    print(json.dumps(data, ensure_ascii=False, indent=2))


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))

# ==================== 通用工具（表格对齐、主机名、目标解析） ====================

def infra_host(env: Env) -> str:
    value = str(env.get("INFRA_HOST") or "localhost")
    err = validate_infra_host(value)
    if err:
        raise DevError(err)
    return value


def resolve_targets(facts: Facts, catalog: Catalog,
                    targets: list[str] | None) -> tuple[list[str], list[str]]:
    selected = facts.closure(facts.expand(targets))
    conflicts = conflict_errors(catalog, selected)
    if conflicts:
        raise DevError("\n".join(conflicts))
    return selected, facts.profiles_for(selected)


def endpoints(facts: Facts, catalog: Catalog, name: str,
              host: str = "localhost") -> list[tuple[str, str]]:
    svc = facts.services[name]
    meta = catalog.services.get(name)
    out: list[tuple[str, str]] = []
    used: set[int] = set()
    if meta is not None and meta.uri:
        port = None
        if meta.uri_container_port is not None:
            port = svc.find_port(container=meta.uri_container_port)
        elif meta.uri_port_var:
            port = svc.find_port(host_var=meta.uri_port_var)
        else:
            port = svc.ports[0] if svc.ports else None
        if port is not None:
            out.append(("uri", f"{meta.uri}{host}:{port.host}"))
            used.add(port.container)
    if meta is not None and meta.ui is not None:
        ui = svc.find_port(host_var=meta.ui.port_var)
        if ui is not None:
            path = "" if meta.ui.path == "/" else meta.ui.path
            out.append(("ui", f"http://{host}:{ui.host}{path}"))
            used.add(ui.container)
    for port in svc.ports:
        if port.container in used:
            continue
        out.append(("tcp", f"{host}:{port.host}"))
        used.add(port.container)
    return out


def endpoint_lines(facts: Facts, catalog: Catalog, names: list[str],
                   host: str = "localhost") -> list[str]:
    lines: list[str] = []
    for name in sorted(names):
        for kind, address in endpoints(facts, catalog, name, host):
            lines.append(f"  {pad(name, 18)} {pad(kind, 5)} {address}")
    return lines

# ==================== 检查结果输出（doctor / preflight 共用） ====================

def print_results(results: list[CheckResult]) -> bool:
    ok = True
    for res in results:
        if res.status == "FAIL":
            ok = False
        lines = res.message.splitlines() or [""]
        print(f"[{res.status}] {res.name}: {lines[0]}")
        for extra in lines[1:]:
            print(extra)
        if res.fix:
            print(f"       修复：{res.fix}")
    return ok

# ==================== 服务生命周期（up / down / stop / restart） ====================

def do_up(root: Path, facts: Facts, env: Env, catalog: Catalog,
          targets: list[str] | None, force: bool = False, dry_run: bool = False,
          timeout: int = 300) -> None:
    if timeout <= 0:
        raise DevError("--wait-timeout 必须是正整数")
    selected, profiles = resolve_targets(facts, catalog, targets)
    errors = preflight_up(root, facts, env, catalog, selected, force=force)
    if errors:
        raise DevError("启动前检查未通过：\n" + "\n".join(f"  - {e}" for e in errors))
    mem = sum(facts.services[s].memory for s in selected)
    if dry_run:
        print(f"将启动 {len(selected)} 个服务（依赖闭包）：{', '.join(selected)}")
        print(f"内存合计：{format_memory(mem)}；profiles：{', '.join(profiles) or '（无）'}")
        print("compose 命令：" + shlex.join(
            compose_up_cmd(root, selected, profiles, timeout)))
        return
    try:
        run_cmd(compose_up_cmd(root, selected, profiles, timeout), cwd=root,
                capture=False, check=True)
    except DevError as exc:
        raise DevError(
            (f"启动失败：{exc}\n"
             "现场可能残留部分容器，排查步骤：\n"
             "  ./dev ps\n"
             "  ./dev logs <服务名>\n"
             f"  ./dev down {' '.join(selected)}\n"
             "  ./dev doctor")) from None
    print((f"已启动 {len(selected)} 个服务（内存合计 {format_memory(mem)}）："
           f"{', '.join(selected)}"))
    for line in endpoint_lines(facts, catalog, selected, infra_host(env)):
        print(line)


@dataclass(frozen=True)
class _TeardownMode:
    """down/stop 的模式差异：命令、文案与依赖保护措辞全在此声明。"""
    whole_action: list[str]        # 无目标时的 compose 子命令
    per_service_action: list[str]  # 有目标时的 compose 子命令前缀
    verb: str                      # 依赖保护提示里的动词（移除/停止）
    whole_msg: str                 # 整栈成功文案
    targeted_msg: str              # 定向成功文案模板（{n}=数量 {names}=列表）


_DOWN_MODE = _TeardownMode(
    whole_action=["down", "--remove-orphans"],
    per_service_action=["rm", "-sf"],
    verb="移除",
    whole_msg="已停止并移除项目全部容器与网络（数据卷保留）",
    targeted_msg="已移除 {n} 个服务容器：{names}")

_STOP_MODE = _TeardownMode(
    whole_action=["stop"],
    per_service_action=["stop"],
    verb="停止",
    whole_msg="已停止项目全部容器（数据卷保留）",
    targeted_msg="已停止 {n} 个服务：{names}")


def _teardown(root: Path, facts: Facts, catalog: Catalog,
              targets: list[str] | None, force: bool,
              compose_env: dict[str, str] | None,
              mode: _TeardownMode) -> None:
    """down/stop 的共享形状：整栈分支、反向依赖保护、按选择执行。"""
    if not targets:
        compose(root, mode.whole_action, profiles=["*"], capture=False,
                check=True, env=compose_env)
        print(mode.whole_msg)
        return
    selected, _ = resolve_targets(facts, catalog, targets)
    dependents = facts.reverse_dependents(
        selected, running_services(facts.project, strict=False))
    if dependents and not force:
        raise DevError(("以下运行中服务依赖将被" + mode.verb + "的服务："
                        + ", ".join(dependents)
                        + "\n先停止它们，或加 --force 强制" + mode.verb))
    compose(root, [*mode.per_service_action, *selected], profiles=["*"],
            capture=False, check=True, env=compose_env)
    print(mode.targeted_msg.format(n=len(selected),
                                   names=", ".join(selected)))


def do_down(root: Path, facts: Facts, catalog: Catalog,
            targets: list[str] | None, force: bool = False,
            compose_env: dict[str, str] | None = None) -> None:
    _teardown(root, facts, catalog, targets, force, compose_env, _DOWN_MODE)


def do_stop(root: Path, facts: Facts, catalog: Catalog,
            targets: list[str] | None, force: bool = False,
            compose_env: dict[str, str] | None = None) -> None:
    _teardown(root, facts, catalog, targets, force, compose_env, _STOP_MODE)


def do_restart(root: Path, facts: Facts, services: list[str],
               recreate: bool = False,
               compose_env: dict[str, str] | None = None,
               env: Env | None = None,
               catalog: Catalog | None = None) -> None:
    unknown = [svc for svc in services if svc not in facts.services]
    if unknown:
        raise DevError(
            f"未知服务：{', '.join(unknown)}；可用：{', '.join(sorted(facts.services))}")
    if recreate:
        if compose_env is not None:
            raise DevError(
                ("缺少 .env 必填密钥，拒绝使用占位值重建容器；"
                 "先运行 ./dev init 补齐密钥"))
        if env is not None and catalog is not None:
            selected = facts.closure(services)
            errors = preflight_up(root, facts, env, catalog, selected,
                                  force=False)
            if errors:
                raise DevError(
                    "重建前检查未通过：\n"
                    + "\n".join(f"  - {e}" for e in errors))
        compose(root, ["up", "-d", "--wait", "--wait-timeout", "300",
                       "--force-recreate", *services],
                profiles=["*"], capture=False, check=True, env=compose_env)
        print(f"已重建并启动 {len(services)} 个服务：{', '.join(services)}")
    else:
        compose(root, ["restart", *services], profiles=["*"], capture=False,
                check=True, env=compose_env)
        for svc in services:
            print(f"已重启 {svc}")

# ==================== 展示命令（urls / ps / versions / env） ====================

def print_urls(facts: Facts, catalog: Catalog, env: Env,
               targets: list[str] | None, show_all: bool = False,
               json_output: bool = False) -> int:
    names = resolve_targets(facts, catalog, targets)[0] if targets \
        else sorted(facts.services)
    if not show_all:
        running = set(running_services(facts.project, strict=True))
        names = [n for n in names if n in running]
    host = infra_host(env)
    if json_output:
        data = [
            {"service": name, "kind": kind, "address": address}
            for name in sorted(names)
            for kind, address in endpoints(facts, catalog, name, host)
        ]
        print_json(data)
        return 0
    lines = endpoint_lines(facts, catalog, names, host)
    if not lines:
        print("（没有运行中的服务；先 ./dev up，或加 --all 查看全部端点）")
        return 0
    print(f"  {pad('SERVICE', 18)} {pad('类型', 6)} 地址")
    for line in lines:
        print(line)
    return 0


def print_ps(facts: Facts, catalog: Catalog, env: Env,
             json_output: bool = False) -> int:
    containers = {c.service: c for c in project_containers(facts.project, strict=True)}
    host = infra_host(env)
    rows: list[dict[str, str]] = []
    for name in sorted(facts.services):
        svc = facts.services[name]
        container = containers.get(name)
        state = container.state if container else "未创建"
        health = "—"
        if container:
            status = container.status
            if "(healthy)" in status:
                health = "healthy"
            elif "(unhealthy)" in status:
                health = "unhealthy"
            elif "(health:" in status:
                health = "starting"
        eps = endpoints(facts, catalog, name, host)
        rows.append({
            "service": name, "group": svc.group, "state": state,
            "health": health, "memory": svc.memory_label,
            "endpoint": eps[0][1] if eps else "",
        })
    if json_output:
        print_json(rows)
        return 0
    print((f"  {pad('SERVICE', 18)} {pad('GROUP', 8)} {pad('STATE', 9)} "
           f"{pad('HEALTH', 10)} {pad('MEM', 5)} 端点"))
    for row in rows:
        print((f"  {pad(row['service'], 18)} {pad(row['group'], 8)} "
               f"{pad(row['state'], 9)} {pad(row['health'], 10)} "
               f"{pad(row['memory'], 5)} {row['endpoint']}"))
    return 0


def print_versions(facts: Facts, json_output: bool = False) -> int:
    if json_output:
        data = [
            {"service": name, "image": svc.image, "memory": svc.memory_label,
             "group": svc.group}
            for name, svc in sorted(facts.services.items())
        ]
        print_json(data)
        return 0
    print(f"  {pad('SERVICE', 18)} {pad('IMAGE', 62)} {pad('MEM', 5)} GROUP")
    for name, svc in sorted(facts.services.items()):
        print((f"  {pad(name, 18)} {pad(svc.image, 62)} "
               f"{pad(svc.memory_label, 5)} {svc.group}"))
    return 0


def print_env(facts: Facts, env: Env, json_output: bool = False) -> int:
    sensitive = set(facts.required) | {
        name for name in facts.variables if SENSITIVE_NAME.search(name)}
    rows: list[dict[str, str]] = []
    for name in sorted(sensitive):
        rows.append({"name": name, "type": "密钥", "default": "—",
                     "current": mask(env.get(name)), "source": env.source(name)})
    for name in sorted(set(facts.variables) - sensitive):
        ref = facts.variables[name]
        if name in facts.port_vars:
            typ, default = "端口", str(facts.port_vars[name])
        elif ref.kind == "default":
            typ, default = "可覆盖", ref.value
        else:
            typ, default = "引用", "—"
        value = env.get(name, ref.value if ref.kind == "default" else "")
        rows.append({"name": name, "type": typ, "default": default,
                     "current": value or '""', "source": env.source(name)})
    rows.sort(key=lambda r: r["name"])
    if json_output:
        print_json(rows)
        return 0
    print((f"  {pad('变量', 30)} {pad('类型', 10)} {pad('默认', 26)} "
           f"{pad('当前', 26)} 来源"))
    for row in rows:
        print((f"  {pad(row['name'], 30)} {pad(row['type'], 10)} "
               f"{pad(row['default'], 26)} {pad(row['current'], 26)} {row['source']}"))
    return 0

# ==================== .env 生成（init） ====================

def generate_secret(kind: str) -> str:
    if kind == "token":
        return base64.b64encode(secrets.token_bytes(48)).decode("ascii")
    return secrets.token_urlsafe(24)


def _format_env_value(value: str) -> str:
    # 双引号内需转义反斜杠、引号、$（Compose dotenv 会做变量展开）与控制字符
    escaped = (value.replace("\\", "\\\\").replace('"', '\\"')
               .replace("$", "\\$").replace("\n", "\\n")
               .replace("\r", "\\r").replace("\t", "\\t"))
    return f'"{escaped}"'


def _atomic_write(path: Path, content: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".env.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@dataclass
class _InitPlan:
    """init 的执行清单：各密钥的去向与保留的非密钥行。"""
    kept: list[str]       # 复用已有值
    rotated: list[str]    # 轮换（有旧值但被要求轮换）
    generated: list[str]  # 全新生成
    preserved_lines: list[str]  # 非密钥配置原样保留


def _collect_preserved_lines(path: Path, required: dict[str, str]) -> list[str]:
    """init --force 时，.env 中不属于必填密钥的行原样保留。"""
    preserved: list[str] = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if key and key not in required:
            preserved.append(line)
    return preserved


def _plan_init(path: Path, required: dict[str, str],
               rotate_secrets: bool) -> _InitPlan:
    """决定每个必填密钥是保留、轮换还是新生成。"""
    existing_values = parse_env_file(path) if path.is_file() else {}
    plan = _InitPlan(kept=[], rotated=[], generated=[],
                     preserved_lines=(
                         _collect_preserved_lines(path, required)
                         if path.is_file() else []))
    for name in sorted(required):
        existing = existing_values.get(name)
        if existing and not rotate_secrets:
            plan.kept.append(name)
        elif existing:
            plan.rotated.append(name)
        else:
            plan.generated.append(name)
    return plan


def _render_init_content(root: Path, path: Path, required: dict[str, str],
                         plan: _InitPlan) -> str:
    """按 plan 渲染新 .env 的全部内容。"""
    descriptions = secret_descriptions(root)
    existing_values = parse_env_file(path) if path.is_file() else {}
    disposition = {name: "keep" for name in plan.kept}
    disposition.update({name: "rotate" for name in plan.rotated})
    disposition.update({name: "generate" for name in plan.generated})
    lines = [
        "# dev-infra 本地密钥（由 ./dev init 生成，勿提交）",
        "# 模板见 .env.example；变量说明见 ./dev env",
        "",
    ]
    for name in sorted(required):
        desc = descriptions.get(name, "")
        if desc:
            lines.append(f"# {desc}")
        if disposition[name] == "keep":
            value = existing_values[name]
        else:
            kind = "token" if "TOKEN" in name else "password"
            value = generate_secret(kind)
        lines.append(f"{name}={_format_env_value(value)}")
        lines.append("")
    if plan.preserved_lines:
        lines += ["", "# ---- 原有非密钥配置（init --force 保留）----",
                  *plan.preserved_lines]
    return "\n".join(lines).rstrip("\n") + "\n"


def do_init(root: Path, force: bool = False, rotate_secrets: bool = False) -> int:
    required = load_required(root)
    if not required:
        raise DevError("无法从 compose.yaml 读取必填密钥列表")
    path = Path(root) / ".env"
    if rotate_secrets and not force:
        raise DevError("--rotate-secrets 需要与 --force 同时使用")
    if path.exists() and not force:
        raise DevError((".env 已存在，拒绝覆盖（如需重建请加 --force，默认保留已有密钥；"
                        "显式轮换请加 --force --rotate-secrets）"))
    plan = _plan_init(path, required, rotate_secrets)
    content = _render_init_content(root, path, required, plan)
    _atomic_write(path, content)

    details: list[str] = []
    if plan.kept:
        details.append(f"保留 {len(plan.kept)} 项已有密钥")
    if plan.generated:
        details.append(f"新增 {len(plan.generated)} 项密钥")
    if plan.rotated:
        details.append(f"轮换 {len(plan.rotated)} 项密钥")
    if plan.preserved_lines:
        details.append(f"保留 {len(plan.preserved_lines)} 项非密钥配置")
    print((f"已生成 {path}（{len(required)} 项密钥，权限 0600"
           + ("，" + "，".join(details) if details else "") + "）"))
    if plan.rotated:
        print(("⚠️  已轮换密钥：新密钥与已有数据卷中的密码不一致，"
               "需删卷重建（./dev clean）或改回原密码"))
    elif plan.kept:
        print(("提示：已有密钥保持不变；如需轮换请使用 --force --rotate-secrets"
               "（轮换后需处理数据卷密码不一致）"))
    print("下一步：./dev up")
    return 0

# ==================== doctor ====================

def do_doctor(root: Path, facts: Facts, env: Env, catalog: Catalog,
              json_output: bool = False) -> int:
    results = check_runtime()
    results += check_env_file(root, env, facts)
    results.append(CheckResult("compose 配置", "PASS",
                               f"{len(facts.services)} 个服务"))
    results += check_invariants(facts)
    results += catalog_issues(catalog, facts)
    results += check_images(facts, catalog)
    results += check_ports(facts)
    results += check_memory(facts)
    results += check_rocketmq_host(env, running_services(facts.project))
    if json_output:
        print_json([
            {"name": r.name, "status": r.status, "message": r.message,
             "fix": r.fix} for r in results])
        return 0 if not any(r.status == "FAIL" for r in results) else 1
    return 0 if print_results(results) else 1


def _exec_or_logs(root: Path, args: list[str], service: str,
                  success_hint: str | None) -> int:
    """exec/logs 的共享形状：非零退出时区分「未知服务」与「未运行」。

    success_hint 为 None 时用 exec 专用文案（含子进程退出码）。
    """
    compose_env = light_compose_env(root)
    proc = compose(root, args, profiles=["*"], capture=False, check=False,
                   env=compose_env)
    if proc.returncode == 0:
        return 0
    known = compose_services(root, env=compose_env)
    if known and service not in known:
        raise DevError(f"未知服务：{service}；可用：{', '.join(sorted(known))}")
    if success_hint is not None:
        print(f"提示：{service} {success_hint}", file=sys.stderr)
    else:
        print((f"提示：{service} 可能未运行，或容器内命令退出码为 "
               f"{proc.returncode}（先 ./dev ps 检查）"), file=sys.stderr)
    return proc.returncode

# ==================== 轻量直通命令（exec / logs / clean，不加载 facts） ====================

def strip_leading_dash(args: list[str]) -> list[str]:
    """去掉 argparse REMAINDER 捕获到的前导 `--`。"""
    return args[1:] if args and args[0] == "--" else args


def run_exec(root: Path, service: str, raw_cmd: list[str]) -> int:
    command = strip_leading_dash(raw_cmd)
    if not command:
        raise DevError("用法：./dev exec <服务> -- <命令...>")
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    # exec 的提示含子进程退出码，传 None 走共享形状里的专门文案。
    return _exec_or_logs(
        root, ["exec", "-it" if tty else "-T", service, *command], service,
        None)


def run_logs(root: Path, service: str, follow: bool, tail: int | None) -> int:
    log_args = ["logs"]
    if follow:
        log_args.append("-f")
    if tail is not None:
        if tail < 0:
            raise DevError("--tail 不能为负数")
        log_args += ["--tail", str(tail)]
    log_args.append(service)
    return _exec_or_logs(root, log_args, service, "可能未运行（先 ./dev ps 检查）")


def run_clean(root: Path, yes: bool) -> int:
    if not yes:
        print("⚠️  这会删除项目全部容器、网络与命名卷（MySQL/ES/Kafka 等数据不可逆）！")
        try:
            ans = input("确认继续？输入 yes: ")
        except EOFError:
            ans = ""
        if ans.strip() != "yes":
            print("已取消")
            return 1
    compose_env = light_compose_env(root)
    compose(root, ["down", "-v", "--remove-orphans"], profiles=["*"],
            capture=False, check=True, env=compose_env)
    print("已清理全部容器、网络与数据卷")
    return 0


def light_compose_env(root: Path,
                      required: dict[str, str] | None = None
                      ) -> dict[str, str] | None:
    """只读/拆除命令用的占位 env：缺失密钥时以占位值填充进程环境。

    读取 .env 判断必填密钥是否齐全，齐全则返回 None（compose 直接用
    进程环境），缺失则返回占位 dict。required 可由调用方传入以省去
    一次 compose config 子进程。
    """
    env = Env.load(root)
    required = load_required(root) if required is None else required
    if all(env.get(name) for name in required):
        return None
    return placeholder_env(root, required)
