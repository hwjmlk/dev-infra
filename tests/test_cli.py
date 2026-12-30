"""CLI 参数解析与退出码契约测试（不依赖 Docker 守护进程）。"""

from __future__ import annotations

import argparse
import io
import subprocess
import unittest
from unittest.mock import patch

from devinfra import docker, preflight
from devinfra.cli import _cmd_compose, _print_issues, build_parser, main


class CliContractTest(unittest.TestCase):
    def test_rotate_without_force_returns_usage_code_2(self) -> None:
        with patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(main(["init", "--rotate"]), 2)

    def test_restart_force_without_recreate_returns_usage_code_2(self) -> None:
        with patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(main(["restart", "--force"]), 2)

    def test_clean_non_interactive_without_yes_refuses(self) -> None:
        with patch("sys.stdin") as fake_stdin, patch("sys.stderr", new=io.StringIO()):
            fake_stdin.isatty.return_value = False
            self.assertEqual(main(["clean"]), 1)

    def test_help_and_bad_usage(self) -> None:
        with self.assertRaises(SystemExit) as cm, patch("sys.stdout", new=io.StringIO()):
            main(["help", "up"])
        self.assertEqual(cm.exception.code, 0)
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", new=io.StringIO()):
            main(["no-such-command"])
        self.assertEqual(cm.exception.code, 2)

    def test_parser_handles_exec_double_dash_and_negative_like_args(self) -> None:
        parser = build_parser()
        ns = parser.parse_args(["exec", "mysql", "--", "sh", "-c", "echo hi"])
        cmd = list(ns.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        self.assertEqual(cmd, ["sh", "-c", "echo hi"])


class CliBehaviorTest(unittest.TestCase):
    def test_compose_passthrough_pins_project_name(self) -> None:
        captured: list[list[str]] = []
        with (
            patch.object(docker, "project_name", return_value="dev-infra"),
            patch.object(docker, "passthrough", side_effect=lambda a: captured.append(a) or 0),
        ):
            rc = _cmd_compose(argparse.Namespace(args=["--", "down", "-v"]))
        self.assertEqual(rc, 0)
        self.assertEqual(captured, [["docker", "compose", "-p", "dev-infra", "down", "-v"]])

    def test_restart_without_targets_only_restarts_running_services(self) -> None:

        containers = {
            "redis": {"state": "running", "name": "dev-infra-redis-1"},
            "mysql": {"state": "exited", "name": "dev-infra-mysql-1"},
            "kafka": {"state": "paused", "name": "dev-infra-kafka-1"},
        }
        captured: list[list[str]] = []
        with (
            patch.object(
                docker, "compose_config", return_value={"services": {k: {} for k in containers}}
            ),
            patch.object(docker, "project_containers", return_value=containers),
            patch.object(docker, "passthrough", side_effect=lambda a: captured.append(a) or 0),
        ):
            self.assertEqual(main(["restart"]), 0)
        self.assertEqual(len(captured), 1)
        restarted = captured[0][captured[0].index("restart") + 1 :]
        self.assertEqual(restarted, ["kafka", "redis"])

    def test_restart_without_running_services_is_noop_success(self) -> None:
        from devinfra.cli import main

        with (
            patch.object(docker, "compose_config", return_value={"services": {"redis": {}}}),
            patch.object(
                docker,
                "project_containers",
                return_value={"redis": {"state": "exited", "name": "dev-infra-redis-1"}},
            ),
            patch.object(docker, "passthrough") as m_pass,
            patch("sys.stdout", new=io.StringIO()),
        ):
            self.assertEqual(main(["restart"]), 0)
        m_pass.assert_not_called()

    def test_print_issues_redacts_secret_values(self) -> None:
        secret = "SuperSensitivePass99"
        with (
            patch("devinfra.preflight.dotenv_values", return_value={"MYSQL_ROOT_PASSWORD": secret}),
            patch("sys.stderr", new=io.StringIO()) as err,
        ):
            _print_issues([preflight.Issue("FAIL", f"bad secret {secret}", f"rotate {secret}")])
            out = err.getvalue()
        self.assertNotIn(secret, out)
        self.assertIn("********", out)


class PureDockerHelpersTest(unittest.TestCase):
    def test_compose_base_profiles_and_mem_format(self) -> None:
        argv = docker.compose_base(["mq"])
        self.assertIn("--profile", argv)
        self.assertEqual(argv[argv.index("--profile") + 1], "mq")
        self.assertIn("-p", argv)
        self.assertEqual(argv[argv.index("-p") + 1], docker.project_name())
        self.assertEqual(docker.format_mem(1024**3), "1g")
        self.assertEqual(docker.format_mem(256 * 1024**2), "256m")


class ImageVolumesBatchTest(unittest.TestCase):
    def test_single_inspect_when_all_images_present(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            out = '{"/var/lib/mysql":{}}\n{"/data":{}}\n'
            return subprocess.CompletedProcess(argv, 0, out, "")

        with patch.object(docker, "run", side_effect=fake_run):
            got = docker.image_volumes_batch(["img-a", "img-b", "", "img-a"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(got, {"img-a": ["/var/lib/mysql"], "img-b": ["/data"]})

    def test_falls_back_to_per_image_inspect_on_batch_failure(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if len(argv) > 6:  # 批量调用
                return subprocess.CompletedProcess(argv, 1, "", "No such image: img-b")
            out = '{"/data":{}}\n' if argv[3] == "img-a" else "null\n"
            return subprocess.CompletedProcess(argv, 0, out, "")

        with patch.object(docker, "run", side_effect=fake_run):
            got = docker.image_volumes_batch(["img-a", "img-b"])
        self.assertEqual(len(calls), 3)  # 1 次批量 + 2 次逐个
        self.assertEqual(got, {"img-a": ["/data"], "img-b": []})


if __name__ == "__main__":
    unittest.main()
