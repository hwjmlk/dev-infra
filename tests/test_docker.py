"""docker 子进程边界测试：项目名隔离、环境变量剥离、lsof 解析与错误脱敏。"""

from __future__ import annotations

import json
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

    def test_project_name_fails_closed_when_file_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "missing.yaml"
            with (
                patch.object(docker, "COMPOSE_FILE", missing),
                self.assertRaises(DevError),
            ):
                docker.project_name()

    def test_project_name_fails_closed_without_top_level_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            compose_file = Path(td) / "compose.yaml"
            compose_file.write_text("services: {}\n", encoding="utf-8")
            with (
                patch.object(docker, "COMPOSE_FILE", compose_file),
                self.assertRaises(DevError),
            ):
                docker.project_name()

    def test_compose_base_pins_project_name_with_p(self) -> None:
        argv = docker.compose_base()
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

    def test_redact_ignores_trivially_short_secrets(self) -> None:
        text = "端口 3306 被占用，第 1 行失败，真实密钥 SuperSensitivePass99 泄露"
        out = docker.redact(text, ["1", "33", "SuperSensitivePass99"])
        self.assertIn("端口 3306 被占用，第 1 行失败", out)
        self.assertNotIn("SuperSensitivePass99", out)
        self.assertIn("********", out)

    def test_published_ports_reads_structured_inspect_host_ip_and_labels(self) -> None:
        ps_ok = subprocess.CompletedProcess(["docker"], 0, "c1\nc2\n", "")
        payload = [
            {
                "Name": "/mall-mysql-1",
                "Config": {"Labels": {"com.docker.compose.project": "mall"}},
                "NetworkSettings": {
                    "Ports": {
                        "3306/tcp": [{"HostIp": "192.168.1.20", "HostPort": "13306"}],
                        "3306/udp": [{"HostIp": "0.0.0.0", "HostPort": "13307"}],
                    }
                },
            },
            {
                "Name": "/standalone",
                "Config": {"Labels": None},
                "NetworkSettings": {"Ports": {"8080/tcp": [{"HostIp": "", "HostPort": "8080"}]}},
            },
        ]
        inspect_ok = subprocess.CompletedProcess(["docker"], 0, json.dumps(payload), "")
        with patch.object(docker, "run", side_effect=[ps_ok, inspect_ok]) as m_run:
            got = docker.published_ports()
        self.assertEqual(
            got,
            [
                docker.PublishedPort(13306, "192.168.1.20", "mall-mysql-1", "mall"),
                docker.PublishedPort(8080, "0.0.0.0", "standalone", ""),
            ],
        )
        self.assertEqual(m_run.call_args_list[1].args[0][:3], ["docker", "container", "inspect"])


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

    def test_compose_missing_hint_mentions_compose(self) -> None:
        hint = docker.compose_missing_hint()
        self.assertIn("Compose", hint)


class PassthroughAndParserTest(unittest.TestCase):
    def test_passthrough_wraps_oserror_as_deverror(self) -> None:
        with (
            patch("subprocess.run", side_effect=PermissionError("operation not permitted")),
            self.assertRaises(DevError),
        ):
            docker.passthrough(["docker", "ps"])

    def test_parse_lsof_listeners_handles_ipv4_ipv6_and_dedup(self) -> None:
        output = (
            "p123\ncpython\nn127.0.0.1:8080\nn[::1]:9090\nn*:6379\np123\ncpython\nn127.0.0.1:8080\n"
        )
        got = docker.parse_lsof_listeners(output)
        self.assertEqual(got[8080], [("127.0.0.1", "python", "123")])
        self.assertEqual(got[9090], [("::1", "python", "123")])
        self.assertEqual(got[6379], [("*", "python", "123")])

    def test_mysql_auth_status_maps_exit_codes_and_stderr(self) -> None:
        cases = [
            (0, "", docker.MysqlAuthStatus.OK),
            (1, "ERROR 1045 (28000): Access denied", docker.MysqlAuthStatus.WRONG_PASSWORD),
            (2, "ERROR 2003: Can't connect", docker.MysqlAuthStatus.UNREACHABLE),
        ]
        for rc, stderr, expected in cases:
            with self.subTest(rc=rc, stderr=stderr):
                proc = subprocess.CompletedProcess([], rc, stdout="", stderr=stderr)
                with patch.object(docker, "run", return_value=proc):
                    self.assertIs(docker.mysql_auth_status("mysql-1", "any-pwd"), expected)
        with patch.object(docker, "run", side_effect=DevError("timeout")):
            self.assertIs(
                docker.mysql_auth_status("mysql-1", "any-pwd"),
                docker.MysqlAuthStatus.UNREACHABLE,
            )

    def test_mysql_auth_status_passes_password_only_via_env(self) -> None:
        pwd = "test-only-pwd-123456"
        proc = subprocess.CompletedProcess([], 0, stdout="1\n", stderr="")
        with patch.object(docker, "run", return_value=proc) as m_run:
            docker.mysql_auth_status("mysql-1", pwd)
        argv, kw = m_run.call_args
        self.assertNotIn(pwd, " ".join(argv[0]))
        self.assertEqual(kw["extra_env"], {"MYSQL_PWD": pwd})


if __name__ == "__main__":
    unittest.main()
