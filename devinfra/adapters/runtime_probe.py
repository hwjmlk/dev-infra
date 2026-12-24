"""LocalRuntimeProbe：RuntimeProbePort 实现（宿主机/Docker 运行态探测与容器内管理）。"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
from typing import cast

from ..domain.models import ContainerInfo
from ..errors import DaemonError, DevError
from ..ports import CmdResult

PORT_MAP_RE = re.compile(r":(\d+)->(\d+)/tcp")
ANON_VOLUME_RE = re.compile(r"^[0-9a-f]{64}$")
CONTAINER_FMT = (
    '{{.Label "com.docker.compose.service"}}\t{{.State}}\t'
    "{{.Status}}\t{{.Ports}}\t{{.Names}}\t{{.ID}}"
)


def parse_port_map(ports_text: str) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for match in PORT_MAP_RE.finditer(ports_text):
        hp, cp = int(match.group(1)), int(match.group(2))
        _ = mapping.setdefault(cp, hp)
    return mapping


def parse_lsof(stdout: str) -> dict[int, tuple[str, str]]:
    listeners: dict[int, tuple[str, str]] = {}
    pid = cmd = ""
    for line in stdout.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("c"):
            cmd = line[1:]
        elif line.startswith("n"):
            m = re.search(r":(\d+)(?:\s|$)", line[1:])
            if m and cmd:
                _ = listeners.setdefault(int(m.group(1)), (cmd, pid))
    return listeners


def _as_dict(v: object) -> dict[object, object] | None:
    return cast("dict[object, object]", v) if isinstance(v, dict) else None


def parse_image_volumes(raw: str) -> tuple[str, ...]:
    """解析 docker image inspect 的 Config.Volumes JSON（null 或 {} 表示无声明）。"""
    if not raw or raw == "null":
        return ()
    try:
        data = cast("object", json.loads(raw))
    except json.JSONDecodeError:
        return ()
    if not isinstance(data, dict):
        return ()
    return tuple(sorted(str(k) for k in cast("dict[object, object]", data)))


def classify_mysql_auth(rc: int, stderr: str) -> bool | None:
    """分类 mysql 客户端鉴权结果（注意：mysqladmin ping 对错误密码也返回 0，绝不可用于验密）。

    True=鉴权查询成功；False=明确的认证拒绝（ERROR 1045 / Access denied）；
    None=容器未运行、daemon 不可达、连接异常等无法判断凭据对错的情况。
    """
    if rc == 0:
        return True
    err = stderr.lower()
    if "error 1045" in err or "access denied" in err:
        return False
    return None


def _is_daemon_unavailable(stderr: str) -> bool:
    err = stderr.lower()
    return any(
        hint in err
        for hint in (
            "cannot connect to the docker daemon",
            "is the docker daemon running",
            "docker daemon is not running",
            "permission denied while trying to connect",
        )
    )


class LocalRuntimeProbe:
    def __init__(self) -> None:
        self._mem_total: int | None = None
        self._mem_loaded: bool = False
        self._compose_ver: str | None = None
        self._compose_ver_loaded: bool = False

    def _run(
        self,
        argv: list[str],
        timeout: float = 10.0,
        *,
        stdin_text: str | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        run_env: dict[str, str] | None = None
        if env:
            run_env = {**os.environ, **env}
        try:
            return subprocess.run(
                argv,
                text=True,
                input=stdin_text,
                capture_output=True,
                timeout=timeout,
                env=run_env,
            )
        except FileNotFoundError:
            raise DaemonError(f"命令不存在：{argv[0]}") from None
        except PermissionError:
            raise DaemonError(f"无权限执行命令：{argv[0]}") from None
        except subprocess.TimeoutExpired:
            raise DevError(f"命令超时：{argv[0]}") from None
        except OSError as exc:
            raise DevError(f"执行命令失败（{argv[0]}）：{exc}", code="os_error") from None

    def containers(self, project: str) -> list[ContainerInfo]:
        try:
            proc = self._run(
                [
                    "docker",
                    "ps",
                    "-a",
                    "--filter",
                    f"label=com.docker.compose.project={project}",
                    "--format",
                    CONTAINER_FMT,
                ],
                timeout=15.0,
            )
        except DaemonError:
            raise
        except DevError as exc:
            raise DaemonError(f"无法读取容器状态：{exc}") from None
        if proc.returncode != 0:
            raise DaemonError("docker ps 失败：" + (proc.stderr or proc.stdout or "").strip())
        parsed_lines: list[tuple[list[str], str]] = []
        short_ids: list[str] = []
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 6 or not parts[0]:
                continue
            parsed_lines.append((parts, parts[5]))
            short_ids.append(parts[5])
        meta = self._inspect_meta(short_ids)

        out: list[ContainerInfo] = []
        for parts, short_id in parsed_lines:
            cfg_hash, img_id, anon_vols = meta.get(short_id, ("", "", ()))
            out.append(
                ContainerInfo(
                    service=parts[0],
                    state=parts[1],
                    status=parts[2],
                    name=parts[4],
                    ports=parse_port_map(parts[3]),
                    config_hash=cfg_hash,
                    image_id=img_id,
                    anonymous_volumes=anon_vols,
                )
            )
        return out

    def _inspect_meta(self, short_ids: list[str]) -> dict[str, tuple[str, str, tuple[str, ...]]]:
        """批量 inspect：短容器 ID -> (config-hash 标签, 容器 Image ID, 匿名卷目标路径)。"""
        if not short_ids:
            return {}
        proc = self._run(["docker", "inspect", *short_ids], timeout=20.0)
        if proc.returncode != 0:
            if _is_daemon_unavailable(proc.stderr):
                raise DaemonError("docker inspect 失败：" + proc.stderr.strip())
            return {}
        try:
            data = cast("object", json.loads(proc.stdout))
        except json.JSONDecodeError:
            return {}
        result: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        if not isinstance(data, list):
            return result
        for item in cast("list[object]", data):
            d = _as_dict(item)
            if d is None:
                continue
            full_id = d.get("Id")
            img_id = d.get("Image")
            config = _as_dict(d.get("Config"))
            labels = _as_dict(config.get("Labels")) if config else None
            digest = labels.get("com.docker.compose.config-hash") if labels else None
            if not isinstance(full_id, str):
                continue
            hash_s = digest if isinstance(digest, str) else ""
            img_s = img_id if isinstance(img_id, str) else ""
            anon: list[str] = []
            mounts = d.get("Mounts")
            if isinstance(mounts, list):
                for m_raw in cast("list[object]", mounts):
                    m = _as_dict(m_raw)
                    if m is None or m.get("Type") != "volume":
                        continue
                    vname = m.get("Name")
                    dest = m.get("Destination")
                    if (
                        isinstance(vname, str)
                        and ANON_VOLUME_RE.match(vname)
                        and isinstance(dest, str)
                    ):
                        anon.append(dest)
            for short_id in short_ids:
                if full_id.startswith(short_id):
                    result[short_id] = (hash_s, img_s, tuple(sorted(set(anon))))
                    break
        return result

    def image_ids(self, refs: list[str]) -> dict[str, str]:
        if not refs:
            return {}
        # 镜像 refs 顺序与 inspect 输出顺序一致（同一 ref 去重处理）
        uniq = list(dict.fromkeys(refs))
        proc = self._run(["docker", "image", "inspect", *uniq, "--format", "{{.Id}}"], timeout=20.0)
        if proc.returncode != 0:
            if _is_daemon_unavailable(proc.stderr):
                raise DaemonError("docker image inspect 失败：" + proc.stderr.strip())
            # 个别镜像未 pull 时批量命令失败：逐个回退，成功的保留
            out_single: dict[str, str] = {}
            for ref in uniq:
                p = self._run(
                    ["docker", "image", "inspect", ref, "--format", "{{.Id}}"], timeout=10.0
                )
                if p.returncode != 0 and _is_daemon_unavailable(p.stderr):
                    raise DaemonError("docker image inspect 失败：" + p.stderr.strip())
                if p.returncode == 0:
                    out_single[ref] = p.stdout.strip()
            return out_single
        lines = proc.stdout.splitlines()
        return {
            ref: lines[i].strip()
            for i, ref in enumerate(uniq)
            if i < len(lines) and lines[i].strip()
        }

    def image_volumes(self, refs: list[str]) -> dict[str, tuple[str, ...]]:
        if not refs:
            return {}
        uniq = list(dict.fromkeys(refs))
        proc = self._run(
            ["docker", "image", "inspect", *uniq, "--format", "{{json .Config.Volumes}}"],
            timeout=20.0,
        )
        if proc.returncode != 0:
            if _is_daemon_unavailable(proc.stderr):
                raise DaemonError("docker image inspect 失败：" + proc.stderr.strip())
            # 个别镜像未 pull 时批量命令失败：逐个回退，成功的保留
            out_single: dict[str, tuple[str, ...]] = {}
            for ref in uniq:
                p = self._run(
                    [
                        "docker",
                        "image",
                        "inspect",
                        ref,
                        "--format",
                        "{{json .Config.Volumes}}",
                    ],
                    timeout=10.0,
                )
                if p.returncode != 0 and _is_daemon_unavailable(p.stderr):
                    raise DaemonError("docker image inspect 失败：" + p.stderr.strip())
                if p.returncode == 0:
                    out_single[ref] = parse_image_volumes(p.stdout.strip())
            return out_single
        lines = proc.stdout.splitlines()
        return {
            ref: parse_image_volumes(lines[i].strip())
            for i, ref in enumerate(uniq)
            if i < len(lines)
        }

    def recent_logs(self, container_name: str, tail: int = 30) -> str:
        try:
            proc = self._run(["docker", "logs", "--tail", str(tail), container_name], timeout=10.0)
        except DevError:
            return ""
        if proc.returncode != 0:
            return ""
        # 部分容器把错误日志写到 stderr：合并时优先 stderr 尾部
        combined = (proc.stderr + "\n" + proc.stdout).strip()
        lines = combined.splitlines()
        return "\n".join(lines[-tail:])

    # ==================== 容器内管理命令 ====================

    def mysql_auth_ok(self, container_name: str, password: str) -> bool | None:
        """用真实 SQL 查询 SELECT 1 验证 root 密码（mysqladmin ping 对错误密码也返回 0，不可用）。

        密码仅经 docker exec -e MYSQL_PWD 环境变量传入，不拼进 SQL 或查询文本。
        """
        res = self.exec_in_container(
            container_name,
            [
                "mysql",
                "-uroot",
                "-h",
                "127.0.0.1",
                "--batch",
                "--skip-column-names",
                "-e",
                "SELECT 1",
            ],
            env={"MYSQL_PWD": password},
            timeout=8.0,
        )
        return classify_mysql_auth(res.returncode, res.stderr)

    def credential_auth_ok(
        self, service: str, container_name: str, password: str
    ) -> bool | None:
        if service == "mysql":
            return self.mysql_auth_ok(container_name, password)
        return None

    def exec_in_container(
        self,
        container_name: str,
        cmd: list[str],
        *,
        env: dict[str, str] | None = None,
        stdin_text: str = "",
        timeout: float = 30.0,
    ) -> CmdResult:
        # 密码等敏感值只通过 docker 客户端环境传递，argv 仅保留变量名（-e KEY），
        # 避免明文出现在宿主机 ps / 进程参数中。
        env_map = dict(env or {})
        argv = ["docker", "exec", "-i"]
        for k in env_map:
            argv += ["-e", k]
        argv.append(container_name)
        argv.extend(cmd)
        try:
            proc = self._run(argv, timeout=timeout, stdin_text=stdin_text, env=env_map)
        except DevError as exc:
            return CmdResult(returncode=1, stderr=str(exc))
        return CmdResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    # ==================== 其余宿主机探测 ====================

    def docker_mem_total(self) -> int | None:
        if self._mem_loaded:
            return self._mem_total
        self._mem_loaded = True
        try:
            proc = self._run(["docker", "info", "--format", "{{.MemTotal}}"])
        except DevError:
            self._mem_total = None
            return None
        if proc.returncode == 0:
            try:
                self._mem_total = int(proc.stdout.strip())
            except ValueError:
                self._mem_total = None
        return self._mem_total

    def compose_version(self) -> str | None:
        if self._compose_ver_loaded:
            return self._compose_ver
        self._compose_ver_loaded = True
        try:
            proc = self._run(["docker", "compose", "version", "--short"])
        except DevError:
            self._compose_ver = None
            return None
        self._compose_ver = proc.stdout.strip() if proc.returncode == 0 else None
        return self._compose_ver

    def listeners(self) -> dict[int, tuple[str, str]] | None:
        try:
            proc = self._run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn"])
        except DevError:
            return None
        if proc.returncode not in (0, 1):
            return None
        return parse_lsof(proc.stdout)

    def docker_port_owners(self) -> dict[int, str]:
        try:
            proc = self._run(
                [
                    "docker",
                    "ps",
                    "--format",
                    '{{.Ports}}\t{{.Names}}\t{{.Label "com.docker.compose.project"}}',
                ]
            )
        except DevError:
            return {}
        if proc.returncode != 0:
            return {}
        owners: dict[int, str] = {}
        for line in proc.stdout.splitlines():
            ports_str, _, rest = line.partition("\t")
            name, _, project = rest.partition("\t")
            desc = f"容器 {name}" + (f"（项目 {project}）" if project else "")
            for match in PORT_MAP_RE.finditer(ports_str):
                _ = owners.setdefault(int(match.group(1)), desc)
        return owners

    def port_in_use(self, port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    def can_resolve(self, host: str) -> bool:
        try:
            _ = socket.getaddrinfo(host, None)
            return True
        except OSError:
            return False
