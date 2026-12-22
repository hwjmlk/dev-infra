from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

from devinfra import cli
from devinfra import commands
from devinfra.envfile import Env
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
        args = cast(list[str], comp.call_args[0][1])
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


class LoadContextRootCauseTest(unittest.TestCase):
    """特征测试：compose config 失败的根因不得被泛化报错吞掉。"""

    def test_config_failure_keeps_compose_stderr_root_cause(self) -> None:
        cause = "docker compose config 失败：\nno image specified for service 'x'"
        with mock.patch("devinfra.cli.load_catalog", return_value=None), \
                mock.patch("devinfra.cli.load_facts",
                           side_effect=DevError(cause)), \
                mock.patch("devinfra.cli.cmd_mod.light_compose_env",
                           return_value=None):
            with self.assertRaises(DevError) as ctx:
                cli._load_context(Path("/tmp"), Env({}, {}))  # pyright: ignore[reportPrivateUsage]
        self.assertIn("no image specified", str(ctx.exception))

    def test_host_env_error_reported_before_compose(self) -> None:
        with mock.patch("devinfra.cli.load_catalog", return_value=None), \
                mock.patch("devinfra.cli.load_facts") as load:
            with self.assertRaises(DevError) as ctx:
                cli._load_context(Path("/tmp"),  # pyright: ignore[reportPrivateUsage]
                                  Env({"BIND_ADDR": "localhost"}, {}))
        load.assert_not_called()
        self.assertIn("BIND_ADDR", str(ctx.exception))

    def test_doctor_without_facts_keeps_root_cause(self) -> None:
        out = io.StringIO()
        with mock.patch("devinfra.cli.check_runtime", return_value=[]), \
                contextlib.redirect_stdout(out):
            code = cli._doctor_without_facts(  # pyright: ignore[reportPrivateUsage]
                Path("/tmp"), False, cause="invalid IP address: localhost")
        self.assertEqual(code, 1)
        self.assertIn("invalid IP address: localhost", out.getvalue())

    def test_compose_passthrough_does_not_inject_placeholder_env(self) -> None:
        args = cli.ParsedArgs(args=["--", "up", "mysql"])
        with mock.patch("devinfra.cli.compose",
                        return_value=mock.Mock(returncode=0)) as comp:
            code = cli._cmd_compose(Path("/tmp"), args)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(code, 0)
        self.assertIsNone(cast(object, comp.call_args.kwargs["env"]))
        self.assertEqual(cast(list[str], comp.call_args[0][1]), ["up", "mysql"])


if __name__ == "__main__":
    unittest.main()
