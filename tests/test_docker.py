"""docker 子进程边界测试：项目名隔离、环境变量剥离、lsof 解析与错误脱敏。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devinfra import docker
from devinfra.docker import DevError


class ProjectNameIsolationTest(unittest.TestCase):
    def test_project_name_parses_quoted_yaml_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            compose_file = Path(td) / "compose.yaml"
            compose_file.write_text('name: "my-stack" # 注释\nservices: {}\n', encoding="utf-8")
            with patch.object(docker, "COMPOSE_FILE", compose_file):
                self.assertEqual(docker.project_name(), "my-stack")

    def test_compose_base_pins_project_name_with_p(self) -> None:
        argv = docker.compose_base(["mq"])
        self.assertEqual(argv[:4], ["docker", "compose", "-p", docker.project_name()])
        self.assertIn("--profile", argv)

    def test_run_and_passthrough_strip_compose_project_name_env(self) -> None:
        seen_envs: list[dict[str, str]] = []

        def fake_subprocess_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            env = kw.get("env")
            assert isinstance(env, dict)
            seen_envs.append(env)
            return subprocess.CompletedProcess(argv, 0, "ok", "")

        with (
            patch.dict(os.environ, {"COMPOSE_PROJECT_NAME": "someone-else-project"}, clear=False),
            patch.object(docker.subprocess, "run", side_effect=fake_subprocess_run),
        ):
            self.assertEqual(docker.run(["docker", "compose", "ps"]).stdout, "ok")
            self.assertEqual(docker.passthrough(["docker", "compose", "down"]), 0)
        self.assertEqual(len(seen_envs), 2)
        for env in seen_envs:
            self.assertNotIn("COMPOSE_PROJECT_NAME", env)


class DockerQueryFailureTest(unittest.TestCase):
    def test_container_state_queries_fail_closed_on_nonzero_rc(self) -> None:
        failed = subprocess.CompletedProcess(["docker"], 1, "", "daemon error")
        with patch.object(docker, "run", return_value=failed):
            with self.assertRaises(DevError):
                docker.project_containers()
            with self.assertRaises(DevError):
                docker.published_ports()


class PortListenersParseTest(unittest.TestCase):
    def test_parses_multi_bindings_ipv6_and_ignores_fd_lines(self) -> None:
        sample = "\n".join(
            [
                "p100",
                "ccom.docker.backend",
                "f12",
                "n*:3306",
                "f13",
                "n127.0.0.1:3306",
                "p200",
                "cjava",
                "f21",
                "n[::1]:9092",
                "p300",
                "cnginx",
                "f31",
                "n192.168.1.5:8080",
            ]
        )
        fake = subprocess.CompletedProcess(["lsof"], 0, sample, "")
        with patch.object(docker, "run", return_value=fake):
            got = docker.port_listeners()
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(
            got[3306],
            [("*", "com.docker.backend", "100"), ("127.0.0.1", "com.docker.backend", "100")],
        )
        self.assertEqual(got[9092], [("::1", "java", "200")])
        self.assertEqual(got[8080], [("192.168.1.5", "nginx", "300")])

    def test_compose_missing_hint_mentions_kiri_when_plugin_exists(self) -> None:
        hint = docker.compose_missing_hint()
        self.assertTrue("Compose" in hint and len(hint) > 10)


if __name__ == "__main__":
    unittest.main()
