""".env 保真编辑、密钥生成与强度校验、spec.toml 读取与 .env.example 渲染。"""

from __future__ import annotations

import base64
import binascii
import contextlib
import os
import re
import secrets
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .docker import (
    DOTENV_PATH,
    EXAMPLE_PATH,
    ROOT,
    DevError,
    UsageError,
    clear_config_cache,
    compose_config,
)

SPEC_PATH = ROOT / "spec.toml"

_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_URL_SAFE_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
_DEFAULT_REF_RE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")
_UNESCAPE = {"n": "\n", "r": "\r", "t": "\t", "$": "$", '"': '"', "\\": "\\"}

WEAK_WORDS = frozenset({"123456", "password", "admin", "root", "secret", "changeme"})
KNOWN_DEFAULTS = frozenset(
    {
        "serveridentity",
        "security",
        "nacos",
        "identity",
        "default",
        "secretkey012345678901234567890123456789012345678901234567890123456789",
        "minioadmin",
        "minio123456",
        "rustfs",
        "rustfs123456",
        "minioadmin123",
        "admin",
        "root",
        "guest",
        "changeme",
        "password",
        "123456",
        "redis",
        "postgres",
        "mongodb",
        "rabbitmq",
    }
)


@dataclass(frozen=True)
class SecretSpec:
    name: str
    desc: str = ""
    example: str = ""
    generator: str = "urlsafe"
    min_length: int = 12
    url_safe: bool = False
    base64_min_bytes: int = 0

    @property
    def example_value(self) -> str:
        return self.example or f"change-me-{self.name.lower().replace('_', '-')}"


@dataclass(frozen=True)
class SlotSpec:
    name: str
    members: tuple[str, ...]
    label: str = ""


@dataclass(frozen=True)
class Spec:
    secrets: dict[str, SecretSpec]
    slots: dict[str, SlotSpec]

    @property
    def secret_names(self) -> tuple[str, ...]:
        return tuple(self.secrets)


def load_spec(path: Path | None = None) -> Spec:
    """读取并轻量校验 spec.toml；格式非法时给出带字段路径的明确报错。"""
    p = path or SPEC_PATH
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise DevError(f"缺少 {p.name}") from None
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise DevError(f"{p.name} 读取失败：{exc}") from None

    raw_secrets = data.get("secrets", {})
    raw_slots = data.get("slots", {})
    if not isinstance(raw_secrets, dict) or not isinstance(raw_slots, dict):
        raise DevError("spec.toml 中 [secrets] 与 [slots] 必须是 table")

    secrets_map = _parse_secret_specs(raw_secrets)
    slots_map = _parse_slot_specs(raw_slots)
    return Spec(secrets=secrets_map, slots=slots_map)


def _parse_secret_specs(raw_secrets: dict[str, Any]) -> dict[str, SecretSpec]:
    secrets_map: dict[str, SecretSpec] = {}
    for name, meta in raw_secrets.items():
        if not isinstance(meta, dict):
            raise DevError(f"spec.toml [secrets.{name}] 必须是 table")
        gen = meta.get("generator", "urlsafe")
        if gen not in ("urlsafe", "base64"):
            raise DevError(f"spec.toml secrets.{name}.generator 只能是 urlsafe 或 base64")
        min_len = meta.get("min_length", 12)
        b64_min = meta.get("base64_min_bytes", 0)
        url_safe = meta.get("url_safe", False)
        desc = meta.get("desc", "")
        example = meta.get("example", "")
        if (
            not isinstance(min_len, int)
            or isinstance(min_len, bool)
            or not isinstance(b64_min, int)
            or isinstance(b64_min, bool)
            or min_len < 1
            or b64_min < 0
        ):
            raise DevError(
                f"spec.toml secrets.{name} 的 min_length 须为 >=1 整数、base64_min_bytes 须为 >=0 整数"
            )
        if (
            not isinstance(url_safe, bool)
            or not isinstance(desc, str)
            or not isinstance(example, str)
        ):
            raise DevError(f"spec.toml secrets.{name} 的 desc/example/url_safe 类型错误")
        secrets_map[name] = SecretSpec(
            name=name,
            desc=desc,
            example=example,
            generator=gen,
            min_length=min_len,
            url_safe=url_safe,
            base64_min_bytes=b64_min,
        )

    return secrets_map


def _parse_slot_specs(raw_slots: dict[str, Any]) -> dict[str, SlotSpec]:
    slots_map: dict[str, SlotSpec] = {}
    for name, meta in raw_slots.items():
        if not isinstance(meta, dict) or not isinstance(meta.get("members"), list):
            raise DevError(f"spec.toml [slots.{name}] 必须声明 members 数组")
        members = tuple(str(m) for m in meta["members"])
        if len(set(members)) < 2:
            raise DevError(f"spec.toml 互斥槽位 {name} 至少需要 2 个不同成员")
        label = meta.get("label", "")
        slots_map[name] = SlotSpec(
            name=name, members=members, label=label if isinstance(label, str) else ""
        )

    return slots_map


def is_placeholder_secret(value: str, spec: SecretSpec | None = None) -> bool:
    """只把模板占位值（或 change-me 前缀）视为占位符，不误伤恰好含 changeme 子串的自设强密码。"""
    low = value.lower()
    if spec is not None and low == spec.example_value.lower():
        return True
    return low.startswith("change-me") or low.startswith("changeme-") or low == "changeme"


def weak_secret_reason(value: str, spec: SecretSpec) -> str | None:
    low = value.lower()
    if is_placeholder_secret(value, spec):
        return "仍是模板占位符"
    if low in KNOWN_DEFAULTS:
        return "是公知默认口令"
    if len(value) < spec.min_length:
        return f"长度不足 {spec.min_length} 位"
    if value.isdigit():
        return "纯数字"
    if len(set(value)) < 6:
        return "字符种类过少"
    for word in sorted(WEAK_WORDS):
        if word in low:
            return f"包含常见弱口令片段 {word!r}"
    if spec.base64_min_bytes > 0:
        try:
            decoded = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            return f"不是合法 Base64（要求解码后 >= {spec.base64_min_bytes} 字节）"
        if len(decoded) < spec.base64_min_bytes:
            return f"Base64 解码后不足 {spec.base64_min_bytes} 字节"
    if spec.url_safe and not _URL_SAFE_RE.match(value):
        return "含 URL 特殊字符，会破坏连接串（仅允许 A-Za-z0-9._~-）"
    return None


def generate_secret(spec: SecretSpec) -> str:
    while True:
        value = (
            base64.b64encode(secrets.token_bytes(48)).decode("ascii")
            if spec.generator == "base64"
            else secrets.token_urlsafe(24)
        )
        if weak_secret_reason(value, spec) is None:
            return value


def parse_dotenv_line(raw: str) -> tuple[str, str]:
    """解析一行 dotenv（标量去引号/去行内 # 注释，双引号转义对齐 Compose；不展开变量）。

    支持 KEY="val" # 注释、KEY='val'、KEY=val # 注释；非键值行返回 ("", "")。
    真实插值语义由 docker compose config 决定。
    """
    m = _LINE_RE.match(raw)
    if not m:
        return "", ""
    key, val = m.group(1), m.group(2).strip()
    if val.startswith('"'):
        chars: list[str] = []
        i = 1
        while i < len(val):
            ch = val[i]
            if ch == "\\" and i + 1 < len(val):
                nxt = val[i + 1]
                chars.append(_UNESCAPE.get(nxt, "\\" + nxt))
                i += 2
                continue
            if ch == '"':
                rest = val[i + 1 :].strip()
                if not rest or rest.startswith("#"):
                    return key, "".join(chars)
                break
            chars.append(ch)
            i += 1
    elif val.startswith("'"):
        end = val.find("'", 1)
        if end > 0:
            rest = val[end + 1 :].strip()
            if not rest or rest.startswith("#"):
                return key, val[1:end]
    val = val.split(" #", 1)[0].strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        val = val[1:-1]
    return key, val


def parse_dotenv(text: str) -> dict[str, str]:
    """解析 .env 全文为键值字典；同一键多次出现时后者覆盖前者（与 shell source 语义一致）。"""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        key, val = parse_dotenv_line(raw)
        if key:
            out[key] = val
    return out


def format_env_value(value: str) -> str:
    """双引号包裹并转义 $、反斜杠、引号与换行，避免 dotenv 二次展开。"""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _iter_strings(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        out: list[str] = []
        for v in node.values():
            out.extend(_iter_strings(v))
        return out
    if isinstance(node, list):
        out = []
        for v in node:
            out.extend(_iter_strings(v))
        return out
    return []


def compose_var_defaults() -> dict[str, str]:
    """从 compose.yaml 原始字符串（--no-interpolate）提取 ${VAR:-default} 默认值。"""
    raw_services = compose_config(raw=True).get("services", {})
    defaults: dict[str, str] = {}
    for leaf in _iter_strings(raw_services):
        for m in _DEFAULT_REF_RE.finditer(leaf):
            defaults.setdefault(m.group(1), m.group(2))
    return defaults


def render_example(spec: Spec, defaults: dict[str, str] | None = None) -> str:
    defaults = compose_var_defaults() if defaults is None else defaults
    lines = [
        "# ============================================================",
        "# dev-infra 环境变量模板（由 ./dev init --example 生成，勿手工与代码不同步）",
        "#",
        "# 下方密钥占位不可直接用于启动；执行 ./dev init 会生成强随机密钥并写入 .env（0600）。",
        "# 下方可选变量默认全部注释，按需取消注释后修改。",
        "# 不要设置 COMPOSE_PROJECT_NAME：项目名由 compose.yaml 顶层 name 决定。",
        "# ============================================================",
        "",
    ]
    for name, s in spec.secrets.items():
        if s.desc:
            lines.append(f"# {s.desc}")
        lines.append(f"{name}={s.example_value}")
        lines.append("")

    lines += ["# ---- 可选变量（下面每行即 变量=默认值，按需取消行首 # 启用）----"]
    ordered_keys = ["BIND_ADDR", "INFRA_HOST", "ROCKETMQ_HOST"]
    ordered_keys += sorted(k for k in defaults if k.endswith("_PORT") and k not in ordered_keys)
    ordered_keys += sorted(k for k in defaults if k not in ordered_keys)
    for k in ordered_keys:
        if k in spec.secrets or k == "COMPOSE_PROJECT_NAME":
            continue
        val = defaults.get(k, "") or '""'
        lines.append(f"# {k}={val}")

    lines += [
        "#",
        "# 提示：修改密码/端口/BIND_ADDR 后需执行 ./dev up <服务>（或 --recreate）使容器重建生效。",
        "# 如需在库内改 MySQL root 密码，推荐停止 mysql、删除 mysql-data 卷后重新 init 并启动（本机数据可丢弃时最可靠）。",
    ]
    return "\n".join(lines) + "\n"


def write_atomic(path: Path, content: str, mode: int) -> None:
    """先写同目录临时文件再原子替换；纯文件操作，不掺杂 compose 缓存副作用，fd 在所有异常分支关闭。"""
    try:
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    except OSError as exc:
        raise DevError(f"创建临时文件失败：{exc}") from None
    fd_owned = True
    try:
        os.fchmod(fd, mode)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd_owned = False  # fd 所有权移交 handle，退出 with 时统一关闭
        with handle:
            handle.write(content)
        os.replace(tmp, path)  # 原子替换目录项（inode 变为新临时文件），0600/0644 权限随之生效
    except OSError as exc:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise DevError(f"写入 {path.name} 失败：{exc}") from None


def write_example(spec: Spec, defaults: dict[str, str] | None = None) -> Path:
    write_atomic(EXAMPLE_PATH, render_example(spec, defaults), 0o644)
    return EXAMPLE_PATH


def init_env(
    spec: Spec, *, force: bool = False, rotate: bool = False
) -> tuple[list[str], list[str], list[str]]:
    """生成/补齐 .env。返回 (新生成, 保留, 重新生成) 三组密钥名列表。"""
    if rotate and not force:
        raise UsageError("--rotate 需要与 --force 同时使用")
    exists = DOTENV_PATH.is_file()
    if exists and not force:
        raise DevError(
            ".env 已存在，拒绝覆盖（补齐缺失密钥用 --force；重写全部密钥用 --force --rotate）"
        )

    raw_before = DOTENV_PATH.read_text(encoding="utf-8-sig") if exists else ""
    existing = parse_dotenv(raw_before)

    updated: dict[str, str] = {}
    generated, kept, rotated = [], [], []
    for name, s in spec.secrets.items():
        old = existing.get(name, "")
        # --force 保留用户已有密钥；但仍是模板占位符的值必定会被预检拦截，直接重新生成
        if old and not rotate and not is_placeholder_secret(old, s):
            kept.append(name)
        else:
            updated[name] = format_env_value(generate_secret(s))
            (rotated if old else generated).append(name)

    # 原位替换已有键、去除密钥重复行（含保留未改动的密钥）、保留注释与非密钥变量行
    out_lines: list[str] = []
    seen: set[str] = set()
    for raw in raw_before.splitlines():
        key, _ = parse_dotenv_line(raw)
        if key in updated:
            if key not in seen:
                out_lines.append(f"{key}={updated[key]}")
                seen.add(key)
            continue
        if key in spec.secrets:
            if key in seen:
                continue
            seen.add(key)
        out_lines.append(raw)
    for key, val in updated.items():
        if key not in seen:
            out_lines.append(f"{key}={val}")

    text = "\n".join(out_lines).strip("\n") + "\n"
    if not raw_before.strip():
        text = (
            "# dev-infra 本地密钥（由 ./dev init 生成，勿提交）\n# 可选变量模板见 .env.example\n\n"
            + text
        )
    write_atomic(DOTENV_PATH, text, 0o600)
    clear_config_cache()
    return generated, kept, rotated
