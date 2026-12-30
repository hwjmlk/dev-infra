"""Docker / Compose 薄封装：子进程执行、只读配置读取与本机运行态探测。"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
from pathlib import Path
from typing import Any, NamedTuple

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "compose.yaml"
DOTENV_PATH = ROOT / ".env"
EXAMPLE_PATH = ROOT / ".env.example"

# 只读 config 的降级 host：避免 .env 误填 BIND_ADDR=localhost 时连体检报告都出不来。
# 绝不用于 up/stop/exec 等真实变更命令（非幂等命令绝不自动重试）。
SAFE_HOST_OVERRIDES = {"BIND_ADDR": "127.0.0.1", "ROCKETMQ_HOST": "host.docker.internal"}
PROJECT_NAME_RE = re.compile(r'^name\s*:\s*["\']?([A-Za-z0-9_.-]+)["\']?\s*(?:#.*)?$', re.M)

# 单次 CLI 调用内的只读配置缓存（CLI 生命周期极短，init 写 .env 后会主动清理）
_config_cache: dict[bool, dict[str, Any]] = {}


class DevError(Exception):
    """运行/配置错误（CLI 退出码 1）。"""


class UsageError(DevError):
    """参数用法错误（CLI 退出码 2）。"""


def _subprocess_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """子进程环境：剥离 COMPOSE_PROJECT_NAME，项目名统一由命令行 -p 显式锁定。"""
    env = {k: v for k, v in os.environ.items() if k != "COMPOSE_PROJECT_NAME"}
    if extra_env:
        env.update(extra_env)
    return env


def run(
    argv: list[str],
    *,
    timeout: float | None = 30,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """捕获输出的非交互命令；stdin 固定 DEVNULL，避免子进程意外等待输入。"""
    env = _subprocess_env(extra_env)
    try:
        return subprocess.run(
            argv,
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except FileNotFoundError:
        raise DevError(f"命令不存在：{argv[0]}（请确认已安装并在 PATH 中）") from None
    except subprocess.TimeoutExpired:
        raise DevError(f"命令超时（{timeout:g}s）：{' '.join(argv[:6])}") from None
    except OSError as exc:
        raise DevError(f"执行命令失败（{argv[0]}）：{exc}") from None


def passthrough(argv: list[str]) -> int:
    """直接继承当前终端 stdin/stdout/stderr 执行，永不超时；返回子进程退出码。

    用于 logs -f、交互式 exec、compose 透传和 up：不经过 Python 管道转发，不缓冲输出。
    环境变量会剥离 COMPOSE_PROJECT_NAME（项目名由 compose_base / -p 参数固定）。
    """
    try:
        return subprocess.run(argv, cwd=ROOT, env=_subprocess_env()).returncode
    except FileNotFoundError:
        raise DevError(f"命令不存在：{argv[0]}") from None
    except OSError as exc:
        raise DevError(f"执行命令失败（{argv[0]}）：{exc}") from None
    except KeyboardInterrupt:
        return 130


def compose_base(profiles: list[str] | tuple[str, ...] = ()) -> list[str]:
    argv = [
        "docker",
        "compose",
        "-p",
        project_name(),
        "-f",
        str(COMPOSE_FILE),
        "--project-directory",
        str(ROOT),
    ]
    for p in profiles:
        argv += ["--profile", p]
    return argv


def project_name() -> str:
    try:
        m = PROJECT_NAME_RE.search(COMPOSE_FILE.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    except OSError:
        pass
    return "dev-infra"


def clear_config_cache() -> None:
    _config_cache.clear()


def _run_read(argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """只读 config 读取：非法 host 时用 SAFE_HOST_OVERRIDES 降级重读一次。

    仅供只读命令使用；变更命令（up/stop/exec）绝不自动重试，避免非幂等操作执行两次。
    """
    proc = run(argv, timeout=timeout)
    if proc.returncode != 0 and "invalid ip address" in proc.stderr.lower():
        fallback = {k: v for k, v in SAFE_HOST_OVERRIDES.items() if k not in os.environ}
        if fallback:
            proc = run(argv, timeout=timeout, extra_env=fallback)
    return proc


def compose_config(*, raw: bool = False) -> dict[str, Any]:
    """读取全 profile 的 compose 配置 JSON（raw=True 时不插值，不依赖 .env 值）。"""
    if raw in _config_cache:
        return _config_cache[raw]
    argv = compose_base(["*"]) + ["config"]
    if raw:
        argv.append("--no-interpolate")
    argv += ["--format", "json"]
    proc = _run_read(argv, timeout=60)
    if proc.returncode != 0:
        raise DevError(
            f"docker compose config 失败：\n{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DevError(f"compose config 输出不是合法 JSON：{exc}") from None
    _config_cache[raw] = data
    return data


def compose_env() -> dict[str, str]:
    """`docker compose config --environment` 插值环境（供 ./dev env 展示）。

    Compose 对多行值输出未加引号的物理换行，纯文本格式本身无法无损区分续行与新键；
    预检密钥与 MySQL 验密不调用本函数，而是读取 compose JSON 中的服务 environment。
    """
    proc = _run_read(compose_base(["*"]) + ["config", "--environment"], timeout=30)
    if proc.returncode != 0:
        raise DevError(f"无法读取 compose 环境变量：{proc.stderr.strip()}")
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, val = line.partition("=")
        if sep and key:
            out[key] = val
    return out


def format_mem(nbytes: int) -> str:
    gb = nbytes / (1024**3)
    if gb >= 1:
        return f"{gb:.2f}".rstrip("0").rstrip(".") + "g"
    return f"{round(nbytes / (1024**2))}m"


def compose_version() -> str | None:
    """`docker compose version --short`；Compose 插件缺失时返回 None。"""
    try:
        proc = run(["docker", "compose", "version", "--short"], timeout=10)
    except DevError:
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def compose_missing_hint() -> str:
    """docker compose 不可用时的可执行修复建议（覆盖 Kiri 自带插件未接入的场景）。"""
    kiri_plugin = Path("/Applications/Kiri.app/Contents/Resources/bin/cli-plugins/docker-compose")
    if kiri_plugin.is_file():
        return (
            "检测到本机安装了 Kiri，但其自带 Compose 插件未接入当前 docker CLI。执行：\n"
            f"    mkdir -p ~/.docker/cli-plugins && ln -sf {kiri_plugin} ~/.docker/cli-plugins/docker-compose\n"
            "    也可运行 kiri setup --use 后重试"
        )
    return "安装 Docker Compose 插件（需 >= 2.24.0，支持 2.x / 5.x，确认 docker compose version 可执行）"


def docker_mem_total() -> int | None:
    proc = run(["docker", "info", "--format", "{{.MemTotal}}"], timeout=10)
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


class PublishedPort(NamedTuple):
    port: int
    bind_ip: str
    name: str
    project: str


def published_ports() -> list[PublishedPort]:
    """运行中容器已发布的 TCP 端口映射（取自结构化 inspect，保留 HostIp 与项目标签）。

    查询失败抛 DevError，不返回空列表冒充“无端口占用”。
    """
    ids_proc = run(["docker", "ps", "-q"], timeout=15)
    if ids_proc.returncode != 0:
        detail = ids_proc.stderr.strip() or ids_proc.stdout.strip()
        raise DevError(f"docker ps 读取端口映射失败：{detail}")
    ids = [line.strip() for line in ids_proc.stdout.splitlines() if line.strip()]
    if not ids:
        return []

    proc = run(["docker", "container", "inspect", *ids], timeout=20)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise DevError(f"docker inspect 读取端口映射失败：{detail}")
    try:
        items = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DevError(f"docker inspect 输出不是合法 JSON：{exc}") from None
    return published_from_inspect(items)


def published_from_inspect(items: Any) -> list[PublishedPort]:
    """纯函数：把 docker container inspect JSON 解析为 TCP 已发布端口列表（保留绑定 IP）。"""
    if not isinstance(items, list):
        raise DevError("docker inspect 输出不是容器数组")
    out: list[PublishedPort] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        labels = (item.get("Config") or {}).get("Labels") or {}
        project = (
            str(labels.get("com.docker.compose.project") or "") if isinstance(labels, dict) else ""
        )
        name = str(item.get("Name") or "").lstrip("/")
        ports_map = (item.get("NetworkSettings") or {}).get("Ports") or {}
        if not isinstance(ports_map, dict):
            continue
        for cport, bindings in ports_map.items():
            if str(cport).rsplit("/", 1)[-1] != "tcp" or not isinstance(bindings, list):
                continue
            for b in bindings:
                if not isinstance(b, dict):
                    continue
                host_port = str(b.get("HostPort") or "")
                if host_port.isdigit() and 0 < int(host_port) <= 65535:
                    bind_ip = str(b.get("HostIp") or "0.0.0.0") or "0.0.0.0"
                    out.append(PublishedPort(int(host_port), bind_ip, name, project))
    return out


def project_containers() -> dict[str, dict[str, str]]:
    """本项目已创建容器：service -> {state, name}。"""
    proc = run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project_name()}",
            "--format",
            '{{.Label "com.docker.compose.service"}}\t{{.State}}\t{{.Names}}',
        ],
        timeout=15,
    )
    out: dict[str, dict[str, str]] = {}
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise DevError(f"docker ps 读取项目容器状态失败：{detail}")
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0]:
            out[parts[0]] = {"state": parts[1], "name": parts[2]}
    return out


def port_listeners() -> dict[int, list[tuple[str, str, str]]] | None:
    """lsof 探测宿主机 TCP LISTEN：port -> [(绑定 IP, 命令名, pid), ...]；lsof 不可用返回 None。"""
    try:
        proc = run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn"], timeout=10)
    except DevError:
        return None
    if proc.returncode not in (0, 1):
        return None
    return parse_lsof_listeners(proc.stdout)


def parse_lsof_listeners(output: str) -> dict[int, list[tuple[str, str, str]]]:
    """纯函数：解析 `lsof -Fpcn` 字段输出为 端口 -> [(绑定 IP, 命令名, pid)]（去重保序）。"""
    listeners: dict[int, list[tuple[str, str, str]]] = {}
    pid = cmd = ""
    for line in output.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("c"):
            cmd = line[1:]
        elif line.startswith("n") and cmd:
            addr = line[1:].strip()
            if addr.startswith("[") and "]:" in addr:
                bind_ip, _, port_s = addr[1:].partition("]:")
            else:
                bind_ip, sep, port_s = addr.rpartition(":")
                if not sep:
                    continue
            if port_s.isdigit():
                entry = (bind_ip, cmd, pid)
                items = listeners.setdefault(int(port_s), [])
                if entry not in items:
                    items.append(entry)
    return listeners


def port_connectable(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.2):
            return True
    except OSError:
        return False


def host_resolvable(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
        return True
    except OSError:
        return False


def _parse_image_volumes_json(raw: str) -> list[str]:
    raw = raw.strip()
    if not raw or raw == "null":
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return sorted(str(k) for k in data) if isinstance(data, dict) else []


def image_volumes(image: str) -> list[str]:
    """本地已拉取镜像声明的 VOLUME 路径；镜像未拉取时返回空列表（绝不触发 pull）。"""
    proc = run(
        ["docker", "image", "inspect", image, "--format", "{{json .Config.Volumes}}"], timeout=10
    )
    return _parse_image_volumes_json(proc.stdout) if proc.returncode == 0 else []


def image_volumes_batch(refs: list[str]) -> dict[str, list[str]]:
    """批量读取镜像 VOLUME：一次 docker image inspect 代替逐镜像调用。

    docker inspect 的输出顺序与输入 refs 一一对应；只要有一个镜像未拉取，整批会失败，
    此时回退逐个 inspect（未拉取者返回空列表，绝不触发 pull）。
    """
    uniq = list(dict.fromkeys(r for r in refs if r))
    if not uniq:
        return {}
    proc = run(
        ["docker", "image", "inspect", *uniq, "--format", "{{json .Config.Volumes}}"], timeout=20
    )
    lines = proc.stdout.splitlines()
    if proc.returncode == 0 and len(lines) == len(uniq):
        return {ref: _parse_image_volumes_json(line) for ref, line in zip(uniq, lines, strict=True)}
    return {ref: image_volumes(ref) for ref in uniq}


def mysql_auth_ok(container_name: str, password: str) -> bool | None:
    """真实执行 SELECT 1 验证密码；True=正确，False=认证拒绝，None=不可达/未知。

    绝不可用 mysqladmin ping 验密：错误密码它也返回退出码 0。
    密码只经 MYSQL_PWD 环境传递，不进 argv。
    """
    env = _subprocess_env()
    env["MYSQL_PWD"] = password
    argv = [
        "docker",
        "exec",
        "-i",
        "-e",
        "MYSQL_PWD",
        container_name,
        "mysql",
        "-uroot",
        "-h",
        "127.0.0.1",
        "--batch",
        "--skip-column-names",
        "-e",
        "SELECT 1",
    ]
    try:
        proc = subprocess.run(
            argv,
            env=env,
            text=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0:
        return True
    err = proc.stderr.lower()
    if "error 1045" in err or "access denied" in err:
        return False
    return None


def redact(text: str, secrets: list[str]) -> str:
    """把错误输出里出现的密钥原文替换为 ********。

    只替换长度 >= 8 的值：短弱口令（如 1、33）若做全局子串替换会把端口和行号打花。
    """
    out = text
    for val in sorted((v for v in secrets if v and len(v) >= 8), key=len, reverse=True):
        out = out.replace(val, "********")
    return out
