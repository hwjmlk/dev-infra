"""App 用例层测试：生命周期锁内事务 + 预检、init 密钥保留/轮换、urls/ps、三维 diff、逃生口。"""

from __future__ import annotations

import base64
import stat
import tempfile
import unittest
from pathlib import Path

from devinfra.app import lifecycle, query, secrets
from devinfra.cli.render import plan_summary
from devinfra.domain.models import ContainerInfo
from devinfra.errors import (
    ComposeExecError,
    DevError,
    PreflightError,
    ProjectLockError,
    UsageError,
)
from tests.helpers import make_ctx, make_model, make_settings, repo_spec


def _strong_secret_values(service: str) -> dict[str, str]:
    sp = repo_spec()
    out: dict[str, str] = {}
    for sec in sp.required_secrets_for([service]):
        vspec = sp.vars[sec]
        if vspec.base64_min_bytes:
            import os

            out[sec] = base64.b64encode(os.urandom(48)).decode("ascii")
        else:
            out[sec] = f"Zk9{len(sec)}qQ7xR4mN2pL8vB6cXz{sum(ord(c) for c in sec) % 97}"
    out["BIND_ADDR"] = "127.0.0.1"
    return out


class InitSecretsTests(unittest.TestCase):
    def test_init_generates_0600_and_keeps_or_rotates_on_force(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, _pr, lock = make_ctx(Path(d))
            r1 = secrets.init_env(ctx)
            mode = stat.S_IMODE(ctx.env_store.dotenv_mode() or 0)
            self.assertEqual(mode, 0o600)
            self.assertEqual(len(r1.generated), r1.total_secrets)
            self.assertEqual(lock.calls[0], ("init", False))  # 排他锁内写 .env
            first_text = ctx.env_store.read_text()
            self.assertIn("MYSQL_ROOT_PASSWORD=", first_text)

            with self.assertRaises(DevError):
                secrets.init_env(ctx)
            with self.assertRaises(UsageError):
                secrets.init_env(ctx, rotate_secrets=True)

            old_line = next(
                line for line in first_text.splitlines() if line.startswith("MYSQL_ROOT_PASSWORD=")
            )
            ctx.env_store.write_env_atomic(first_text + "MYSQL_PORT=13306\n")
            r2 = secrets.init_env(ctx, force=True)
            t2 = ctx.env_store.read_text()
            self.assertIn("MYSQL_PORT=13306", t2)
            self.assertIn("MYSQL_ROOT_PASSWORD", r2.kept)
            self.assertIn(old_line, t2)
            self.assertGreaterEqual(r2.preserved_count, 1)

            r3 = secrets.init_env(ctx, force=True, rotate_secrets=True)
            self.assertIn("MYSQL_ROOT_PASSWORD", r3.rotated)
            self.assertNotIn(old_line, ctx.env_store.read_text())
            from devinfra.cli.render import render_init

            self.assertIn("仅重写了 .env 文件", render_init(r3))
            self.assertIn("rotate-secret", render_init(r3))

    def test_example_uses_derived_port_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, *_ = make_ctx(Path(d))
            secrets.write_example(ctx)
            txt = ctx.env_store.example_path.read_text()
            self.assertIn("#   MYSQL_PORT=3306", txt)
            self.assertIn("MYSQL_ROOT_PASSWORD=", txt)


class LifecycleTests(unittest.TestCase):
    def test_up_closure_preflight_lock_and_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = _strong_secret_values("mongodb") | {"BIND_ADDR": "127.0.0.1"}
            settings = make_settings(vals)
            containers = [
                ContainerInfo(
                    service="mongodb", state="running", status="Up (healthy)", ports={27017: 47017}
                )
            ]
            ctx, comp, _pr, lock = make_ctx(Path(d), settings=settings, containers=containers)
            res = lifecycle.up(ctx, ["mongo-express"])
            self.assertFalse(res.dry_run)
            self.assertEqual(res.services, ("mongodb", "mongo-express"))
            self.assertEqual(lock.calls, [("up", False)])
            self.assertTrue(
                all(depth > 0 for depth in comp.execute_lock_depths),
                "compose.execute 必须在排他锁内执行",
            )
            self.assertFalse(lock.held, "用例结束后锁必须释放")
            self.assertEqual(len(comp.executed), 1)
            uris = [e.address for e in res.endpoints if e.kind == "uri"]
            self.assertIn("mongodb://localhost:27017", uris)

            # 容器未被重建时，urls 展示容器实际绑定端口而非 .env 期望端口
            from devinfra.app import query as q

            assert comp.probe_ref is not None
            comp.probe_ref.items = [
                ContainerInfo(
                    service="mongodb", state="running", status="Up (healthy)", ports={27017: 47017}
                )
            ]
            urows = q.get_urls(ctx, ["mongodb"])
            self.assertIn("mongodb://localhost:47017", [r.address for r in urows])

    def test_up_preflight_failure_inside_lock_and_dry_run_shared_lock(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, _pr, lock = make_ctx(Path(d), settings=make_settings({}))
            with self.assertRaises(PreflightError) as cm:
                lifecycle.up(ctx, ["mongodb"])
            self.assertEqual(cm.exception.exit_code, 1)
            self.assertTrue(cm.exception.findings)
            self.assertEqual(comp.executed, [])
            self.assertEqual(lock.calls, [("up", False)])  # 预检在排他锁内完成
            self.assertFalse(lock.held)

            lock.calls.clear()
            with self.assertRaises(PreflightError):
                lifecycle.up(ctx, ["mongodb"], dry_run=True)
            self.assertEqual(comp.dry_runs, [])
            self.assertEqual(lock.calls, [("up", True)])  # dry-run 使用共享锁
            self.assertFalse(lock.held)

    def test_up_dry_run_argv_matches_plan_shared_lock(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = _strong_secret_values("mysql")
            ctx, comp, _pr, lock = make_ctx(Path(d), settings=make_settings(vals))
            res = lifecycle.up(ctx, ["mysql"], dry_run=True)
            self.assertTrue(res.dry_run)
            self.assertEqual(comp.executed, [])
            self.assertEqual(lock.calls, [("up", True)])
            expected_argv = [s.argv for s in res.plan.steps]
            self.assertEqual([s.argv for s in res.report.steps], expected_argv)
            self.assertIn("dry-run", plan_summary("up", res))

    def test_up_force_waives_port_and_compose_exec_error_has_report(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = _strong_secret_values("mysql")
            ctx, comp, pr, _lk = make_ctx(Path(d), settings=make_settings(vals))
            pr.listeners_map = {3306: ("mysqld", "123")}
            with self.assertRaises(PreflightError):
                lifecycle.up(ctx, ["mysql"])
            ok_res = lifecycle.up(ctx, ["mysql"], force=True)
            self.assertFalse(ok_res.dry_run)

            comp.next_rc = 1
            with self.assertRaises(ComposeExecError) as cm:
                lifecycle.up(ctx, ["mysql"], force=True)
            self.assertEqual(cm.exception.exit_code, 5)
            assert cm.exception.report is not None
            self.assertEqual(cm.exception.report.status, "failed")
            self.assertIn("compose boom", cm.exception.report.steps[0].stderr_tail)

    def test_up_lock_contention_and_unknown_target(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            vals = _strong_secret_values("mysql")
            ctx, _comp, _pr, lock = make_ctx(Path(d), settings=make_settings(vals))
            lock.busy = True
            with self.assertRaises(ProjectLockError) as cm:
                lifecycle.up(ctx, ["mysql"])
            self.assertEqual(cm.exception.exit_code, 6)
            lock.busy = False
            with self.assertRaises(UsageError) as cm2:
                lifecycle.up(ctx, ["does-not-exist"])
            self.assertEqual(cm2.exception.exit_code, 2)

    def test_teardown_reverse_deps_restart_single_summary_pull_clean(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            model = make_model(["mongodb", "mongo-express", "mysql", "kafka"])
            containers = [ContainerInfo(service="mongo-express", state="running", status="Up")]
            ctx, comp, _pr, _lk = make_ctx(Path(d), model=model, containers=containers)
            with self.assertRaises(UsageError):
                lifecycle.down(ctx, ["mongodb"])
            r_down = lifecycle.down(ctx, ["mongodb"], force=True)
            self.assertIn("已移除", plan_summary("down", r_down))
            # 目标 down 在计划中先 stop 再 rm（无强杀）
            self.assertEqual(len(comp.executed[-1].steps), 2)

            r_re = lifecycle.restart(ctx, ["mysql"])
            txt = plan_summary("restart", r_re)
            self.assertEqual(txt.count("已重启"), 1, f"restart 文案不应重复打印：{txt}")

            r_pull = lifecycle.pull(ctx, [])
            self.assertEqual(len(r_pull.services), len(model.services))

            r_clean_dry = lifecycle.clean(ctx, dry_run=True)
            self.assertTrue(r_clean_dry.dry_run)
            before = len(comp.executed)
            _ = lifecycle.clean(ctx)
            self.assertEqual(len(comp.executed), before + 1)

    def test_restart_recreate_runs_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, _pr, _lk = make_ctx(Path(d), settings=make_settings({}))
            with self.assertRaises(PreflightError):
                lifecycle.restart(ctx, ["mysql"], recreate=True)
            self.assertEqual(comp.executed, [])


class QueryAndPassthroughTests(unittest.TestCase):
    def test_ps_sync_flag_and_env_masking_and_diff(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            m = make_model(["mysql"])
            secret_pw = "VeryPrivatePassw0rd-987"
            settings = make_settings({"MYSQL_ROOT_PASSWORD": secret_pw})
            c1 = ContainerInfo(
                service="mysql",
                state="running",
                status="Up (healthy)",
                ports={3306: 43306},
                config_hash="abc",
                image_id="img-1",
            )
            ctx, comp, pr, _lk = make_ctx(Path(d), model=m, settings=settings, containers=[c1])
            pr.image_map = {"mysql:8.4.13": "img-1"}
            comp.hashes = {"mysql": "abc"}
            rows = query.get_ps(ctx)
            self.assertTrue(rows[0].config_synced)
            comp.hashes = {"mysql": "def"}
            rows2 = query.get_ps(ctx)
            self.assertFalse(rows2[0].config_synced)

            env_rows = query.get_env_vars(ctx)
            mysql_pw_row = next(r for r in env_rows if r.name == "MYSQL_ROOT_PASSWORD")
            self.assertEqual(mysql_pw_row.current, "********")
            self.assertNotIn(secret_pw, str(env_rows))

            diff = query.get_diff(ctx)
            self.assertEqual(len(diff), 1)
            self.assertEqual(diff[0].image_state, "in_sync")

    def test_urls_unknown_target_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, *_ = make_ctx(Path(d))
            with self.assertRaises(UsageError):
                query.get_urls(ctx, ["nope"])

    def test_exec_logs_passthrough_return_real_codes(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, _pr, _lk = make_ctx(Path(d))
            comp.exec_rc = 42
            r = lifecycle.exec_service(ctx, "mysql", ["--", "sh", "-c", "exit 42"], tty=False)
            self.assertEqual(r, 42)
            self.assertEqual(len(comp.exec_calls), 1)
            with self.assertRaises(UsageError):
                lifecycle.exec_service(ctx, "ghost-svc", ["true"], tty=False)

            with self.assertRaises(UsageError):
                lifecycle.logs(ctx, "mysql", follow=False, tail=-1)
            self.assertEqual(lifecycle.logs(ctx, "mysql", follow=True, tail=50), 0)
            comp.passthrough_rc = 3
            self.assertEqual(lifecycle.passthrough_compose(ctx, ["--", "ps"]), 3)
            self.assertEqual(comp.passthrough_calls, [["ps"]])


if __name__ == "__main__":
    unittest.main()
