#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""可复现地生成 tests/fixtures/compose_services.json（5 个服务的最小测试投影）。

- 把 compose.yaml 与 config/ 复制到临时目录运行 `docker compose config`，绝不读取根目录真实 `.env`。
- compose.yaml 的密钥引用均带 `${VAR:-}` 默认值，干净环境下无需注入任何密码；且投影不导出
  `environment` 字段，从结构上保证 fixture 不含密钥。
- 只导出测试与预检用到的字段并归一化 bind 路径为 `<ROOT>/...`，避免跨机器/Compose 版本假差异。

用法：
  python3 scripts/update_compose_fixture.py          # 重写 fixture
  python3 scripts/update_compose_fixture.py --check  # CI 新鲜度检查（不写文件）
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "compose_services.json"
FIXTURE_SERVICES = ("caddy", "kafka", "mongo-express", "mysql", "nginx")

_PASSTHROUGH_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "DOCKER_HOST",
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
)


def _clean_env() -> dict[str, str]:
    """最小子进程环境：不继承端口、COMPOSE_*、密钥或镜像变量。"""
    return {k: os.environ[k] for k in _PASSTHROUGH_ENV_KEYS if os.environ.get(k)}


def _project_service(cfg: dict[str, Any], temp_root: Path) -> dict[str, Any]:
    ports = sorted(
        (
            {"published": str(p.get("published") or ""), "target": int(p.get("target") or 0)}
            for p in (cfg.get("ports") or [])
            if isinstance(p, dict)
        ),
        key=lambda x: (x["published"], x["target"]),
    )
    depends_on = dict(
        sorted(
            (str(k), str(v.get("condition", "service_started")) if isinstance(v, dict) else str(v))
            for k, v in (cfg.get("depends_on") or {}).items()
        )
    )
    volumes = []
    for m in cfg.get("volumes") or []:
        if not isinstance(m, dict):
            continue
        vtype, source = str(m.get("type") or ""), str(m.get("source") or "")
        if vtype == "bind" and source:
            source = f"<ROOT>/{Path(source).resolve().relative_to(temp_root).as_posix()}"
        volumes.append({"source": source, "target": str(m.get("target") or ""), "type": vtype})
    volumes.sort(key=lambda x: (x["type"], x["source"], x["target"]))

    return {
        "depends_on": depends_on,
        "image": str(cfg.get("image") or ""),
        "mem_limit": str(int(cfg.get("mem_limit") or 0)),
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
        proc = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                "dev-infra-fixture-isolated",
                "-f",
                str(compose_copy),
                "--project-directory",
                str(tmp),
                "--profile",
                "*",
                "config",
                "--format",
                "json",
            ],
            cwd=str(tmp),
            env=_clean_env(),
            text=True,
            capture_output=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise SystemExit(
                f"❌ docker compose config 导出失败（rc={proc.returncode}）：\n{proc.stderr.strip()}"
            )
        services = json.loads(proc.stdout).get("services") or {}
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
