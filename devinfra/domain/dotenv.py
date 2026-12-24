"""EnvDocument：.env 文本的保真结构化编辑（纯函数数据，不做 dotenv 插值求值）。

职责边界：
- 只负责解析行首 KEY= 的键名与简单标量、保留其它行（注释/空行/未修改配置）的原文与顺序。
- 值的有效语义（变量展开、引号转义、进程环境覆盖）始终由 docker compose config --environment 决定。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


@dataclass
class _Line:
    raw: str
    key: str = ""
    value: str = ""


def _parse_line(raw: str) -> _Line:
    m = _LINE_RE.match(raw)
    if not m:
        return _Line(raw=raw)
    key, val = m.group(1), m.group(2).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        val = val[1:-1]
    else:
        val = val.split(" #", 1)[0].strip()
    return _Line(raw=raw, key=key, value=val)


class EnvDocument:
    """保留注释与行序的 .env 文本模型；同一键重复出现时 set 会合并到首行并去掉重复行。"""

    def __init__(self, lines: list[_Line]) -> None:
        self._lines: list[_Line] = lines

    @classmethod
    def parse(cls, text: str) -> EnvDocument:
        return cls([_parse_line(line) for line in text.splitlines()])

    def keys(self) -> frozenset[str]:
        return frozenset(line.key for line in self._lines if line.key)

    def raw_values(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for line in self._lines:
            if line.key:
                out[line.key] = line.value
        return out

    def raw_get(self, key: str) -> str | None:
        found: str | None = None
        for line in self._lines:
            if line.key == key:
                found = line.value
        return found

    def set(self, key: str, rhs: str) -> None:
        """把 key=rhs 写入首处已有行并移除后续重复行；不存在则追加到末尾。rhs 由调用方决定引号转义。"""
        new_line = _parse_line(f"{key}={rhs}")
        found = False
        out: list[_Line] = []
        for line in self._lines:
            if line.key == key:
                if not found:
                    out.append(new_line)
                    found = True
                continue
            out.append(line)
        if not found:
            while out and out[-1].raw == "" and len(out) >= 2 and out[-2].raw == "":
                out.pop()
            out.append(new_line)
        self._lines = out

    def render(self) -> str:
        raws = [line.raw for line in self._lines]
        while raws and raws[-1] == "":
            raws.pop()
        return ("\n".join(raws) + "\n") if raws else ""
