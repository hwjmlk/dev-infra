"""FileLockPort：基于 fcntl.flock 的项目级非阻塞排他写锁。

锁文件 `.dev-infra.lock` 常驻不删除：避免 unlink 后其他进程打开旧 inode、
新进程又创建新 inode 导致双锁并存的经典竞态。进程退出（含异常/崩溃）由 OS 自动释放 flock。
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from ..errors import DevError, ProjectLockError

LOCK_FILENAME = ".dev-infra.lock"


class FileLockPort:
    def __init__(self, root: Path) -> None:
        self._path: Path = Path(root) / LOCK_FILENAME

    @contextmanager
    def lock(self, command: str, *, shared: bool = False) -> Generator[None, None, None]:
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise DevError(f"无法打开项目锁 {self._path.name}：{exc}", code="lock_error") from None
        try:
            op = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            try:
                fcntl.flock(fd, op | fcntl.LOCK_NB)
            except BlockingIOError:
                holder = self._read_holder(fd)
                kind = "读锁（共享）" if shared else "写锁（排他）"
                raise ProjectLockError(
                    f"另一个 dev 进程正在执行变更操作，无法获取{kind}（{holder}），请等待完成后再试"
                ) from None
            if not shared:
                payload = json.dumps(
                    {
                        "pid": os.getpid(),
                        "command": command,
                        "started_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ensure_ascii=False,
                )
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, payload.encode("utf-8"))
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @staticmethod
    def _read_holder(fd: int) -> str:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
            data = cast("object", json.loads(raw))
            if isinstance(data, dict):
                d = cast("dict[object, object]", data)
                pid, cmd = d.get("pid"), d.get("command")
                return f"pid={pid}, command={cmd}"
        except (OSError, ValueError):
            pass
        return "持有者信息不可用"
