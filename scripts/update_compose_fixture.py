#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""可复现地生成 tests/fixtures/compose_services.json（5 个服务的最小语义投影）。

安全与确定性约束：
- 绝不在仓库根目录运行 `docker compose config` 后导出 JSON（那会读取真实 `.env` 密钥）。
- 把 compose.yaml 与 config/ 复制到临时目录，以 `--project-directory <临时目录>` 运行，
  子进程环境只保留 Docker 连接必需变量与固定假密钥，不继承宿主进程的端口/项目名/密钥变量。
- 只导出测试与预检关心的字段，并归一化端口/卷/绑定源路径（bind source 映射为 `<ROOT>/...`），
  避免临时目录路径或 Compose 非关键序列化字段造成跨机器假差异。

用法：
  python3 scripts/update_compose_fixture.py          # 重写 fixture
  python3 scripts/update_compose_fixture.py --check  # CI 新鲜度检查（不写文件）
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "compose_services.json"
FIXTURE_SERVICES = ("caddy", "kafka", "mongo-express", "mysql", "nginx")
_PROJECT_ENV = "dev-infra-fixture-isolated"

# 子进程环境白名单（不含任何密钥、端口、COMPOSE_* 或代理插值变量）
_PASSTHROUGH_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "DOCKER_HOST",
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
    "XDG_CONFIG_HOME",
)


def _dummy_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _PASSTHROUGH_ENV_KEYS if os.environ.get(k)}
    spec = tomllib.loads((ROOT / "spec.toml").read_text(encoding="utf-8"))
    for name in spec.get("secrets", {}):
        # 确定性假密钥：长度充足、字符安全，且不会与真实密码混淆
        digest = hashlib.sha256(f"fixture-only::{name}".encode()).hexdigest()
        env[str(name)] = f"FixtureDummy_{digest[:28]}"
    # 只给非默认测试端口留空（全部走 compose 默认端口），确保 CI 与本地结果一致
    return env


def _project_service(cfg: dict[str, Any], temp_root: Path) -> dict[str, Any]:
    raw_ports = cfg.get("ports") or []
    ports = []
    for p in raw_ports:
        if not isinstance(p, dict):
            continue
        ports.append(
            {
                "host_ip": str(p.get("host_ip") or "0.0.0.0"),
                "protocol": str(p.get("protocol") or "tcp"),
                "published": str(p.get("published") or ""),
                "target": int(p.get("target") or 0),
            }
        )
    ports.sort(key=lambda x: (x["protocol"], x["published"], x["target"]))

    raw_dep = cfg.get("depends_on") or {}
    depends_on: dict[str, dict[str, str]] = {}
    if isinstance(raw_dep, dict):
        for dep_name, dep_meta in raw_dep.items():
            condition = (
                str(dep_meta.get("condition", "service_started"))
                if isinstance(dep_meta, dict)
                else "service_started"
            )
            depends_on[str(dep_name)] = {"condition": condition}
    depends_on = dict(sorted(depends_on.items()))

    volumes = []
    for m in cfg.get("volumes") or []:
        if not isinstance(m, dict):
            continue
        vtype = str(m.get("type") or "")
        source = str(m.get("source") or "")
        if vtype == "bind" and source:
            rel = Path(source).resolve().relative_to(temp_root)
            source = f"<ROOT>/{rel.as_posix()}"
        volumes.append(
            {
                "source": source,
                "target": str(m.get("target") or ""),
                "type": vtype,
            }
        )
    volumes.sort(key=lambda x: (x["type"], x["source"], x["target"]))

    raw_env = cfg.get("environment") or {}
    environment = {str(k): (str(v) if v is not None else "") for k, v in sorted(raw_env.items())}
    raw_mem = cfg.get("mem_limit") or 0
    mem_int = int(raw_mem) if str(raw_mem).isdigit() else int(float(raw_mem))

    return {
        "depends_on": depends_on,
        "environment": environment,
        "image": str(cfg.get("image") or ""),
        "mem_limit": str(mem_int),
        "ports": ports,
        "profiles": sorted(str(p) for p in (cfg.get("profiles") or [])),
        "tmpfs": sorted(str(t) for t in (cfg.get("tmpfs") or [])),
        "volumes": volumes,
    }


def render_fixture() -> str:
    with tempfile.TemporaryDirectory(prefix="dev-infra-fixture-") as td:
        tmp = Path(td).resolve()
        compose_copy = tmp / "compose.yaml"
        shutil.copy2(ROOT / "compose.yaml", compose_copy)
        shutil.copytree(ROOT / "config", tmp / "config")
        argv = [
            "docker",
            "compose",
            "-p",
            _PROJECT_ENV,
            "-f",
            str(compose_copy),
            "--project-directory",
            str(tmp),
            "--profile",
            "*",
            "config",
            "--format",
            "json",
        ]
        proc = subprocess.run(
            argv,
            cwd=str(tmp),
            env=_dummy_env(),
            text=True,
            capture_output=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise SystemExit(
                f"❌ docker compose config 导出失败（rc={proc.returncode}）：\n{proc.stderr.strip()}"
            )
        data = json.loads(proc.stdout)
        services = data.get("services") or {}
        projection = {name: _project_service(services[name], tmp) for name in FIXTURE_SERVICES}
    return json.dumps(projection, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只校验仓库内 fixture 是否为最新")
    args = parser.parse_args()

    expected = render_fixture()
    if args.check:
        current = FIXTURE_PATH.read_text(encoding="utf-8") if FIXTURE_PATH.is_file() else ""
        if current != expected:
            diff = "".join(
                difflib.unified_diff(
                    current.splitlines(True),
                    expected.splitlines(True),
                    fromfile="current fixture",
                    tofile="compose.yaml 重新生成",
                )
            )
            sys.stderr.write(diff[:6000])
            print(
                "\n❌ tests/fixtures/compose_services.json 与 compose.yaml 不同步："
                "运行 python3 scripts/update_compose_fixture.py 后提交",
                file=sys.stderr,
            )
            return 1
        print("✅ compose fixture 与 compose.yaml 同步")
        return 0

    FIXTURE_PATH.write_text(expected, encoding="utf-8")
    print(f"已更新 {FIXTURE_PATH.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
