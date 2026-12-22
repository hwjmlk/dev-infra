"""`.env` 解析、密钥说明与脱敏。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal, overload

# Compose 插值表达式语法在此定义（本模块是解析底层）；facts.py 引用它提取变量。
VAR_EXPR = re.compile((
    r"\$\$"
    r"|\$\{(?P<braced>[A-Za-z_]\w*)"
    r"(?:(?P<colon>:?)(?P<op>[-?+])(?P<arg>[^}]*))?\}"
    r"|\$(?P<bare>[A-Za-z_]\w*)"
))

SENSITIVE_NAME = re.compile(r"(PASSWORD|PASSWD|TOKEN|SECRET|KEY)", re.I)
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXPORT_RE = re.compile(r"^export\s+")
_EXPAND_RE = VAR_EXPR
_DOUBLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}


@dataclass
class Env:
    file_values: dict[str, str] = field(default_factory=dict)
    process_values: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    parse_issues: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, root: Path, process_values: dict[str, str] | None = None) -> "Env":
        proc = dict(os.environ) if process_values is None else dict(process_values)
        values, issues = parse_env_file(Path(root) / ".env", process_values=proc,
                                        return_issues=True)
        return cls(values, proc, issues)

    def get(self, name: str, default: str | None = None) -> str | None:
        if name in self.process_values:
            return self.process_values[name]
        if name in self.file_values:
            return self.file_values[name]
        return default

    def source(self, name: str) -> str:
        if name in self.process_values:
            return "进程环境"
        if name in self.file_values:
            return ".env"
        return "默认值"


def _expand(value: str, lookup: Callable[[str], str | None], *, allow_expand: bool) -> str:
    if not allow_expand:
        return value
    out: list[str] = []
    pos = 0
    while pos < len(value):
        char = value[pos]
        if char == "\\" and pos + 1 < len(value) and value[pos + 1] == "$":
            out.append("$")
            pos += 2
            continue
        match = _EXPAND_RE.match(value, pos)
        if not match:
            out.append(char)
            pos += 1
            continue
        token = match.group(0)
        if token == "$$":
            out.append("$")
            pos = match.end()
            continue
        name = match.group("braced") or match.group("bare")
        if not name:
            out.append(token)
            pos = match.end()
            continue
        current = lookup(name)
        op = match.group("op")
        colon = match.group("colon") or ""
        arg = match.group("arg") or ""
        if op is None:
            replacement = current or ""
        elif op == "-":
            unset = current is None or (colon == ":" and current == "")
            replacement = arg if unset else current or ""
        elif op == "?":
            unset = current is None or (colon == ":" and current == "")
            if unset:
                # 保留字面表达式：由调用方记入解析问题。
                out.append(token)
                pos = match.end()
                continue
            replacement = current or ""
        elif op == "+":
            present = current is not None and (colon != ":" or current != "")
            replacement = arg if present else ""
        else:  # pragma: no cover - defensive
            replacement = current or ""
        out.append(replacement)
        pos = match.end()
    return "".join(out)


def _decode_double(raw: str, lookup: Callable[[str], str | None]) -> str:
    # 展开前先保护转义的美元符，之后再解码转义序列。
    sentinel = "\x00DOLLAR\x00"
    protected = raw.replace("\\$", sentinel)
    expanded = _expand(protected, lookup, allow_expand=True)
    out: list[str] = []
    pos = 0
    while pos < len(expanded):
        char = expanded[pos]
        if char == "\\" and pos + 1 < len(expanded):
            nxt = expanded[pos + 1]
            out.append(_DOUBLE_ESCAPES.get(nxt, nxt))
            pos += 2
            continue
        out.append(char)
        pos += 1
    return "".join(out).replace(sentinel, "$")


def _find_closing_quote(content: str, quote: str) -> int:
    pos = 0
    while pos < len(content):
        char = content[pos]
        if quote == '"' and char == "\\":
            pos += 2
            continue
        if char == quote:
            return pos
        pos += 1
    return -1


def _parse_value(raw_val: str, lines: list[str], index: int,
                 lookup: Callable[[str], str | None],
                 issues: list[str], lineno: int) -> tuple[str, int]:
    """解析单个值；多行引号会继续消费后续行。"""
    if not raw_val:
        return "", index
    if raw_val[0] not in ("'", '"'):
        comment = re.search(r"(?:^|\s)#", raw_val)
        if comment:
            raw_val = raw_val[:comment.start()].rstrip()
        value = _expand(raw_val, lookup, allow_expand=True)
        if "${" in value and re.search(r"\$\{[^}]*[?]", raw_val):
            issues.append(f"第 {lineno} 行包含未解析的必需变量表达式")
        return value, index

    quote = raw_val[0]
    content = raw_val[1:]
    consumed = index
    while True:
        end = _find_closing_quote(content, quote)
        if end != -1:
            break
        if consumed + 1 >= len(lines):
            issues.append(f"第 {lineno} 行引号未闭合")
            end = len(content)
            break
        consumed += 1
        content += "\n" + lines[consumed]
    raw_content = content[:end]
    trailing = content[end + 1:].strip() if end < len(content) else ""
    if trailing and not trailing.startswith("#"):
        issues.append(f"第 {lineno} 行引号后存在多余内容")
    if quote == "'":
        value = raw_content
    else:
        value = _decode_double(raw_content, lookup)
        if re.search(r"\$\{[^}]*[?]", raw_content):
            issues.append(f"第 {lineno} 行包含未解析的必需变量表达式")
    return value, consumed


@overload
def parse_env_file(path: Path, *, process_values: dict[str, str] | None = None,
                   return_issues: Literal[False] = False) -> dict[str, str]: ...


@overload
def parse_env_file(path: Path, *, process_values: dict[str, str] | None = None,
                   return_issues: Literal[True]) -> tuple[dict[str, str], list[str]]: ...


@overload
def parse_env_file(path: Path, *, process_values: dict[str, str] | None = None,
                   return_issues: bool) -> dict[str, str] | tuple[dict[str, str], list[str]]: ...


def parse_env_file(path: Path, *, process_values: dict[str, str] | None = None,
                   return_issues: bool = False
                   ) -> dict[str, str] | tuple[dict[str, str], list[str]]:
    """按 Compose 风格的引号与插值规则解析 dotenv 文件。

    支持 ``export`` 前缀、注释、单/双引号、双引号内转义、多行引号值，
    以及 ``${VAR}``/``$VAR``/``${VAR:-default}`` 展开。
    """
    data: dict[str, str] = {}
    issues: list[str] = []
    path = Path(path)
    if not path.is_file():
        return (data, issues) if return_issues else data
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        issues.append("文件不是合法的 UTF-8 文本")
        return (data, issues) if return_issues else data
    lines = text.splitlines()
    proc = dict(os.environ) if process_values is None else dict(process_values)

    def lookup(name: str) -> str | None:
        if name in proc:
            return proc[name]
        return data.get(name)

    index = 0
    while index < len(lines):
        lineno = index + 1
        raw = lines[index]
        line = raw.strip()
        if not line or line.startswith("#"):
            index += 1
            continue
        line = _EXPORT_RE.sub("", line, count=1).strip()
        if "=" not in line:
            issues.append(f"第 {lineno} 行缺少 '='")
            index += 1
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not _KEY_RE.match(key):
            issues.append(f"第 {lineno} 行变量名非法：{key!r}")
            index += 1
            continue
        raw_val = raw_val.strip()
        value, consumed = _parse_value(raw_val, lines, index, lookup, issues, lineno)
        data[key] = value
        index = consumed + 1
    return (data, issues) if return_issues else data


def mask(value: str | None) -> str:
    if value is None:
        return ""
    return '""' if value == "" else "********"


def secret_descriptions(root: Path) -> dict[str, str]:
    path = Path(root) / ".env.example"
    descriptions: dict[str, str] = {}
    if not path.is_file():
        return descriptions
    comments: list[str] = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line.startswith("#"):
            text = line.lstrip("#").strip()
            if text:
                comments.append(text)
            continue
        if not line:
            comments = []
            continue
        if "=" in line:
            key = line.split("=", 1)[0].strip()
            if re.match(r"^[A-Z][A-Z0-9_]*$", key):
                descriptions[key] = "；".join(comments)
            comments = []
    return descriptions
