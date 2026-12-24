"""密钥生成、init 与 .env.example 渲染（纯内容构造 + EnvStore 写入）。"""

from __future__ import annotations

import base64
import secrets
from dataclasses import dataclass
from pathlib import Path

from ..domain.dotenv import EnvDocument
from ..domain.settings import weak_secret_reason
from ..domain.specs import Spec, VarSpec
from ..domain.values import VarKind
from ..errors import DevError, UsageError
from .context import AppContext


def generate_secret_for(var: VarSpec) -> str:
    """按声明的 generator 生成密钥，并循环确保通过自身强度规则（消除小概率弱词碰撞）。"""
    while True:
        if var.generator == "base64":
            value = base64.b64encode(secrets.token_bytes(48)).decode("ascii")
        else:
            value = secrets.token_urlsafe(24)
        if weak_secret_reason(value, var) is None:
            return value


def format_env_value(value: str) -> str:
    """双引号包裹并转义 $、反斜杠、引号与控制字符，避免 dotenv 二次展开。"""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def render_env_example(spec: Spec, port_defaults: dict[str, int] | None = None) -> str:
    """由 spec.toml 生成 .env.example（密钥占位 + 可选变量注释说明）。

    kind=port 的默认值由 compose.yaml 推导后通过 port_defaults 传入；获取不到时给说明占位。
    """
    defaults_map = port_defaults or {}
    lines = [
        "# ============================================================",
        "# dev-infra 环境变量模板（由 ./dev init --example 从 spec.toml 生成）",
        "#",
        "# 本文件只列出密钥占位值；./dev init 会生成强随机密钥并写入 .env（权限 0600）。",
        "# 端口、BIND_ADDR、INFRA_HOST 等可选变量默认值见下方注释或 ./dev env。",
        "# 不要设置 COMPOSE_PROJECT_NAME：项目名由 compose.yaml 顶层 name 决定。",
        "# ============================================================",
        "",
    ]
    for name, var in spec.vars.items():
        if not var.is_secret:
            continue
        if var.desc:
            lines.append(f"# {var.desc}")
        lines.append(f"{name}={var.example_value}")
        lines.append("")

    lines += ["# ---- 可选变量（有默认值，按需在 .env 中设置）----"]
    for name, var in spec.vars.items():
        if var.is_secret:
            continue
        if var.kind is VarKind.PORT:
            pv = defaults_map.get(name)
            default = str(pv) if pv is not None else "<compose.yaml 默认>"
        else:
            default = var.default if var.default != "" else '""'
        desc = f"  # {var.desc}" if var.desc else ""
        lines.append(f"#   {name}={default}{desc}")
    lines += [
        "#",
        "# 局域网访问提示：BIND_ADDR=0.0.0.0 需配合 INFRA_HOST=<宿主机 LAN IP>；",
        "# 在线修改运行中 MySQL 密码请用 ./dev rotate-secret mysql（仅改文件密码用 init --force --rotate-secrets）",
        "# 修改 BIND_ADDR / INFRA_HOST / ROCKETMQ_HOST / 端口 / 密码后需执行 ./dev up <服务>",
        "# 或 ./dev restart <服务> --recreate 重建容器使配置生效。",
    ]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class InitResult:
    path: Path
    total_secrets: int
    kept: tuple[str, ...] = ()
    generated: tuple[str, ...] = ()
    rotated: tuple[str, ...] = ()
    preserved_count: int = 0
    example_written: bool = False


def write_example(ctx: AppContext) -> InitResult:
    with ctx.lock.lock("init --example"):
        return _write_example_locked(ctx)


def _write_example_locked(ctx: AppContext) -> InitResult:
    try:
        port_defaults = {pv.var: pv.default_port for pv in ctx.compose.model().port_vars}
    except DevError:
        port_defaults = {}
    ctx.env_store.write_example(render_env_example(ctx.spec, port_defaults))
    return InitResult(
        path=ctx.env_store.example_path,
        total_secrets=len(ctx.spec.secret_names),
        example_written=True,
    )


def init_env(ctx: AppContext, *, force: bool = False, rotate_secrets: bool = False) -> InitResult:
    """在排他写锁内生成/更新 .env，与 up/down 等变更互斥，杜绝并发读写撕裂。"""
    with ctx.lock.lock("init"):
        return _init_env_locked(ctx, force=force, rotate_secrets=rotate_secrets)


def _init_env_locked(
    ctx: AppContext, *, force: bool = False, rotate_secrets: bool = False
) -> InitResult:
    spec = ctx.spec
    secrets_names = list(spec.secret_names)
    if not secrets_names:
        raise DevError("spec.toml 中未声明任何密钥变量")
    if rotate_secrets and not force:
        raise UsageError("--rotate-secrets 需要与 --force 同时使用")

    env_path = ctx.env_store.dotenv_path
    if ctx.env_store.dotenv_exists() and not force:
        raise DevError(
            ".env 已存在，拒绝覆盖（如需补齐加 --force，默认保留已有密钥；"
            + "显式轮换全部密钥请加 --force --rotate-secrets）",
            code="dotenv_exists",
        )

    raw_before = ctx.env_store.read_text() if ctx.env_store.dotenv_exists() else ""
    doc = EnvDocument.parse(raw_before)
    secret_set = set(secrets_names)
    preserved_count = sum(1 for k in doc.keys() if k not in secret_set)

    kept: list[str] = []
    rotated: list[str] = []
    generated: list[str] = []
    for name in secrets_names:
        var = spec.vars[name]
        old = doc.raw_get(name) or ""
        if old and not rotate_secrets:
            # 原位保留用户原有行（含引号/注释），避免二次转义
            kept.append(name)
            continue
        value = generate_secret_for(var)
        if old:
            rotated.append(name)
        else:
            generated.append(name)
        doc.set(name, format_env_value(value))

    text = doc.render()
    if not raw_before.strip():
        text = (
            "# dev-infra 本地密钥（由 ./dev init 生成，勿提交）\n"
            + "# 模板见 .env.example；变量说明见 ./dev env\n\n"
            + text
        )
    ctx.env_store.write_env_atomic(text)
    ctx.compose.invalidate_cache()
    return InitResult(
        path=env_path,
        total_secrets=len(secrets_names),
        kept=tuple(kept),
        generated=tuple(generated),
        rotated=tuple(rotated),
        preserved_count=preserved_count,
    )
