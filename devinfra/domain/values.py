"""枚举与秘密封装（纯定义，零 IO）。"""

from __future__ import annotations

from enum import StrEnum
from typing import ClassVar, final

CORE_GROUP = "core"


@final
class Secret:
    """密钥值对象：repr/str 恒脱敏，仅显式 expose() 返回原文。

    放在 SettingsSnapshot.secrets 中单独存放，与非密钥 values 隔离，
    避免调试输出、异常局部变量或 repr() 泄露明文。
    """

    __slots__: ClassVar[tuple[str, ...]] = ("_value",)

    def __init__(self, value: str) -> None:
        self._value: str = value

    def expose(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return 'Secret("********")'

    def __str__(self) -> str:
        return "********"

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and self._value == other._value

    def __hash__(self) -> int:
        return hash(self._value)


class VarKind(StrEnum):
    SECRET = "secret"
    PORT = "port"
    BIND = "bind"
    HOST = "host"
    STRING = "string"


class Severity(StrEnum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    INFO = "INFO"
