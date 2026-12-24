"""纯配置规则：密钥强度、主机/BIND 合法性、端口解析与脱敏。"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import re

from .specs import VarSpec

SENSITIVE_NAME = re.compile(r"(PASSWORD|PASSWD|TOKEN|SECRET|KEY)", re.I)
_URL_SAFE_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_DIGITS_RE = re.compile(r"\d+")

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


def mask(value: str | None) -> str:
    if value is None:
        return ""
    return '""' if value == "" else "********"


def parse_version(text: str | None) -> tuple[int, ...]:
    if not text:
        return ()
    return tuple(int(m.group(0)) for m in _DIGITS_RE.finditer(text))[:3]


def compose_version_ok(version: str | None, minimum: tuple[int, int]) -> bool:
    parsed = parse_version(version)
    if len(parsed) < 2:
        return False
    if parsed[0] != minimum[0]:
        return parsed[0] > minimum[0]
    return parsed[1] >= minimum[1]


def weak_secret_reason(value: str, spec: VarSpec) -> str | None:
    """按变量声明的 schema 规则检查密钥强度；通过返回 None。"""
    low = value.lower()
    if "change-me" in low or "changeme" in low:
        return "仍是模板占位符"
    if low in KNOWN_DEFAULTS:
        return f"是公知默认值 {value!r}"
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
            return f"不是合法 Base64（要求 Base64 且解码后 >= {spec.base64_min_bytes} 字节）"
        if len(decoded) < spec.base64_min_bytes:
            return f"解码后不足 {spec.base64_min_bytes} 字节"
    if spec.url_safe and not _URL_SAFE_RE.match(value):
        return "含 URL 特殊字符，会破坏连接串（仅允许 A-Za-z0-9._~-）"
    return None


def validate_bind_addr(value: str) -> str | None:
    """BIND_ADDR 只接受 IPv4（Compose 端口 host_ip 不接受 localhost/主机名）。"""
    if not value:
        return None
    try:
        _ = ipaddress.IPv4Address(value)
    except ValueError:
        return "BIND_ADDR 必须是 IPv4 地址（如 127.0.0.1、0.0.0.0）"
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
        if ".." in value or any(
            label.startswith("-") or label.endswith("-") for label in value.split(".")
        ):
            return f"{name} 主机名格式非法"
    return None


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


def is_unpinned_image(image: str) -> bool:
    last = image.rsplit("/", 1)[-1]
    return ":" not in last or image.endswith(":latest")


def redact_secrets(text: str, secrets: list[str] | tuple[str, ...]) -> str:
    """把日志/报错文本中出现的非空密钥原文替换为掩码（用于失败诊断日志脱敏）。"""
    out = text
    # 长密钥优先替换，避免短密钥是长密钥子串时破坏长密钥匹配
    for val in sorted((v for v in secrets if v), key=len, reverse=True):
        out = out.replace(val, "********")
    return out
