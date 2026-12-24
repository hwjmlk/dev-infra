"""测试辅助：真实 spec.toml + 内存 Fake Port（不使用 mock.patch）。"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import final

from devinfra.adapters.env_store import FileEnvStore
from devinfra.app.context import AppContext
from devinfra.domain.dotenv import EnvDocument
from devinfra.domain.models import (
    ComposeModel,
    ContainerInfo,
    PortBinding,
    PortVarSpec,
    RuntimeInfo,
    ServiceModel,
    SettingsSnapshot,
)
from devinfra.domain.observation import (
    FileEnvMeta,
    NetworkSnapshot,
    Observation,
    Result,
)
from devinfra.domain.planner import (
    ExecutionEvent,
    ExecutionPlan,
    ExecutionReport,
    OutputLine,
    StepFinished,
    StepReport,
    StepStarted,
)
from devinfra.domain.specs import Spec, load_spec
from devinfra.domain.values import Secret
from devinfra.errors import DaemonError, DevError, ProjectLockError
from devinfra.ports import CmdResult

REPO_ROOT = Path(__file__).resolve().parent.parent


def repo_spec() -> Spec:
    return load_spec(REPO_ROOT / "spec.toml")


def make_model(names: list[str] | None = None) -> ComposeModel:
    defaults: dict[str, tuple[int, str, tuple[str, ...], tuple[str, ...]]] = {
        "mysql": (3306, "mysql:8.4.13", (), ()),
        "redis": (6379, "redis:8.2.13", (), ()),
        "mongodb": (27017, "mongo:8.3.18", ("db",), ()),
        "mongo-express": (8081, "mongo-express:1.0.2", ("db",), ("mongodb",)),
        "nacos": (8848, "nacos/nacos-server:v3.3.1", ("nacos",), ()),
        "minio": (19090, "pgsty/silo:test", ("minio",), ()),
        "rustfs": (19000, "rustfs/rustfs:1.0.7", ("rustfs",), ()),
        "kafka": (9092, "apache/kafka:4.3.2", ("mq",), ()),
        "kafka-ui": (8899, "kafbat/kafka-ui:v1.5.1", ("mq",), ("kafka",)),
        "grafana": (3000, "grafana/grafana:13.4.0", ("observe",), ()),
    }
    selected = names or sorted(defaults)
    services: dict[str, ServiceModel] = {}
    port_vars: list[PortVarSpec] = []
    refs: set[str] = set()
    for name in selected:
        port, image, profiles, depends = defaults[name]
        ports = [PortBinding(container_port=port, host_port=port)]
        var_name = name.upper().replace("-", "_") + "_PORT"
        port_vars.append(
            PortVarSpec(var=var_name, service=name, container_port=port, default_port=port)
        )
        refs.add(var_name)
        if name == "nacos":
            ports.append(PortBinding(container_port=9848, host_port=9848))
            port_vars.append(
                PortVarSpec(
                    var="NACOS_GRPC_PORT", service=name, container_port=9848, default_port=9848
                )
            )
            refs.add("NACOS_GRPC_PORT")
        for s in spec_required_secrets(name):
            refs.add(s)
        services[name] = ServiceModel(
            name=name,
            image=image,
            memory=512 * 1024 * 1024,
            ports=tuple(ports),
            depends=depends,
            profiles=profiles,
        )
    return ComposeModel(
        project="test-proj",
        services=services,
        port_vars=tuple(port_vars),
        referenced_vars=frozenset(refs),
    )


def spec_required_secrets(service: str) -> tuple[str, ...]:
    sp = repo_spec().services.get(service)
    return sp.required_secrets if sp else ()


def make_settings(
    values: dict[str, str] | None = None, env_file_keys: frozenset[str] | None = None
) -> SettingsSnapshot:
    spec = repo_spec()
    raw = dict(values or {})
    plain: dict[str, str] = {}
    secret_map: dict[str, Secret] = {}
    for k, v in raw.items():
        vspec = spec.vars.get(k)
        if vspec is not None and vspec.is_secret:
            secret_map[k] = Secret(v)
        else:
            plain[k] = v
    env_keys: frozenset[str] = env_file_keys if env_file_keys is not None else frozenset[str]()
    sources = {k: (".env" if k in env_keys else "进程环境") for k in raw}
    return SettingsSnapshot(
        values=plain, secrets=secret_map, sources=sources, env_file_keys=env_keys
    )


def ok_runtime(mem_total: int | None = 8 * 1024**3) -> RuntimeInfo:
    return RuntimeInfo(
        python_version="3.13.0",
        python_ok=True,
        compose_version="5.8.0",
        compose_version_ok=True,
        docker_mem_total=mem_total,
    )


def make_observation(
    spec: Spec | None = None,
    model: ComposeModel | None = None,
    settings: SettingsSnapshot | None = None,
    *,
    containers: tuple[ContainerInfo, ...] = (),
    runtime: RuntimeInfo | None = None,
    model_error: str = "",
    settings_error: str = "",
    containers_error: str = "",
    network: NetworkSnapshot | None = None,
    credential_checks: dict[str, bool] | None = None,
    files: FileEnvMeta | None = None,
    image_volumes: dict[str, tuple[str, ...]] | None = None,
    image_volumes_error: str = "",
) -> Observation:
    sp = spec or repo_spec()
    m = model or make_model()
    st = settings or make_settings()
    return Observation(
        spec=sp,
        model=Result(error=model_error) if model_error else Result(value=m),
        settings=Result(error=settings_error) if settings_error else Result(value=st),
        containers=(
            Result(error=containers_error) if containers_error else Result(value=containers)
        ),
        runtime=Result(value=runtime or ok_runtime()),
        network=network or NetworkSnapshot(listeners={}, resolvable_hosts={}),
        credential_checks=dict(credential_checks or {}),
        image_volumes=dict(image_volumes or {}),
        image_volumes_error=image_volumes_error,
        files=files
        or FileEnvMeta(
            dotenv_exists=True,
            dotenv_mode=0o600,
            example_exists=True,
            example_keys=frozenset(sp.secret_names),
        ),
    )


@final
class FakeCompose:
    def __init__(
        self,
        root: Path,
        model: ComposeModel | None = None,
        settings: SettingsSnapshot | None = None,
        model_error: str = "",
        hashes: dict[str, str] | None = None,
    ) -> None:
        self.root: Path = root
        self._model: ComposeModel = model or make_model()
        self._settings: SettingsSnapshot = settings or make_settings()
        self.model_error: str = model_error
        self.settings_error: str = ""
        self.hash_error: str = ""
        self.hashes: dict[str, str] = dict(hashes or {})
        self.executed: list[ExecutionPlan] = []
        self.dry_runs: list[ExecutionPlan] = []
        self.invalidate_count: int = 0
        self.next_rc: int = 0
        self.fail_once: bool = False
        self.fail_at_index: int = 0
        self.next_timed_out: bool = False
        self.next_stderr: str = "compose boom"
        self.emit_output: str = ""
        self.daemon_down: bool = False
        self.simulate_state: bool = True
        self.post_unhealthy: bool = False
        self.lock_ref: FakeLock | None = None
        self.probe_ref: FakeProbe | None = None
        self.execute_lock_depths: list[int] = []
        self.exec_calls: list[tuple[str, list[str], bool]] = []
        self.logs_calls: list[tuple[str, bool, int | None]] = []
        self.passthrough_calls: list[list[str]] = []
        self.exec_rc: int = 0
        self.logs_rc: int = 0
        self.passthrough_rc: int = 0
        self.model_barrier: threading.Barrier | None = None

    def exec_container(self, service: str, cmd: list[str], *, tty: bool) -> CmdResult:
        self.exec_calls.append((service, list(cmd), tty))
        return CmdResult(returncode=self.exec_rc)

    def logs(self, service: str, *, follow: bool, tail: int | None) -> CmdResult:
        self.logs_calls.append((service, follow, tail))
        return CmdResult(returncode=self.logs_rc)

    def passthrough(self, args: list[str]) -> CmdResult:
        self.passthrough_calls.append(list(args))
        return CmdResult(returncode=self.passthrough_rc)

    @property
    def project_name(self) -> str:
        return self._model.project

    def model(self) -> ComposeModel:
        if self.model_barrier is not None:
            self.model_barrier.wait()
        if self.model_error:
            raise DevError(self.model_error)
        return self._model

    def settings(self) -> SettingsSnapshot:
        if self.settings_error:
            raise DevError(self.settings_error)
        return self._settings

    def config_hashes(self) -> dict[str, str]:
        if self.daemon_down:
            raise DaemonError("daemon down")
        if self.hash_error:
            raise DevError(self.hash_error)
        return dict(self.hashes)

    def execute(
        self,
        plan: ExecutionPlan,
        *,
        dry_run: bool = False,
        on_event: Callable[[ExecutionEvent], None] | None = None,
    ) -> ExecutionReport:
        if dry_run:
            self.dry_runs.append(plan)
            steps = [
                StepReport(s.action, list(s.argv), 0, 0, status="succeeded") for s in plan.steps
            ]
            return ExecutionReport(status="succeeded", steps=steps, dry_run=True)

        self.executed.append(plan)
        self.execute_lock_depths.append(self.lock_ref.depth if self.lock_ref else 0)
        steps: list[StepReport] = []
        status = "succeeded"
        total = len(plan.steps)
        for idx, step in enumerate(plan.steps):
            argv = list(step.argv)
            if on_event is not None:
                on_event(StepStarted(index=idx, total=total, action=step.action, argv=argv))
            fail_here = (self.next_rc != 0 and idx == self.fail_at_index) or (
                self.next_timed_out and idx == self.fail_at_index
            )
            if fail_here:
                rc = 124 if self.next_timed_out else self.next_rc
                st = "unknown" if self.next_timed_out else "failed"
                status = st if (st == "unknown" or idx == 0) else "partially_applied"
                steps.append(StepReport(step.action, argv, rc, 5, self.next_stderr, status=st))
                if on_event is not None:
                    if self.emit_output:
                        on_event(OutputLine(index=idx, stream="stderr", line=self.emit_output))
                    on_event(
                        StepFinished(
                            index=idx, action=step.action, returncode=rc, status=st, duration_ms=5
                        )
                    )
                if self.fail_once:
                    self.next_rc = 0
                    self.next_timed_out = False
                break
            steps.append(StepReport(step.action, argv, 0, 3, status="succeeded"))
            if on_event is not None:
                if self.emit_output:
                    on_event(OutputLine(index=idx, stream="stdout", line=self.emit_output))
                on_event(
                    StepFinished(
                        index=idx,
                        action=step.action,
                        returncode=0,
                        status="succeeded",
                        duration_ms=3,
                    )
                )
        if self.simulate_state and status == "succeeded":
            self._apply_to_probe(plan)
        self.invalidate_cache()
        return ExecutionReport(status=status, steps=steps, dry_run=False)

    def _apply_to_probe(self, plan: ExecutionPlan) -> None:
        probe = self.probe_ref
        if probe is None:
            return
        cs = list(probe.items)
        for step in plan.steps:
            verb = step.action.split()[0]
            if verb == "up":
                for s in step.services:
                    svc = self._model.services.get(s)
                    if svc is None:
                        continue
                    cs = [c for c in cs if c.service != s]
                    health_txt = "Up (unhealthy)" if self.post_unhealthy else "Up (healthy)"
                    cs.append(
                        ContainerInfo(
                            service=s,
                            state="running",
                            status=health_txt,
                            name=f"{self._model.project}-{s}-1",
                            ports={p.container_port: p.host_port for p in svc.ports},
                            config_hash=self.hashes.get(s, f"hash-{s}"),
                            image_id=probe.image_map.get(svc.image, f"id-{svc.image}"),
                        )
                    )
            elif verb == "rm":
                cs = [c for c in cs if c.service not in step.services]
            elif verb == "stop":
                targets = step.services
                cs = [
                    ContainerInfo(
                        c.service,
                        "exited",
                        "Exited (0)",
                        c.name,
                        c.ports,
                        c.config_hash,
                        c.image_id,
                    )
                    if (not targets or c.service in targets)
                    else c
                    for c in cs
                ]
            elif verb == "down":
                cs = []
        probe.items = cs

    def invalidate_cache(self) -> None:
        self.invalidate_count += 1
        # 模拟真实 Compose 缓存失效后从 .env 重读密钥（供 rotate-secret / fix-ports 后查询）
        env_file = self.root / ".env"
        if not env_file.is_file():
            return
        vals = dict(self._settings.values)
        secrets_map = dict(self._settings.secrets)
        sources = dict(self._settings.sources)
        for k, v in EnvDocument.parse(env_file.read_text(encoding="utf-8")).raw_values().items():
            vspec = repo_spec().vars.get(k)
            if vspec is not None and vspec.is_secret and k in secrets_map:
                secrets_map[k] = Secret(v)
                sources[k] = ".env"
            elif k in vals:
                vals[k] = v
        self._settings = SettingsSnapshot(
            values=vals,
            secrets=secrets_map,
            sources=sources,
            env_file_keys=self._settings.env_file_keys,
        )


@final
class FakeLock:
    def __init__(self) -> None:
        self.depth: int = 0
        self.exclusive_depth: int = 0
        self.shared_depth: int = 0
        self.commands: list[str] = []
        self.calls: list[tuple[str, bool]] = []  # (command, shared)
        self.busy: bool = False

    @property
    def held(self) -> bool:
        return self.depth > 0

    @contextmanager
    def lock(self, command: str, *, shared: bool = False) -> Generator[None, None, None]:
        if self.busy or self.exclusive_depth > 0 or (not shared and self.shared_depth > 0):
            raise ProjectLockError("模拟项目锁被占用")
        self.depth += 1
        if shared:
            self.shared_depth += 1
        else:
            self.exclusive_depth += 1
        self.commands.append(command)
        self.calls.append((command, shared))
        try:
            yield
        finally:
            self.depth -= 1
            if shared:
                self.shared_depth -= 1
            else:
                self.exclusive_depth -= 1


@final
class FakeProbe:
    def __init__(
        self,
        containers: list[ContainerInfo] | None = None,
        mem_total: int | None = 8 * 1024**3,
        project: str = "test-proj",
    ) -> None:
        self.items: list[ContainerInfo] = list(containers or [])
        self.mem_total: int | None = mem_total
        self.project: str = project
        self.listeners_map: dict[int, tuple[str, str]] | None = {}
        self.docker_owners: dict[int, str] = {}
        self.in_use: set[int] = set()
        self.race_ports: set[int] = set()  # 前 race_free_calls 次查询返回 False，之后变占用
        self.race_free_calls: int = 1
        self._port_queries: dict[int, int] = {}
        self.resolvable: dict[str, bool] = {}
        self.containers_error: str = ""
        self.image_map: dict[str, str] = {}
        self.image_volumes_map: dict[str, tuple[str, ...]] = {}
        self.logs_default: str = "log line without detail"
        self.logs_map: dict[str, str] = {}
        self.recent_logs_calls: list[tuple[str, int]] = []
        self.db_passwords: dict[str, str] = {}
        self.default_password: str | None = None
        self.unavailable: bool = False
        self.sql_rc: int = 0
        self.sql_rc_sequence: list[int] = []  # 非空时逐次 pop 作为当次 SQL 退出码
        self.sql_stderr: str = "sql error"
        self.auth_calls: list[tuple[str, str]] = []
        self.exec_calls: list[tuple[str, list[str], dict[str, str], str]] = []
        self.containers_barrier: threading.Barrier | None = None

    def containers(self, project: str) -> list[ContainerInfo]:
        if self.containers_barrier is not None:
            self.containers_barrier.wait()
        if self.containers_error:
            raise DaemonError(self.containers_error)
        return list(self.items) if project == self.project else []

    def docker_mem_total(self) -> int | None:
        return self.mem_total

    def compose_version(self) -> str | None:
        return "5.8.0"

    def listeners(self) -> dict[int, tuple[str, str]] | None:
        return self.listeners_map

    def docker_port_owners(self) -> dict[int, str]:
        return self.docker_owners

    def port_in_use(self, port: int) -> bool:
        self._port_queries[port] = self._port_queries.get(port, 0) + 1
        if port in self.race_ports:
            return self._port_queries[port] > self.race_free_calls
        return port in self.in_use

    def can_resolve(self, host: str) -> bool:
        return self.resolvable.get(host, True)

    def image_ids(self, refs: list[str]) -> dict[str, str]:
        return {r: self.image_map.get(r, "") for r in refs if self.image_map.get(r, "")}

    def image_volumes(self, refs: list[str]) -> dict[str, tuple[str, ...]]:
        return {r: self.image_volumes_map[r] for r in refs if r in self.image_volumes_map}

    def recent_logs(self, container_name: str, tail: int = 30) -> str:
        self.recent_logs_calls.append((container_name, tail))
        return self.logs_map.get(container_name, self.logs_default)

    def mysql_auth_ok(self, container_name: str, password: str) -> bool | None:
        self.auth_calls.append((container_name, password))
        if self.unavailable:
            return None
        expected = self.db_passwords.get(container_name, self.default_password)
        return True if expected is None else expected == password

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
        _ = timeout
        env_d = dict(env or {})
        self.exec_calls.append((container_name, list(cmd), env_d, stdin_text))
        rc = self.sql_rc_sequence.pop(0) if self.sql_rc_sequence else self.sql_rc
        if rc != 0:
            return CmdResult(returncode=rc, stderr=self.sql_stderr)
        # 模拟 mysql 客户端鉴权与 ALTER USER
        expected = self.db_passwords.get(container_name, self.default_password)
        if expected is not None and env_d.get("MYSQL_PWD") != expected:
            return CmdResult(returncode=1, stderr="Access denied for user 'root'")
        m = re.search(r"IDENTIFIED BY '((?:[^'\\]|\\.)*)'", stdin_text)
        if m and "mysql" in cmd:
            new_pw = m.group(1).replace("\\'", "'").replace("\\\\", "\\")
            self.db_passwords[container_name] = new_pw
        return CmdResult(returncode=0, stdout="OK")


def make_ctx(
    tmp_path: Path,
    model: ComposeModel | None = None,
    settings: SettingsSnapshot | None = None,
    containers: list[ContainerInfo] | None = None,
    process_env: dict[str, str] | None = None,
    model_error: str = "",
    with_dotenv: bool = True,
) -> tuple[AppContext, FakeCompose, FakeProbe, FakeLock]:
    m = model or make_model()
    compose = FakeCompose(tmp_path, model=m, settings=settings, model_error=model_error)
    probe = FakeProbe(containers=containers, project=m.project)
    compose.probe_ref = probe
    env_store = FileEnvStore(tmp_path)
    lock = FakeLock()
    compose.lock_ref = lock
    ctx = AppContext(
        root=tmp_path,
        spec=repo_spec(),
        compose=compose,
        probe=probe,
        env_store=env_store,
        lock=lock,
        process_env=dict(process_env or {}),
    )
    if with_dotenv and settings is not None:
        lines = [f"{k}={v}" for k, v in settings.values.items()]
        for name, sec in settings.secrets.items():
            lines.append(f"{name}={sec.expose()}")
        env_store.write_env_atomic("\n".join(lines) + "\n")
    return ctx, compose, probe, lock
