"""CLI 参数解析与退出码契约测试（不依赖 Docker 守护进程）。"""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from devinfra import docker
from devinfra.cli import build_parser, main


class CliContractTest(unittest.TestCase):
    def test_rotate_without_force_returns_usage_code_2(self) -> None:
        with patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(main(["init", "--rotate"]), 2)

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


class PureDockerHelpersTest(unittest.TestCase):
    def test_compose_base_profiles_and_mem_format(self) -> None:
        argv = docker.compose_base(["mq"])
        self.assertIn("--profile", argv)
        self.assertEqual(argv[argv.index("--profile") + 1], "mq")
        self.assertEqual(docker.format_mem(1024**3), "1g")
        self.assertEqual(docker.format_mem(256 * 1024**2), "256m")


if __name__ == "__main__":
    unittest.main()
