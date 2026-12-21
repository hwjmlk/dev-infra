from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from unittest import mock

from devinfra import cli
from devinfra import commands
from devinfra.errors import DevError


class LightCommandTest(unittest.TestCase):
    def test_exec_returns_child_exit_code(self) -> None:
        proc = mock.Mock(returncode=42)
        with mock.patch("devinfra.commands.light_compose_env",
                        return_value=None), \
                mock.patch("devinfra.commands.compose",
                           return_value=proc) as comp, \
                mock.patch("devinfra.commands.compose_services",
                           return_value=["mysql"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = commands.run_exec(Path("/tmp"), "mysql", ["--", "false"])
        self.assertEqual(code, 42)
        args = comp.call_args[0][1]
        self.assertEqual(args[:2], ["exec", "-T"])
        self.assertIn("退出码为 42", err.getvalue())

    def test_exec_unknown_service(self) -> None:
        proc = mock.Mock(returncode=1)
        with mock.patch("devinfra.commands.light_compose_env",
                        return_value=None), \
                mock.patch("devinfra.commands.compose", return_value=proc), \
                mock.patch("devinfra.commands.compose_services",
                           return_value=["mysql"]):
            with self.assertRaises(DevError) as ctx:
                commands.run_exec(Path("/tmp"), "nope", ["--", "echo"])
        self.assertIn("未知服务", str(ctx.exception))

    def test_exec_requires_command(self) -> None:
        with mock.patch("devinfra.commands.light_compose_env",
                        return_value=None), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["exec", "mysql"]), 1)

    def test_logs_negative_tail(self) -> None:
        with mock.patch("devinfra.commands.light_compose_env",
                        return_value=None), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["logs", "mysql", "--tail", "-1"]), 1)

    def test_clean_uses_placeholder_env_without_secrets(self) -> None:
        root = Path("/tmp")
        with mock.patch("devinfra.commands.light_compose_env",
                        return_value={"A": "placeholder"}), \
                mock.patch("devinfra.commands.compose") as comp:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = commands.run_clean(root, yes=True)
        self.assertEqual(code, 0)
        self.assertEqual(comp.call_args.kwargs["env"], {"A": "placeholder"})
        self.assertEqual(comp.call_args[0][1],
                         ["down", "-v", "--remove-orphans"])


if __name__ == "__main__":
    unittest.main()
