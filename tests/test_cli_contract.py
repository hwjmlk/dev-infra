"""CLI 契约测试：JSON Envelope、--stream jsonl NDJSON、四态错误报告、退出码 0-6 与密钥零泄漏。"""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import cast

from devinfra.app.context import AppContext
from devinfra.cli import main
from devinfra.errors import DaemonError, SpecSchemaError
from tests.helpers import make_ctx, make_model, make_settings


def _obj(v: object) -> dict[str, object]:
    assert isinstance(v, dict), f"期望 dict，实际 {type(v).__name__}"
    return cast("dict[str, object]", v)


def _arr(v: object) -> list[object]:
    assert isinstance(v, list)
    return list(cast("list[object]", v))


def _load(text: str) -> dict[str, object]:
    return _obj(cast("object", json.loads(text)))


def _run(
    argv: list[str],
    ctx: AppContext | None = None,
    factory: Callable[[Path], AppContext] | None = None,
) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = main(argv, process_env={}, ctx_factory=factory or (lambda _r: cast(AppContext, ctx)))
    return rc, out.getvalue(), err.getvalue()


class EnvelopeTests(unittest.TestCase):
    def _ctx(self, d: str) -> AppContext:
        ctx, *_ = make_ctx(
            Path(d), settings=make_settings({"MYSQL_ROOT_PASSWORD": "StrongPass999abCdEf"})
        )
        return ctx

    def test_success_envelope_across_flag_positions(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx = self._ctx(d)
            for argv in (
                ["--output", "json", "versions"],
                ["--json", "versions"],
                ["versions", "--output", "json"],
                ["versions", "--json"],
            ):
                with self.subTest(argv=argv):
                    rc, out, err = _run(list(argv), ctx)
                    self.assertEqual(rc, 0, err)
                    payload = _load(out)
                    self.assertEqual(set(payload), {"ok", "command", "data", "error"})
                    self.assertTrue(payload["ok"])
                    self.assertEqual(payload["command"], "versions")
                    self.assertIsNone(payload["error"])
                    self.assertEqual(len(_arr(payload["data"])), 10)

    def test_up_dry_run_json_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = {"MYSQL_ROOT_PASSWORD": "StrongPass999abCdEf"}
            ctx, *_ = make_ctx(Path(d), settings=make_settings(vals))
            rc, out, _ = _run(["up", "mysql", "--dry-run", "--json"], ctx)
            self.assertEqual(rc, 0)
            payload = _load(out)
            self.assertTrue(payload["ok"])
            data = _obj(payload["data"])
            report = _obj(data["report"])
            self.assertTrue(report["dry_run"])
            self.assertEqual(report["status"], "succeeded")
            self.assertEqual(_arr(data["services"]), ["mysql"])

    def test_usage_error_exit2_json_envelope_even_when_build_command_fails(self) -> None:
        rc, out, _ = _run(["init", "--rotate-secrets", "--json"])
        self.assertEqual(rc, 2)
        p = _load(out)
        self.assertFalse(p["ok"])
        self.assertEqual(_obj(p["error"])["code"], "usage_error")

        rc2, _out2, _ = _run(["bogus-subcommand", "--output", "json"])
        self.assertEqual(rc2, 2)

    def test_argparse_error_returns_exit_code_2_not_exception(self) -> None:
        out, _err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            rc = main(["up", "--not-a-flag"], ctx_factory=lambda _r: self.fail("不应创建 ctx"))
        self.assertEqual(rc, 2)

    def test_preflight_error_envelope_with_findings(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, *_ = make_ctx(Path(d), settings=make_settings({}))
            rc, out, _ = _run(["up", "mysql", "--output", "json"], ctx)
            self.assertEqual(rc, 1)
            p = _load(out)
            self.assertFalse(p["ok"])
            self.assertEqual(_obj(p["error"])["code"], "preflight_failed")
            findings = _arr(_obj(p["error"])["findings"])
            self.assertTrue(findings)
            self.assertIn("code", _obj(findings[0]))
            self.assertIn("message", _obj(findings[0]))
            self.assertIn("fix", _obj(findings[0]))

    def test_compose_exec_error_exit5_envelope_with_status_and_diagnosis(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = {"MYSQL_ROOT_PASSWORD": "StrongPass999abCdEf"}
            ctx, comp, *_ = make_ctx(Path(d), settings=make_settings(vals))
            comp.next_rc = 17
            rc, out, _ = _run(["up", "mysql", "--json"], ctx)
            self.assertEqual(rc, 5)
            p = _load(out)
            self.assertFalse(p["ok"])
            err = _obj(p["error"])
            self.assertEqual(err["code"], "compose_exec_failed")
            self.assertEqual(err["status"], "failed")
            self.assertIsInstance(err["diagnosis"], list)
            steps = _arr(err["steps"])
            self.assertEqual(_obj(steps[0])["returncode"], 17)
            self.assertEqual(_obj(p["data"])["status"], "failed")

            # 超时 -> status=unknown，文案明确提示外部状态未知而非「未生效」
            comp.next_rc = 0
            comp.next_timed_out = True
            rc2, out2, _ = _run(["up", "mysql", "--json"], ctx)
            self.assertEqual(rc2, 5)
            err2 = _obj(_load(out2)["error"])
            self.assertEqual(err2["status"], "unknown")
            self.assertIn("外部状态未知", str(err2["message"]))

    def test_lock_error_exit6_and_spec_and_daemon_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = {"MYSQL_ROOT_PASSWORD": "StrongPass999abCdEf"}
            ctx, _comp, _pr, lock = make_ctx(Path(d), settings=make_settings(vals))
            lock.busy = True
            rc, out, _ = _run(["down", "--json"], ctx)
            self.assertEqual(rc, 6)
            self.assertEqual(_obj(_load(out)["error"])["code"], "project_locked")

            def raise_spec(_r: Path) -> AppContext:
                raise SpecSchemaError("vars.A.min_length: 期望 integer")

            rc3, out3, _ = _run(["ps", "--json"], factory=raise_spec)
            self.assertEqual(rc3, 3)
            self.assertEqual(_obj(_load(out3)["error"])["code"], "spec_schema_error")

            def raise_daemon(_r: Path) -> AppContext:
                raise DaemonError("无法连接 Docker daemon")

            rc4, out4, _ = _run(["ps", "--json"], factory=raise_daemon)
            self.assertEqual(rc4, 4)
            self.assertEqual(_obj(_load(out4)["error"])["code"], "daemon_unavailable")

    def test_doctor_fail_envelope_and_text_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, *_ = make_ctx(Path(d), settings=make_settings({}))
            rc, out, _ = _run(["doctor", "--json"], ctx)
            self.assertEqual(rc, 1)
            p = _load(out)
            self.assertFalse(p["ok"])
            self.assertEqual(_obj(p["error"])["code"], "doctor_failed")
            summary = _obj(_obj(p["data"])["summary"])
            fail_count = summary["fail"]
            assert isinstance(fail_count, int)
            self.assertGreaterEqual(fail_count, 1)
            self.assertIn("fixed_ports", _obj(p["data"]))

            rc_t, out_t, _ = _run(["doctor"], ctx)
            self.assertEqual(rc_t, 1)
            self.assertIn("[FAIL]", out_t)
            self.assertIn("体检结果", out_t)

    def test_exec_and_compose_passthrough_real_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, _pr, _lk = make_ctx(Path(d))
            comp.exec_rc = 42
            rc, _out, err = _run(["exec", "mysql", "--", "sh", "-c", "exit 42"], ctx)
            self.assertEqual(rc, 42)
            self.assertIn("提示", err)
            self.assertEqual(len(comp.exec_calls), 1)

            comp.passthrough_rc = 13
            rc_c, *_ = _run(["compose", "--", "config", "--invalid"], ctx)
            self.assertEqual(rc_c, 13)
            self.assertEqual(comp.passthrough_calls, [["config", "--invalid"]])

    def test_clean_yes_requirement_and_dry_run_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, *_ = make_ctx(Path(d))
            rc, out, _ = _run(["clean", "--json"], ctx)
            self.assertEqual(rc, 2)
            self.assertEqual(_obj(_load(out)["error"])["code"], "usage_error")
            self.assertEqual(comp.executed, [])

            rc2, out2, _ = _run(["clean", "--yes", "--json"], ctx)
            self.assertEqual(rc2, 0)
            self.assertTrue(_load(out2)["ok"])
            self.assertEqual(len(comp.executed), 1)

            rc3, *_ = _run(["clean", "--dry-run"], ctx)
            self.assertEqual(rc3, 0)
            self.assertEqual(len(comp.executed), 1)

    def test_clean_cancel_reports_error_and_keeps_json_contract(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, *_ = make_ctx(Path(d))
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(
                    ["clean", "--json"],
                    process_env={},
                    ctx_factory=lambda _r: ctx,
                    confirm_fn=lambda _prompt: "no",
                )
            self.assertEqual(rc, 1)
            payload = _load(out.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(_obj(payload["error"])["code"], "cancelled")
            self.assertEqual(comp.executed, [])

    def test_passthrough_commands_reject_global_json_flag(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, *_ = make_ctx(Path(d))
            for argv in (["--json", "compose", "--", "config"], ["--json", "logs", "mysql"]):
                with self.subTest(argv=argv):
                    rc, out, _ = _run(list(argv), ctx)
                    self.assertEqual(rc, 2)
                    payload = _load(out)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(_obj(payload["error"])["code"], "usage_error")
            self.assertEqual(comp.passthrough_calls, [])

    def test_secret_never_leaks_in_text_or_json_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            raw_secret = "TopSecretPlainValue99887766"
            vals: dict[str, str] = {"MYSQL_ROOT_PASSWORD": raw_secret}
            ctx, *_ = make_ctx(Path(d), settings=make_settings(vals))
            for argv in (["env"], ["env", "--json"], ["ps"], ["doctor", "--json"], ["doctor"]):
                _rc, out, err = _run(list(argv), ctx)
                self.assertNotIn(raw_secret, out + err, f"{argv} 泄露了密钥明文")

    def test_help_works_without_loading_context(self) -> None:
        def broken_factory(_r: Path) -> AppContext:
            raise AssertionError("help 不应构建上下文")

        rc, out, _ = _run(["help"], None, factory=broken_factory)
        self.assertEqual(rc, 0)
        self.assertIn("up", out)

        rc2, out2, _ = _run(["help", "--output", "json"], None, factory=broken_factory)
        self.assertEqual(rc2, 0)
        self.assertTrue(_load(out2)["ok"])


class StreamAndNewCommandCliTests(unittest.TestCase):
    def test_stream_jsonl_success_ndjson_lines_and_final_result_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = {"MYSQL_ROOT_PASSWORD": "StrongPass999abCdEf"}
            ctx, comp, *_ = make_ctx(Path(d), settings=make_settings(vals))
            comp.emit_output = "mysql healthy line"
            rc, out, err = _run(["up", "mysql", "--stream", "jsonl"], ctx)
            self.assertEqual(rc, 0, err)
            raw_lines = out.strip().splitlines()
            self.assertGreater(len(raw_lines), 2)
            parsed = [_load(line) for line in raw_lines]  # 每行独立合法 JSON（NDJSON）
            types = [p.get("type") for p in parsed]
            self.assertEqual(types[0], "step_started")
            self.assertIn("output_line", types)
            self.assertIn("step_finished", types)
            self.assertEqual(types[-1], "result")
            last = parsed[-1]
            self.assertTrue(last["ok"])
            self.assertEqual(last["command"], "up")
            self.assertEqual(set(last), {"type", "ok", "command", "data", "error"})

    def test_stream_jsonl_failure_and_timeout_still_ends_with_valid_result_line(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = {"MYSQL_ROOT_PASSWORD": "StrongPass999abCdEf"}
            ctx, comp, *_ = make_ctx(Path(d), settings=make_settings(vals))
            comp.next_rc = 19
            rc, out, _ = _run(["up", "mysql", "--stream", "jsonl"], ctx)
            self.assertEqual(rc, 5)
            lines = [_load(line) for line in out.strip().splitlines()]
            self.assertTrue(all(isinstance(p.get("type"), str) for p in lines[:-1]))
            last = lines[-1]
            self.assertEqual(last["type"], "result")
            self.assertFalse(last["ok"])
            self.assertEqual(_obj(last["error"])["status"], "failed")
            self.assertEqual(_obj(last["data"])["status"], "failed")

            comp.next_rc = 0
            comp.next_timed_out = True
            rc2, out2, _ = _run(["up", "mysql", "--stream", "jsonl"], ctx)
            self.assertEqual(rc2, 5)
            last2 = _load(out2.strip().splitlines()[-1])
            self.assertEqual(last2["type"], "result")
            self.assertEqual(_obj(last2["error"])["status"], "unknown")

    def test_text_mode_streams_progress_to_stderr_and_summary_to_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = {"MYSQL_ROOT_PASSWORD": "StrongPass999abCdEf"}
            ctx, comp, *_ = make_ctx(Path(d), settings=make_settings(vals))
            comp.emit_output = "live progress line"
            rc, out, err = _run(["up", "mysql"], ctx)
            self.assertEqual(rc, 0)
            self.assertIn("步骤 1/", err)
            self.assertIn("live progress line", err)
            self.assertIn("已启动", out)

    def test_rotate_secret_cli_dry_run_and_stream_rotation(self) -> None:
        from devinfra.domain.models import ContainerInfo

        with tempfile.TemporaryDirectory() as d:
            old_pw = "OldRotatablePw123456789"
            m_pw = {"MYSQL_ROOT_PASSWORD": old_pw}
            settings = make_settings(m_pw)
            cname = "test-proj-mysql-1"
            cs = [
                ContainerInfo(
                    service="mysql",
                    state="running",
                    status="Up (healthy)",
                    name=cname,
                    ports={3306: 3306},
                )
            ]
            from tests.helpers import make_model

            ctx, _comp, probe, _lk = make_ctx(
                Path(d), model=make_model(["mysql"]), settings=settings, containers=cs
            )
            probe.db_passwords = {cname: old_pw}

            rc, out, _ = _run(["rotate-secret", "mysql", "--dry-run", "--json"], ctx)
            self.assertEqual(rc, 0)
            data = _obj(_load(out)["data"])
            self.assertTrue(data["dry_run"])
            self.assertTrue(_arr(data["steps"]))
            self.assertIn(old_pw, ctx.env_store.read_text())

            rc2, out2, _ = _run(["rotate-secret", "mysql", "--stream", "jsonl"], ctx)
            self.assertEqual(rc2, 0)
            last = _load(out2.strip().splitlines()[-1])
            self.assertEqual(last["type"], "result")
            self.assertTrue(last["ok"])
            self.assertTrue(_arr(_obj(last["data"])["steps"]))
            text_after = ctx.env_store.read_text()
            self.assertNotIn(old_pw, text_after)

    def test_down_target_plan_two_steps_graceful_in_json_and_diff_three_dim_fields(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, *_ = make_ctx(Path(d), model=make_model(["mysql"]))
            rc, out, _ = _run(["down", "mysql", "--dry-run", "--json"], ctx)
            self.assertEqual(rc, 0)
            data = _obj(_load(out)["data"])
            plan = _obj(data["plan"])
            plan_steps = _arr(plan["steps"])
            self.assertEqual(len(plan_steps), 2)
            steps = _arr(_obj(data["report"])["steps"])
            argv0 = [str(x) for x in _arr(_obj(steps[0])["argv"])]
            argv1 = [str(x) for x in _arr(_obj(steps[1])["argv"])]
            self.assertIn("stop", argv0)
            self.assertIn("rm", argv1)
            self.assertNotIn("-s", argv0 + argv1)
            self.assertNotIn("-sf", argv1)

            rc2, out2, _ = _run(["diff", "--json"], ctx)
            self.assertEqual(rc2, 0)
            row = _obj(_arr(_load(out2)["data"])[0])
            for key in ("state", "config_state", "image_state", "health_state"):
                self.assertIn(key, row)


if __name__ == "__main__":
    unittest.main()
