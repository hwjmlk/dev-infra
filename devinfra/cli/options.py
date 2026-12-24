"""各子命令的强类型选项对象：把 argparse Namespace 的运行时取值集中到解析层。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class InitOptions:
    force: bool = False
    rotate_secrets: bool = False
    example: bool = False


@dataclass(frozen=True)
class UpOptions:
    targets: tuple[str, ...] = ()
    force: bool = False
    dry_run: bool = False
    wait_timeout: int = 300
    auto_fix_ports: bool = False


@dataclass(frozen=True)
class TeardownOptions:
    targets: tuple[str, ...] = ()
    force: bool = False
    dry_run: bool = False


@dataclass(frozen=True)
class RestartOptions:
    services: tuple[str, ...] = ()
    recreate: bool = False
    force: bool = False
    dry_run: bool = False
    wait_timeout: int = 300
    auto_fix_ports: bool = False


@dataclass(frozen=True)
class PullOptions:
    targets: tuple[str, ...] = ()
    dry_run: bool = False


@dataclass(frozen=True)
class CleanOptions:
    yes: bool = False
    dry_run: bool = False


@dataclass(frozen=True)
class RotateSecretOptions:
    service: str = ""
    new_password: str = ""
    old_password: str = ""
    wait_timeout: int = 300
    dry_run: bool = False


@dataclass(frozen=True)
class UrlsOptions:
    targets: tuple[str, ...] = ()
    show_all: bool = False


@dataclass(frozen=True)
class LogsOptions:
    service: str = ""
    follow: bool = False
    tail: int | None = None


@dataclass(frozen=True)
class ExecOptions:
    service: str = ""
    cmd: tuple[str, ...] = ()


@dataclass(frozen=True)
class DoctorOptions:
    fix_ports: bool = False


@dataclass(frozen=True)
class DiffOptions:
    targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComposeOptions:
    args: tuple[str, ...] = ()


@dataclass(frozen=True)
class EmptyOptions:
    pass
