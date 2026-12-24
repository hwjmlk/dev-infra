"""FileEnvStore：.env / .env.example 文件读写（EnvStorePort 实现）。

只扫描行首 KEY= 判断键集合；需要插值后的有效值时由 ComposePort.settings() 提供。
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from ..domain.dotenv import EnvDocument
from ..errors import DevError


class FileEnvStore:
    def __init__(self, root: Path) -> None:
        self.root: Path = Path(root).resolve()
        self._dotenv: Path = self.root / ".env"
        self._example: Path = self.root / ".env.example"

    @property
    def dotenv_path(self) -> Path:
        return self._dotenv

    @property
    def example_path(self) -> Path:
        return self._example

    def dotenv_exists(self) -> bool:
        return self._dotenv.is_file()

    def dotenv_mode(self) -> int | None:
        if not self._dotenv.is_file():
            return None
        return stat.S_IMODE(self._dotenv.stat().st_mode)

    def example_exists(self) -> bool:
        return self._example.is_file()

    def _keys_in(self, path: Path) -> frozenset[str]:
        if not path.is_file():
            return frozenset()
        try:
            return EnvDocument.parse(path.read_text(encoding="utf-8-sig")).keys()
        except OSError as exc:
            raise DevError(f"无法读取 {path.name}：{exc}", code="io_error") from None

    def example_keys(self) -> frozenset[str]:
        return self._keys_in(self._example)

    def read_text(self) -> str:
        if not self._dotenv.is_file():
            return ""
        try:
            return self._dotenv.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise DevError(f"无法读取 .env：{exc}", code="io_error") from None

    def _write_atomic(self, path: Path, content: str, mode: int) -> None:
        try:
            fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(self.root))
        except OSError as exc:
            raise DevError(f"创建 {path.name} 临时文件失败：{exc}", code="io_error") from None
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(tmp, path)
            os.chmod(path, mode)
        except (OSError, ValueError) as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise DevError(f"写入 {path.name} 失败：{exc}", code="io_error") from None

    def write_env_atomic(self, content: str) -> None:
        self._write_atomic(self._dotenv, content, 0o600)

    def write_example(self, content: str) -> None:
        self._write_atomic(self._example, content, 0o644)
