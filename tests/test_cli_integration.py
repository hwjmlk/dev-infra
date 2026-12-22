from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast

from devinfra.envfile import parse_env_file
from devinfra.facts import JsonObject

REPO = Path(__file__).resolve().parent.parent
FILES = ["compose.yaml", "catalog.toml", ".env.example", "README.md",
         "dev", "config", "devinfra"]


def _has_compose_cli() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        proc = subprocess.run(["docker", "compose", "version", "--short"],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _daemon_ok() -> bool:
    try:
        proc = subprocess.run(["docker", "info", "--format", "{{.MemTotal}}"],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and proc.stdout.strip().isdigit()


def _obj(value: object) -> JsonObject:
    assert isinstance(value, dict)
    return cast(JsonObject, value)


def _copy_repo() -> Path:
    tmp = Path(tempfile.mkdtemp())
    for name in FILES:
        src = REPO / name
        dst = tmp / name
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
    return tmp


@unittest.skipUnless(_has_compose_cli(), "需要 docker compose CLI")
class CliIntegrationTest(unittest.TestCase):
    def _run(self, root: Path, *args: str, cwd: Path | None = None):
        env = {**os.environ, "DEV_INFRA_ROOT": str(root)}
        return subprocess.run(
            [sys.executable, str(root / "dev"), *args],
            cwd=str(cwd or root), env=env, text=True, capture_output=True,
            timeout=60)

    def test_doctor_without_env_reports_instead_of_aborting(self) -> None:
        root = _copy_repo()
        try:
            proc = self._run(root, "doctor")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("缺少 .env", proc.stdout)
            self.assertIn("compose 配置", proc.stdout)
            self.assertIn("catalog", proc.stdout)
        finally:
            shutil.rmtree(root)

    def test_versions_and_urls_without_env(self) -> None:
        root = _copy_repo()
        try:
            proc = self._run(root, "versions")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("mysql", proc.stdout)
            proc = self._run(root, "urls", "--all")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("jdbc:mysql://localhost:3306", proc.stdout)
        finally:
            shutil.rmtree(root)

    def test_init_preserve_and_rotate(self) -> None:
        root = _copy_repo()
        try:
            proc = self._run(root, "init")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            env_path = root / ".env"
            self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
            first = parse_env_file(env_path, process_values={})
            self.assertEqual(len(first), 11)
            proc = self._run(root, "init")
            self.assertNotEqual(proc.returncode, 0)
            proc = self._run(root, "init", "--force")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            second = parse_env_file(env_path, process_values={})
            self.assertEqual(first, second)
            proc = self._run(root, "init", "--force", "--rotate-secrets")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            third = parse_env_file(env_path, process_values={})
            self.assertNotEqual(first, third)
            self.assertIn("已轮换密钥", proc.stdout)
            self.assertIn("数据卷", proc.stdout)
        finally:
            shutil.rmtree(root)

    def test_relative_root(self) -> None:
        root = _copy_repo()
        try:
            parent = root.parent
            env = {**os.environ, "DEV_INFRA_ROOT": root.name}
            proc = subprocess.run(
                [sys.executable, str(root / "dev"), "versions"],
                cwd=str(parent), env=env, text=True, capture_output=True,
                timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("mysql", proc.stdout)
        finally:
            shutil.rmtree(root)

    @unittest.skipUnless(_daemon_ok(), "需要可用的 Docker daemon")
    def test_dry_run_after_init(self) -> None:
        root = _copy_repo()
        try:
            self.assertEqual(self._run(root, "init").returncode, 0)
            proc = self._run(root, "up", "db", "--dry-run", "--force")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("mongodb", proc.stdout)
            self.assertIn("mongo-express", proc.stdout)
        finally:
            shutil.rmtree(root)

    def test_dry_run_without_env_is_friendly(self) -> None:
        root = _copy_repo()
        try:
            proc = self._run(root, "up", "db", "--dry-run")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("缺少 .env", proc.stderr)
        finally:
            shutil.rmtree(root)

    def test_compose_config_structure_regressions(self) -> None:
        root = _copy_repo()
        try:
            shutil.copy2(root / ".env.example", root / ".env")
            proc = subprocess.run(
                ["docker", "compose", "--profile", "*", "config", "--format", "json"],
                cwd=str(root), text=True, capture_output=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            cfg = cast(JsonObject, cast(object, json.loads(proc.stdout)))
            services = _obj(cfg["services"])
            mongo_express = _obj(services["mongo-express"])
            self.assertIn("/status", " ".join(
                cast(list[str], _obj(mongo_express["healthcheck"])["test"])))
            kafka = _obj(services["kafka"])
            self.assertIn("localhost:29092", " ".join(
                cast(list[str], _obj(kafka["healthcheck"])["test"])))
            kafka_env = _obj(kafka["environment"])
            self.assertEqual(kafka_env.get("CLUSTER_ID"),
                             "5L6g3nShT-eMCtK--X86sw")
            self.assertNotIn("KAFKA_CLUSTER_ID", kafka_env)
            rocketmq = _obj(services["rocketmq-broker"])
            rocketmq_env = _obj(rocketmq["environment"])
            self.assertEqual(rocketmq_env.get("ROCKETMQ_HOST"),
                             "host.docker.internal")
            rustfs_env = _obj(_obj(services["rustfs"])["environment"])
            self.assertIn("RUSTFS_ACCESS_KEY", rustfs_env)
            self.assertIn("RUSTFS_SECRET_KEY", rustfs_env)
            for name, svc in services.items():
                image = cast(str, _obj(svc)["image"])
                self.assertNotIn(":latest", image, name)
                self.assertTrue(image.rsplit(":", 1)[-1], name)
        finally:
            shutil.rmtree(root)

    def test_doctor_bad_bind_addr_reports_cause(self) -> None:
        root = _copy_repo()
        try:
            shutil.copy2(root / ".env.example", root / ".env")
            (root / ".env").chmod(0o600)
            with (root / ".env").open("a", encoding="utf-8") as handle:
                handle.write("BIND_ADDR=localhost\n")
            proc = self._run(root, "doctor")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("BIND_ADDR 必须是 IPv4", proc.stdout)
        finally:
            shutil.rmtree(root)


if __name__ == "__main__":
    unittest.main()
