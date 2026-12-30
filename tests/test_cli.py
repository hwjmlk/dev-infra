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

    def test_compose_passthrough_rejects_project_and_file_overrides(self) -> None:
        bad_args = [
            ["-p", "other", "down", "-v"],
            ["-pother", "down"],
            ["--project-name", "other", "ps"],
            ["--project-name=other", "ps"],
            ["-f", "other.yaml", "up"],
            ["-fother.yaml", "ps"],
            ["--file=other.yaml", "ps"],
            ["--project-directory", "/tmp/other", "down"],
            ["--project-directory=/tmp/other", "ps"],
        ]
        for extra in bad_args:
            with (
                self.subTest(extra=extra),
                patch.object(docker, "passthrough") as m_pass,
                patch("sys.stderr", new=io.StringIO()),
            ):
                self.assertEqual(main(["compose", "--", *extra]), 2)
                m_pass.assert_not_called()

    def test_compose_passthrough_allows_ordinary_compose_flags(self) -> None:
        with (
            patch.object(docker, "passthrough", return_value=0) as m_pass,
            patch.object(docker, "project_name", return_value="dev-infra"),
        ):
            self.assertEqual(main(["compose", "--", "--profile", "mq", "ps", "-a"]), 0)
        m_pass.assert_called_once()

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

    def test_down_aborts_without_passthrough_when_container_query_fails(self) -> None:
        services = {
            "mongodb": {},
            "mongo-express": {"depends_on": {"mongodb": {"condition": "service_healthy"}}},
        }
        with (
            patch.object(docker, "compose_config", return_value={"services": services}),
            patch.object(
                docker, "project_containers", side_effect=docker.DevError("docker ps failed")
            ),
            patch.object(docker, "passthrough") as m_pass,
            patch("sys.stderr", new=io.StringIO()),
        ):
            self.assertEqual(main(["down", "mongodb"]), 1)
        m_pass.assert_not_called()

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


class CliCommandBehaviorTest(unittest.TestCase):
    def test_init_example_rejects_force_or_rotate_combinations(self) -> None:
        for extra in (["--rotate"], ["--force"]):
            with (
                self.subTest(extra=extra),
                patch("devinfra.cli.write_example") as m_example,
                patch("devinfra.cli.init_env") as m_init,
                patch("sys.stderr", new=io.StringIO()),
            ):
                self.assertEqual(main(["init", "--example", *extra]), 2)
                m_example.assert_not_called()
                m_init.assert_not_called()

    def test_down_target_stops_first_and_does_not_rm_when_stop_fails(self) -> None:
        calls: list[list[str]] = []

        def fake_pass(argv: list[str]) -> int:
            calls.append(argv)
            return 1

        with (
            patch.object(docker, "compose_config", return_value={"services": {"redis": {}}}),
            patch.object(docker, "project_containers", return_value={}),
            patch.object(docker, "passthrough", side_effect=fake_pass),
        ):
            self.assertEqual(main(["down", "redis"]), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-2:], ["stop", "redis"])
        self.assertNotIn("rm", calls[0])

    def test_down_and_stop_force_skip_reverse_dependency_guard(self) -> None:
        with (
            patch.object(docker, "compose_config", return_value={"services": {"mongodb": {}}}),
            patch.object(docker, "project_containers") as m_pc,
            patch.object(docker, "passthrough", return_value=0) as m_pass,
        ):
            self.assertEqual(main(["down", "mongodb", "--force"]), 0)
            self.assertEqual(main(["stop", "mongodb", "--force"]), 0)
        m_pc.assert_not_called()
        self.assertEqual(m_pass.call_count, 3)  # down 的 stop + rm，以及 stop 的 stop

    def test_exec_non_tty_adds_T_and_returns_child_exit_code(self) -> None:
        with (
            patch.object(docker, "compose_config", return_value={"services": {"redis": {}}}),
            patch("sys.stdin") as m_stdin,
            patch.object(docker, "passthrough", return_value=7) as m_pass,
        ):
            m_stdin.isatty.return_value = False
            self.assertEqual(main(["exec", "redis", "--", "redis-cli", "ping"]), 7)
        argv = m_pass.call_args.args[0]
        self.assertIn("exec", argv)
        self.assertLess(argv.index("-T"), argv.index("redis"))
        self.assertEqual(argv[-2:], ["redis-cli", "ping"])

    def test_exec_without_command_is_usage_error(self) -> None:
        with (
            patch.object(docker, "compose_config", return_value={"services": {"redis": {}}}),
            patch.object(docker, "passthrough") as m_pass,
            patch("sys.stderr", new=io.StringIO()),
        ):
            self.assertEqual(main(["exec", "redis", "--"]), 2)
        m_pass.assert_not_called()

    def test_logs_tail_validation_and_arguments(self) -> None:
        with (
            patch.object(docker, "compose_config", return_value={"services": {"redis": {}}}),
            patch.object(docker, "passthrough", return_value=0) as m_pass,
            patch("sys.stderr", new=io.StringIO()),
        ):
            self.assertEqual(main(["logs", "redis", "--tail=-5"]), 2)
            m_pass.assert_not_called()
            self.assertEqual(main(["logs", "redis", "-f", "--tail", "50"]), 0)
        argv = m_pass.call_args.args[0]
        self.assertIn("-f", argv)
        self.assertEqual(argv[-3:], ["--tail", "50", "redis"])
        self.assertIn("logs", argv)

    def test_clean_confirmation_and_explicit_yes(self) -> None:
        with (
            patch("sys.stdin") as m_stdin,
            patch("builtins.input", return_value="no"),
            patch.object(docker, "passthrough") as m_pass,
            patch("sys.stdout", new=io.StringIO()),
        ):
            m_stdin.isatty.return_value = True
            self.assertEqual(main(["clean"]), 1)
        m_pass.assert_not_called()

        with (
            patch.object(docker, "passthrough", return_value=0) as m_pass,
            patch("sys.stderr", new=io.StringIO()),
        ):
            self.assertEqual(main(["clean", "--yes"]), 0)
        argv = m_pass.call_args.args[0]
        self.assertEqual(argv[-3:], ["down", "-v", "--remove-orphans"])

    def test_up_dry_run_and_failed_preflight_do_not_passthrough(self) -> None:
        from devinfra.envfile import Spec

        spec = Spec(secrets={}, slots={})
        with (
            patch("devinfra.cli.load_spec", return_value=spec),
            patch.object(docker, "compose_config", return_value={"services": {"redis": {}}}),
            patch("devinfra.cli.preflight.run_checks", return_value=[]) as m_checks,
            patch.object(docker, "passthrough") as m_pass,
            patch("sys.stdout", new=io.StringIO()) as out,
        ):
            self.assertEqual(main(["up", "redis", "--dry-run"]), 0)
            m_pass.assert_not_called()
            self.assertIn("--dry-run 未实际执行", out.getvalue())
            self.assertTrue(m_checks.called)

        with (
            patch("devinfra.cli.load_spec", return_value=spec),
            patch.object(docker, "compose_config", return_value={"services": {"redis": {}}}),
            patch(
                "devinfra.cli.preflight.run_checks",
                return_value=[preflight.Issue("FAIL", "port busy")],
            ),
            patch.object(docker, "passthrough") as m_pass,
            patch("sys.stderr", new=io.StringIO()),
        ):
            self.assertEqual(main(["up", "redis"]), 1)
            m_pass.assert_not_called()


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
