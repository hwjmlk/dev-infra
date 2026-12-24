"""面向用户的结构化错误体系（带错误码与语义化退出码）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .domain.models import Finding
    from .domain.planner import ExecutionReport


class DevError(Exception):
    """通用可预期错误；CLI 捕获后按 text 或 JSON 输出，不打印 traceback。"""

    def __init__(self, message: str, *, code: str = "error", exit_code: int = 1) -> None:
        super().__init__(message)
        self.code: str = code
        self.exit_code: int = exit_code


class UsageError(DevError):
    """命令行参数/组合错误：退出码 2。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="usage_error", exit_code=2)


class SpecSchemaError(DevError):
    """spec.toml 结构/类型损坏：退出码 3。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="spec_schema_error", exit_code=3)


class DaemonError(DevError):
    """Docker CLI / daemon 不可用：退出码 4。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="daemon_unavailable", exit_code=4)


class ComposeExecError(DevError):
    """Compose 变更命令执行失败：退出码 5，附带已执行步骤报告。"""

    def __init__(self, message: str, report: ExecutionReport | None = None) -> None:
        super().__init__(message, code="compose_exec_failed", exit_code=5)
        self.report: ExecutionReport | None = report


class ProjectLockError(DevError):
    """另一个 dev 进程持有项目写锁：退出码 6。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="project_locked", exit_code=6)


class PreflightError(DevError):
    """启动预检策略未通过：退出码 1，携带全部阻断 Finding。"""

    def __init__(self, message: str, findings: list[Finding]) -> None:
        super().__init__(message, code="preflight_failed", exit_code=1)
        self.findings: list[Finding] = findings
