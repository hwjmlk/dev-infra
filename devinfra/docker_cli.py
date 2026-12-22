"""Docker/Compose 进程调用：带缓存与批量端口发现。"""

from __future__ import annotations

import functools
import os
import re
import shlex
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import DevError

PORT_MAP_RE = re.compile(r":(\d+)->(\d+)/")
DOCKER_PROXY_HINTS = ("docker", "vpnkit", "orbstack", "kiri", "qemu", "lima", "colima")


@dataclass(frozen=True)
class Container:
    """docker ps 视角下本项目的一个容器（docker Go 模板字段快照）。"""
    service: str
    state: str
    status: str
    ports: str
    name: str


def run_cmd(cmd: list[str], cwd: Path | None = None, capture: bool = True,
            check: bool = False, timeout: float | None = None,
            env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            text=True,
            capture_output=capture,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError:
        raise DevError(f"命令不存在：{cmd[0]}") from None
    except PermissionError:
        raise DevError(f"无权限执行：{cmd[0]}") from None
    except subprocess.TimeoutExpired:
        raise DevError(f"命令超时（{timeout:g}s）：{shlex.join(cmd)}") from None
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() if capture else ""
        raise DevError(
            f"命令失败（exit {proc.returncode}）：{shlex.join(cmd)}"
            + (f"\n{detail}" if detail else ""))
    return proc


def compose_base(root: Path, progress: bool = True) -> list[str]:
    root = Path(root).expanduser().resolve()
    cmd = ["docker", "compose"]
    if progress:
        cmd += ["--progress", "plain"]
    return cmd + ["-f", str(root / "compose.yaml"),
                  "--project-directory", str(root)]


def compose(root: Path, args: list[str], profiles: list[str] | None = None,
            capture: bool = False, check: bool = True, progress: bool = True,
            env: dict[str, str] | None = None,
            timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    cmd = compose_base(root, progress=progress)
    for prof in profiles or []:
        cmd += ["--profile", prof]
    return run_cmd(cmd + args, cwd=root, capture=capture, check=check,
                   env=env, timeout=timeout)


def compose_up_cmd(root: Path, selected: list[str], profiles: list[str],
                   timeout: int = 300) -> list[str]:
    cmd = compose_base(root)
    for prof in profiles:
        cmd += ["--profile", prof]
    return cmd + ["up", "-d", "--wait", "--wait-timeout", str(timeout), *selected]


def compose_services(root: Path, env: dict[str, str] | None = None) -> list[str]:
    cmd = compose_base(root) + ["--profile", "*", "config", "--services"]
    try:
        proc = run_cmd(cmd, cwd=root, timeout=15, env=env)
    except DevError:
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


@functools.lru_cache(maxsize=1)
def docker_mem_total() -> int | None:
    try:
        proc = subprocess.run(["docker", "info", "--format", "{{.MemTotal}}"],
                              text=True, capture_output=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


@functools.lru_cache(maxsize=1)
def compose_version() -> str | None:
    try:
        proc = subprocess.run(["docker", "compose", "version", "--short"],
                              text=True, capture_output=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


@functools.lru_cache(maxsize=4)
def _project_containers_cached(project: str) -> tuple[Container, ...]:
    fmt = ('{{.Label "com.docker.compose.service"}}\t{{.State}}\t'
           '{{.Status}}\t{{.Ports}}\t{{.Names}}')
    try:
        proc = subprocess.run(
            ["docker", "ps", "-a", "--filter",
             f"label=com.docker.compose.project={project}", "--format", fmt],
            text=True, capture_output=True, timeout=15)
    except FileNotFoundError:
        raise DevError("未找到 docker 命令") from None
    except subprocess.TimeoutExpired:
        raise DevError("docker ps 超时") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DevError("docker ps 失败：" + (detail or f"exit {proc.returncode}"))
    result: list[Container] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        result.append(Container(service=parts[0], state=parts[1],
                                status=parts[2], ports=parts[3],
                                name=parts[4]))
    return tuple(result)


def project_containers(project: str, strict: bool = True) -> list[Container]:
    try:
        return list(_project_containers_cached(project))
    except DevError:
        if strict:
            raise
        return []


def running_services(project: str, strict: bool = False) -> list[str]:
    return sorted({c.service for c in project_containers(project, strict=strict)
                   if c.state == "running" and c.service})


def project_owned_ports(project: str) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for container in project_containers(project, strict=False):
        if container.state != "running":
            continue
        for match in PORT_MAP_RE.finditer(container.ports):
            mapping.setdefault(int(match.group(1)), container.service)
    return mapping


def _parse_lsof(stdout: str) -> dict[int, tuple[str, str]]:
    listeners: dict[int, tuple[str, str]] = {}
    pid = cmd = ""
    for line in stdout.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("c"):
            cmd = line[1:]
        elif line.startswith("n"):
            addr = line[1:]
            match = re.search(r":(\d+)$", addr)
            if match and cmd:
                _ = listeners.setdefault(int(match.group(1)), (cmd, pid))
    return listeners


def list_listeners() -> dict[int, tuple[str, str]] | None:
    """返回 {端口: (命令, pid)} 全部 TCP 监听；lsof 不可用时返回 None。"""
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn"],
            text=True, capture_output=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode not in (0, 1):
        return None
    return _parse_lsof(proc.stdout)


def socket_listener(port: int) -> tuple[str, str] | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.2)
    try:
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            return ("未知进程", "")
        return None
    finally:
        sock.close()


def docker_container_for_port(port: int) -> str | None:
    try:
        proc = subprocess.run(
            ["docker", "ps", "--filter", f"publish={port}", "--format",
             '{{.Names}}\t{{.Label "com.docker.compose.project"}}'],
            text=True, capture_output=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    name, _, project = proc.stdout.splitlines()[0].partition("\t")
    return f"容器 {name}" + (f"（项目 {project}）" if project else "")


def placeholder_env(root: Path,
                    required: dict[str, str] | None = None) -> dict[str, str]:
    """给只需配置插值的 compose 命令用的环境变量。

    供拆除/只读命令使用：.env 缺失或不完整时也能停止、查看已有容器。
    required 是 compose 必填变量名集合（由调用方从 facts 层取得）；
    为 None 时回退到读取 `docker compose config --no-interpolate`。
    """
    names = list(required) if required is not None else _required_names(root)
    env = dict(os.environ)
    for name in names:
        if not env.get(name):
            env[name] = "teardown-placeholder"
    return env


def _required_names(root: Path) -> list[str]:
    # 延迟导入避免 docker_cli(底层) → facts(高层) 的模块倒置。
    from .facts import load_required
    return list(load_required(root))
