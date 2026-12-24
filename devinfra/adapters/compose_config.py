"""Compose 只读配置读取：model/settings/config-hash、派生端口与线程安全缓存。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

from ..domain.dotenv import EnvDocument
from ..domain.models import (
    ComposeModel,
    PortVarSpec,
    SettingsSnapshot,
    build_compose_model,
    derive_port_vars,
)
from ..domain.planner import compose_base_argv
from ..domain.specs import Spec
from ..domain.values import Secret
from ..errors import DevError

DEFAULT_PROJECT_NAME = "dev-infra"

SAFE_HOST_OVERRIDES = {
    "BIND_ADDR": "127.0.0.1",
    "INFRA_HOST": "localhost",
    "ROCKETMQ_HOST": "host.docker.internal",
}

ExecFn = Callable[..., subprocess.CompletedProcess[str]]


def _as_dict(value: object) -> dict[str, object]:
    return (
        {str(k): v for k, v in cast("dict[object, object]", value).items()}
        if isinstance(value, dict)
        else {}
    )


class ComposeConfigReader:
    """只读 compose 配置访问器：不执行变更，仅通过注入的 exec_fn 调用 `compose config`。"""

    def __init__(
        self,
        root: Path,
        spec: Spec,
        process_env: dict[str, str],
        *,
        exec_fn: ExecFn,
    ) -> None:
        self.root: Path = Path(root).resolve()
        self._spec: Spec = spec
        self._process_env: dict[str, str] = dict(process_env)
        self._exec_fn: ExecFn = exec_fn
        self._model_cache: ComposeModel | None = None
        self._settings_cache: SettingsSnapshot | None = None
        self._raw_port_vars_cache: tuple[PortVarSpec, ...] | None = None
        self._raw_json_cache: dict[str, object] | None = None
        self._raw_lock: threading.Lock = threading.Lock()
        self._cache_lock: threading.Lock = threading.Lock()

    @property
    def project_name(self) -> str:
        """项目名快速读取：不触发 compose config 子进程，供容器观测与配置观测真并行。"""
        cached = self._model_cache
        if cached is not None:
            return cached.project
        try:
            text = (self.root / "compose.yaml").read_text(encoding="utf-8")
        except OSError:
            return DEFAULT_PROJECT_NAME
        for line in text.splitlines():
            m = re.match(r"^name\s*:\s*(.+?)\s*(?:#.*)?$", line)
            if m:
                val = m.group(1).strip().strip("'\"")
                if val:
                    return val
        return DEFAULT_PROJECT_NAME

    def invalidate_cache(self) -> None:
        # 缓存仅做同一轮内的只读加速；并发重复读相同配置幂等无害，不串行化子进程
        with self._cache_lock:
            self._model_cache = None
            self._settings_cache = None
            self._raw_port_vars_cache = None
            self._raw_json_cache = None

    def build_env(
        self,
        extra_env: dict[str, str] | None = None,
        include_derived: bool = True,
    ) -> dict[str, str]:
        derived = self._derived_env() if include_derived else {}
        env = dict(self._process_env)
        if "PATH" not in env:
            env["PATH"] = os.environ.get("PATH", os.defpath)
        env.update(derived)
        if extra_env:
            env.update(extra_env)
        return env

    # ==================== 派生端口（port_offsets 声明自动生效） ====================

    def _raw_config(self) -> dict[str, object]:
        """未插值 compose 配置（--no-interpolate）：供 model() 与派生端口共享同一份结果。"""
        if self._raw_json_cache is None:
            with self._raw_lock:
                if self._raw_json_cache is None:
                    # --no-interpolate 不依赖任何环境值，无需也不应注入派生 env，避免递归；
                    # 双检锁保证并行观测时 model() 与 settings() 只触发一次该子进程。
                    self._raw_json_cache = self._run_read_json(
                        ["config", "--no-interpolate", "--format", "json"],
                        include_derived=False,
                    )
        return self._raw_json_cache

    def _raw_port_vars(self) -> tuple[PortVarSpec, ...]:
        if self._raw_port_vars_cache is not None:
            return self._raw_port_vars_cache
        try:
            raw = self._raw_config()
        except DevError:
            return ()
        pvars = derive_port_vars(_as_dict(raw.get("services")))
        self._raw_port_vars_cache = pvars
        return pvars

    def _read_dotenv(self) -> dict[str, str]:
        """读取 .env 的键值与键集合（去引号标量；解析规则见 domain.dotenv.EnvDocument）。"""
        env_path = self.root / ".env"
        try:
            text = env_path.read_text(encoding="utf-8-sig") if env_path.is_file() else ""
        except OSError:
            return {}
        return EnvDocument.parse(text).raw_values()

    def _derived_env(self) -> dict[str, str]:
        """按 spec.services[*].port_offsets 推导未显式设置的端口变量（对齐 ${VAR:-default} 非空语义）。"""
        if not any(svc.port_offsets for svc in self._spec.services.values()):
            return {}
        pvars = self._raw_port_vars()
        if not pvars:
            return {}
        dotenv = self._read_dotenv()

        def find_pv(svc_name: str, container_port: int) -> PortVarSpec | None:
            return next(
                (p for p in pvars if p.service == svc_name and p.container_port == container_port),
                None,
            )

        def lookup(key: str) -> str:
            # 进程环境非空优先，其次 .env 非空值；空串视为未设
            return self._process_env.get(key) or dotenv.get(key, "")

        derived: dict[str, str] = {}
        for svc in self._spec.services.values():
            for off in svc.port_offsets:
                bp, tp = find_pv(svc.name, off.base), find_pv(svc.name, off.target)
                if bp is None or tp is None:
                    continue
                if lookup(tp.var):
                    continue  # 用户显式指定了非空目标端口，尊重显式值（由 policy 报偏移提示）
                raw_base = lookup(bp.var)
                base_val = int(raw_base) if raw_base.isdigit() else bp.default_port
                derived[tp.var] = str(base_val + off.offset)
        return derived

    # ==================== 只读模型 / 设置 / 哈希 ====================

    def _read_with_fallback(
        self,
        args: list[str],
        *,
        label: str,
        code: str,
        include_derived: bool = True,
        timeout: float = 60.0,
    ) -> tuple[subprocess.CompletedProcess[str], bool]:
        """只读 compose 调用：失败时用安全 host 覆盖重试一次，返回 (结果, 是否降级)。"""
        argv = compose_base_argv(self.root, ("*",), progress=False) + args
        proc = self._exec_fn(
            argv, capture=True, timeout=timeout, include_derived=include_derived
        )
        fallback = False
        if proc.returncode != 0:
            proc = self._exec_fn(
                argv,
                capture=True,
                extra_env=SAFE_HOST_OVERRIDES,
                timeout=timeout,
                include_derived=include_derived,
            )
            fallback = True
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise DevError(f"{label} 失败：\n{detail}", code=code)
        return proc, fallback

    def _run_read_json(self, args: list[str], *, include_derived: bool = True) -> dict[str, object]:
        proc, _ = self._read_with_fallback(
            args,
            label=f"docker compose {' '.join(args)}",
            code="model_error",
            include_derived=include_derived,
        )
        try:
            parsed = cast("object", json.loads(proc.stdout))
        except json.JSONDecodeError as exc:
            raise DevError(
                f"docker compose config 输出不是合法 JSON：{exc}", code="model_error"
            ) from None
        if type(parsed) is not dict:
            raise DevError("docker compose config JSON 顶层不是对象", code="model_error")
        return _as_dict(cast("object", parsed))

    def model(self) -> ComposeModel:
        cached = self._model_cache
        if cached is not None:
            return cached
        interp = self._run_read_json(["config", "--format", "json"])
        raw = self._raw_config()
        built = build_compose_model(interp, raw)
        with self._cache_lock:
            self._model_cache = built
        return built

    def config_hashes(self) -> dict[str, str]:
        proc, _ = self._read_with_fallback(
            ["config", "--hash", "*"], label="docker compose config --hash", code="hash_error"
        )
        hashes: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            svc, sep, digest = line.strip().partition(" ")
            if sep and svc and digest:
                hashes[svc] = digest.strip()
        return hashes

    def settings(self) -> SettingsSnapshot:
        cached = self._settings_cache
        if cached is not None:
            return cached
        snap = self._load_settings()
        with self._cache_lock:
            self._settings_cache = snap
        return snap

    def _load_settings(self) -> SettingsSnapshot:
        proc, fallback = self._read_with_fallback(
            ["config", "--environment"],
            label="docker compose config --environment",
            code="settings_error",
        )
        raw_map: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            key, sep, value = line.partition("=")
            if sep and key:
                raw_map[key] = value

        dotenv = self._read_dotenv()
        derived = self._derived_env()
        derived_keys = frozenset(derived)
        known = set(self._spec.vars) | {"COMPOSE_PROJECT_NAME"} | derived_keys
        env_keys = frozenset(dotenv)
        picked = {k: v for k, v in raw_map.items() if k in known}

        if fallback:
            for k in SAFE_HOST_OVERRIDES:
                if k in self._process_env:
                    picked[k] = self._process_env[k]
                elif k in dotenv:
                    picked[k] = dotenv[k]

        values: dict[str, str] = {}
        secrets_map: dict[str, Secret] = {}
        for k, v in picked.items():
            vspec = self._spec.vars.get(k)
            if vspec is not None and vspec.is_secret:
                secrets_map[k] = Secret(v)
            else:
                values[k] = v

        sources: dict[str, str] = {}
        for k in picked:
            if k in derived_keys and k not in env_keys and k not in self._process_env:
                sources[k] = "派生（port_offsets）"
            elif k in self._process_env and (not fallback or k not in SAFE_HOST_OVERRIDES):
                sources[k] = "进程环境"
            elif k in env_keys:
                sources[k] = ".env"
            else:
                sources[k] = "默认值"

        return SettingsSnapshot(
            values=values, secrets=secrets_map, sources=sources, env_file_keys=env_keys
        )
