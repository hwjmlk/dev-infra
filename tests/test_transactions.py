"""事务与增强特性测试：锁内事务/前置守卫、观测 Result/四态脱敏诊断、端口联动、凭据一致性与在线轮换。"""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from devinfra.adapters.env_store import FileEnvStore
from devinfra.app import lifecycle, rotation, secrets
from devinfra.app.context import AppContext
from devinfra.app.doctor import run_doctor_outcome
from devinfra.app.observation import collect_observation, files_fingerprint
from devinfra.app.port_links import compute_port_fixes
from devinfra.domain.dotenv import EnvDocument
from devinfra.domain.models import ComposeModel, ContainerInfo, PortBinding, ServiceModel
from devinfra.domain.observation import Slice
from devinfra.domain.policy import PolicyMode, PolicyRequest, evaluate_policy
from devinfra.errors import ComposeExecError, DevError, PreflightError
from tests.helpers import (
    FakeCompose,
    FakeLock,
    FakeProbe,
    make_ctx,
    make_model,
    make_settings,
    repo_spec,
)


def _strong_for(service: str) -> dict[str, str]:
    sp = repo_spec()
    out: dict[str, str] = {}
    for sec in sp.required_secrets_for([service]):
        vspec = sp.vars[sec]
        if vspec.base64_min_bytes:
            out[sec] = base64.b64encode(os.urandom(48)).decode("ascii")
        else:
            out[sec] = f"Zk9{len(sec)}qQ7xR4mN2pL8vB6cXz{sum(ord(c) for c in sec) % 97}"
    out["BIND_ADDR"] = "127.0.0.1"
    return out


class ObservationCollectionTests(unittest.TestCase):
    def test_model_and_containers_collected_together(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, *_ = make_ctx(Path(d), settings=make_settings(_strong_for("mysql")))
            obs = collect_observation(ctx, slices=frozenset({Slice.MODEL, Slice.CONTAINERS}))
            self.assertTrue(obs.model.ok, obs.model.error)
            self.assertTrue(obs.containers.ok, obs.containers.error)

    def test_containers_error_is_explicit_result_not_swallowed_empty_list(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, probe, _lk = make_ctx(Path(d), settings=make_settings())
            probe.containers_error = "docker ps failed: daemon unreachable"
            obs = collect_observation(ctx, slices=frozenset({Slice.CONTAINERS, Slice.MODEL}))
            self.assertFalse(obs.containers.ok)
            self.assertIn("daemon unreachable", obs.containers.error)
            with self.assertRaises(ValueError):
                _ = obs.containers.value
            self.assertTrue(obs.model.ok)

            req = PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",))
            obs2 = collect_observation(ctx, req)
            codes = [f.code for f in evaluate_policy(obs2, req)]
            self.assertNotIn("port.ok", codes)
            self.assertNotIn("port.external_busy", codes)

    def test_credential_probe_failure_degrades_to_empty_checks(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, *_ = make_ctx(Path(d), settings=make_settings(_strong_for("mysql")))
            with patch(
                "devinfra.app.observation._probe_credentials", side_effect=OSError("probe crashed")
            ):
                obs = collect_observation(ctx, slices=frozenset({Slice.CREDENTIALS}))
            self.assertEqual(obs.credential_checks, {})

    def test_files_fingerprint_tracks_env_and_compose_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ctx, *_ = make_ctx(root, settings=make_settings({"MYSQL_PORT": "43306"}))
            fp1 = files_fingerprint(root, ctx.env_store)
            ctx.env_store.write_env_atomic(ctx.env_store.read_text() + "\n# appended\n")
            fp2 = files_fingerprint(root, ctx.env_store)
            self.assertNotEqual(fp1, fp2)
            (root / "compose.yaml").write_text("name: demo\nservices: {}\n", encoding="utf-8")
            self.assertNotEqual(fp2, files_fingerprint(root, ctx.env_store))


class PreconditionGuardTests(unittest.TestCase):
    def test_env_digest_mismatch_blocks_execution_inside_lock(self) -> None:
        class TamperingEnvStore(FileEnvStore):
            def __init__(self, root: Path) -> None:
                super().__init__(root)
                self.reads: int = 0

            def read_text(self) -> str:
                self.reads += 1
                if self.reads == 2:
                    with self.dotenv_path.open("a", encoding="utf-8") as fh:
                        fh.write("\n# external edit after preflight\n")
                return super().read_text()

        with tempfile.TemporaryDirectory() as d:
            ctx, comp, _pr, _lk = make_ctx(Path(d), settings=make_settings(_strong_for("mysql")))
            ctx.env_store = TamperingEnvStore(Path(d))
            with self.assertRaises(PreflightError) as cm:
                lifecycle.up(ctx, ["mysql"])
            codes = [f.code for f in cm.exception.findings]
            self.assertIn("precondition.changed", codes)
            self.assertEqual(comp.executed, [])
            self.assertFalse(comp.dry_runs)

    def test_target_port_occupied_between_observation_and_guard(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, probe, _lk = make_ctx(Path(d), settings=make_settings(_strong_for("mysql")))
            # lsof listeners 里没有 3306，preflight 常规检查通过；但前置守卫 socket 探测时发现被占
            probe.race_ports.add(3306)
            probe.race_free_calls = 0
            with self.assertRaises(PreflightError) as cm:
                lifecycle.up(ctx, ["mysql"])
            codes = [f.code for f in cm.exception.findings]
            self.assertIn("precondition.changed", codes)
            self.assertEqual(comp.executed, [])

    def test_lock_is_exclusive_for_real_change_and_shared_for_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, _probe, lock = make_ctx(
                Path(d), settings=make_settings(_strong_for("mysql"))
            )
            lifecycle.up(ctx, ["mysql"], dry_run=True)
            self.assertIn(("up", True), lock.calls)
            lock.calls.clear()
            lifecycle.up(ctx, ["mysql"])
            self.assertEqual(lock.calls, [("up", False)])


class ExecutionStateAndDiagnosisTests(unittest.TestCase):
    def test_multi_step_failure_is_partially_applied(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, _pr, _lk = make_ctx(Path(d), settings=make_settings(_strong_for("mysql")))
            comp.next_rc = 2
            comp.fail_at_index = 1  # 第一步 stop 成功，第二步 rm 失败
            with self.assertRaises(ComposeExecError) as cm:
                lifecycle.down(ctx, ["mysql"], force=True)
            rep = cm.exception.report
            assert rep is not None
            self.assertEqual(rep.status, "partially_applied")
            self.assertEqual([s.status for s in rep.steps], ["succeeded", "failed"])

    def test_timeout_is_unknown_and_message_warns_to_verify(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, _pr, _lk = make_ctx(Path(d), settings=make_settings(_strong_for("mysql")))
            comp.next_timed_out = True
            with self.assertRaises(ComposeExecError) as cm:
                lifecycle.up(ctx, ["mysql"])
            rep = cm.exception.report
            assert rep is not None
            self.assertEqual(rep.status, "unknown")
            self.assertFalse(rep.ok)
            self.assertIn("外部状态未知", str(cm.exception))
            self.assertIn("./dev diff", str(cm.exception))

    def test_postcondition_unhealthy_diagnosis_redacts_secret_logs(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            raw_pw = secrets.generate_secret_for(repo_spec().vars["MYSQL_ROOT_PASSWORD"])
            vals = _strong_for("mysql") | {"MYSQL_ROOT_PASSWORD": raw_pw}
            ctx, comp, probe, _lk = make_ctx(Path(d), settings=make_settings(vals))
            comp.post_unhealthy = True
            probe.logs_default = f"Access denied: tried password={raw_pw} connection failed"
            with self.assertRaises(ComposeExecError) as cm:
                lifecycle.up(ctx, ["mysql"])
            rep = cm.exception.report
            assert rep is not None
            self.assertEqual(rep.status, "failed")
            self.assertTrue(rep.diagnosis)
            self.assertIn("unhealthy", rep.diagnosis[0].issue)
            self.assertNotIn(raw_pw, rep.diagnosis[0].log_tail)
            self.assertIn("********", rep.diagnosis[0].log_tail)
            self.assertTrue(probe.recent_logs_calls)


class PortLinkTests(unittest.TestCase):
    def _nacos_ctx(self, d: str) -> tuple[AppContext, FakeCompose, FakeProbe, FakeLock]:
        m = make_model(["nacos"])
        svc = m.services["nacos"]
        svc2 = ServiceModel(
            name="nacos",
            image=svc.image,
            memory=svc.memory,
            profiles=svc.profiles,
            ports=(
                PortBinding(container_port=8848, host_port=14384),
                PortBinding(container_port=9848, host_port=9999),
            ),
        )
        model = ComposeModel(
            project=m.project,
            services={"nacos": svc2},
            port_vars=tuple(p for p in m.port_vars if p.service == "nacos"),
            referenced_vars=m.referenced_vars,
        )
        vals = _strong_for("nacos") | {"NACOS_PORT": "14384", "NACOS_GRPC_PORT": "9999"}
        settings = make_settings(vals, frozenset({"NACOS_PORT", "NACOS_GRPC_PORT"}))
        return make_ctx(Path(d), model=model, settings=settings)

    def test_env_document_preserves_comments_order_and_merges_duplicates(self) -> None:
        raw = (
            "# header comment\nNACOS_PORT=14384\nOTHER_KEY=keepme\n"
            "OTHER_KEY=dup\nexport THIRD=3 # tail comment\n"
        )
        doc = EnvDocument.parse(raw)
        doc.set("NACOS_GRPC_PORT", "15384")
        doc.set("OTHER_KEY", "new")
        out = doc.render()
        self.assertIn("# header comment", out)
        self.assertIn("NACOS_PORT=14384", out)
        self.assertIn("OTHER_KEY=new", out)
        self.assertNotIn("OTHER_KEY=keepme", out)
        self.assertNotIn("OTHER_KEY=dup", out)
        self.assertIn("export THIRD=3 # tail comment", out)
        self.assertIn("NACOS_GRPC_PORT=15384", out)
        self.assertEqual(doc.raw_values()["OTHER_KEY"], "new")
        self.assertEqual(doc.raw_values()["THIRD"], "3")
        self.assertLess(out.index("NACOS_PORT="), out.index("OTHER_KEY="))

    def test_compute_fixes_and_doctor_fix_ports_and_up_auto_fix(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, _pr, lock = self._nacos_ctx(d)
            fixes = compute_port_fixes(ctx.compose.model(), ctx.spec)
            self.assertEqual(len(fixes), 1)
            self.assertEqual((fixes[0].var, fixes[0].expected), ("NACOS_GRPC_PORT", 15384))

            # 默认 doctor 只读，不写 .env
            before_text = ctx.env_store.read_text()
            _ = run_doctor_outcome(ctx)
            self.assertEqual(ctx.env_store.read_text(), before_text)

            # doctor --fix-ports 写回且保序/保留其它键，锁命令正确
            outcome = run_doctor_outcome(ctx, fix_ports=True)
            self.assertEqual(len(outcome.fixed_ports), 1)
            text = ctx.env_store.read_text()
            self.assertIn("NACOS_GRPC_PORT=15384", text)
            self.assertIn("NACOS_PORT=14384", text)
            self.assertIn(("doctor", True), lock.calls)
            self.assertIn(("doctor --fix-ports", False), lock.calls)

            # 还原冲突后 up --auto-fix-ports 也自动写回
            ctx.env_store.write_env_atomic(before_text)
            ctx.compose.invalidate_cache()
            lock.calls.clear()
            res = lifecycle.up(ctx, ["nacos"], auto_fix_ports=True)
            self.assertEqual(res.auto_fixed_ports, ("NACOS_GRPC_PORT",))
            self.assertIn("NACOS_GRPC_PORT=15384", ctx.env_store.read_text())
            self.assertIn(("up", False), lock.calls)


class CredentialAndRotationTests(unittest.TestCase):
    OLD_PW: ClassVar[str] = "InitMySqlRootPw123456789"

    def _mysql_running_ctx(
        self,
        d: str,
        env_pw: str | None = None,
    ) -> tuple[AppContext, FakeCompose, FakeProbe, FakeLock, str]:
        m = make_model(["mysql"])
        pw = env_pw or self.OLD_PW
        settings = make_settings({"MYSQL_ROOT_PASSWORD": pw})
        cname = f"{m.project}-mysql-1"
        containers = [
            ContainerInfo(
                service="mysql",
                state="running",
                status="Up (healthy)",
                name=cname,
                ports={3306: 3306},
            )
        ]
        ctx, comp, probe, lock = make_ctx(
            Path(d), model=m, settings=settings, containers=containers
        )
        probe.db_passwords = {cname: self.OLD_PW}
        return ctx, comp, probe, lock, cname

    def test_doctor_detects_credential_match_and_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, _probe, _lk, _cn = self._mysql_running_ctx(d)
            fs1 = run_doctor_outcome(ctx).findings
            codes1 = [f.code for f in fs1]
            self.assertIn("credential.ok", codes1)
            self.assertNotIn("credential.mismatch", codes1)

            # 人为把 .env 改成错误密码，库内实际密码未变
            ctx.env_store.write_env_atomic(f"MYSQL_ROOT_PASSWORD={self.OLD_PW}-typo\n")
            comp.invalidate_cache()
            fs2 = run_doctor_outcome(ctx).findings
            cm = [f for f in fs2 if f.code == "credential.mismatch"]
            self.assertEqual(len(cm), 1)
            self.assertFalse(cm[0].blocking)

    def test_rotate_secret_happy_path_and_sync_doctor_ok(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, probe, lock, cname = self._mysql_running_ctx(d)
            res = rotation.rotate_secret(ctx, "mysql")
            self.assertFalse(res.dry_run)
            self.assertEqual(len(res.steps), 4)
            text = ctx.env_store.read_text()
            self.assertNotIn(self.OLD_PW, text)
            self.assertIn(res.var, text)
            new_pw = probe.db_passwords[cname]
            self.assertNotEqual(new_pw, self.OLD_PW)
            self.assertIs(probe.mysql_auth_ok(cname, new_pw), True)
            self.assertIs(probe.mysql_auth_ok(cname, self.OLD_PW), False)

            # 密码绝不进 mysql argv；经 env MYSQL_PWD 与 stdin SQL 传递
            alter_call = probe.exec_calls[0]
            self.assertNotIn(self.OLD_PW, " ".join(alter_call[1]))
            self.assertNotIn(new_pw, " ".join(alter_call[1]))
            self.assertEqual(alter_call[2].get("MYSQL_PWD"), self.OLD_PW)
            self.assertIn("ALTER USER", alter_call[3])
            self.assertTrue(all(depth > 0 for depth in comp.execute_lock_depths))
            self.assertIn(("rotate-secret mysql", False), lock.calls)

            # doctor 凭据一致性探测随之恢复 OK
            fs_after = run_doctor_outcome(ctx).findings
            self.assertIn("credential.ok", [f.code for f in fs_after])
            self.assertNotIn("credential.mismatch", [f.code for f in fs_after])

    def test_rotate_secret_recovers_when_dotenv_out_of_sync_with_old_password_arg(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, probe, _lk, cname = self._mysql_running_ctx(
                d, env_pw="WrongDotenvPw9999999"
            )
            probe.db_passwords[cname] = self.OLD_PW
            new_pw = "FreshAlignedPw98765432"
            res = rotation.rotate_secret(
                ctx, "mysql", old_password=self.OLD_PW, new_password=new_pw
            )
            self.assertFalse(res.dry_run)
            self.assertIn(new_pw, ctx.env_store.read_text())
            self.assertIs(probe.mysql_auth_ok(cname, new_pw), True)

    def test_rotate_secret_refuses_process_env_override_of_secret_var(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, probe, _lk, cname = self._mysql_running_ctx(d)
            ctx.process_env["MYSQL_ROOT_PASSWORD"] = self.OLD_PW
            before = ctx.env_store.read_text()
            with self.assertRaises(DevError) as cm:
                rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(cm.exception.code, "env_var_overridden")
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], self.OLD_PW)

    def test_rotate_secret_dry_run_is_shared_lock_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, probe, lock, cname = self._mysql_running_ctx(d)
            before = ctx.env_store.read_text()
            res = rotation.rotate_secret(ctx, "mysql", dry_run=True)
            self.assertTrue(res.dry_run)
            self.assertTrue(res.steps)
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], self.OLD_PW)
            self.assertEqual(lock.calls, [("rotate-secret mysql", True)])

    def test_rotate_secret_auth_and_sql_failures_do_not_touch_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, probe, _lk, cname = self._mysql_running_ctx(d)
            before = ctx.env_store.read_text()
            with self.assertRaises(DevError) as cm1:
                rotation.rotate_secret(ctx, "mysql", old_password="WrongProvidedOldPw123")
            self.assertEqual(cm1.exception.code, "rotation_auth_failed")
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.exec_calls, [])

            probe.sql_rc = 5
            with self.assertRaises(DevError) as cm2:
                rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(cm2.exception.code, "rotation_sql_failed")
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], self.OLD_PW)

    def test_rotate_secret_plan_build_failure_happens_before_sql_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, probe, _lk, cname = self._mysql_running_ctx(d)
            before = ctx.env_store.read_text()
            with patch.object(rotation, "build_up_plan", side_effect=ValueError("boom")):
                with self.assertRaises(ValueError):
                    rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], self.OLD_PW)
            self.assertEqual(probe.exec_calls, [])
            self.assertEqual(comp.executed, [])

    def test_rotate_secret_recreate_failure_rolls_back_env_and_db_password(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, probe, _lk, cname = self._mysql_running_ctx(d)
            before = ctx.env_store.read_text()
            comp.next_rc = 1
            comp.fail_once = True  # 第一次重建失败，回滚时的重建成功
            with self.assertRaises(DevError) as cm:
                rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(cm.exception.code, "rotation_rolled_back")
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], self.OLD_PW)
            self.assertIs(probe.mysql_auth_ok(cname, self.OLD_PW), True)
            self.assertGreaterEqual(len(comp.executed), 2)  # 原重建 + 回滚重建
            self.assertTrue(
                all(step.action.startswith("up") for p in comp.executed for step in p.steps)
            )

    def test_rotate_secret_rollback_sql_failure_reports_partially_rolled_back(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, probe, _lk, cname = self._mysql_running_ctx(d)
            before = ctx.env_store.read_text()
            probe.sql_rc_sequence = [0, 5]  # 首次改密成功，回滚改密 SQL 失败
            comp.next_rc = 1
            comp.fail_once = True
            with self.assertRaises(DevError) as cm:
                rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(cm.exception.code, "rotation_partially_rolled_back")
            self.assertEqual(cm.exception.exit_code, 5)
            msg = str(cm.exception)
            self.assertIn("未回滚", msg)
            self.assertIn("库内密码改回原密码", msg)
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertNotEqual(probe.db_passwords[cname], self.OLD_PW)
            self.assertGreaterEqual(len(comp.executed), 2)

    def test_rotate_secret_rollback_rebuild_failure_reports_partially_rolled_back(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, probe, _lk, cname = self._mysql_running_ctx(d)
            before = ctx.env_store.read_text()
            comp.next_rc = 1
            comp.fail_once = False  # 原重建与回滚重建均失败
            with self.assertRaises(DevError) as cm:
                rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(cm.exception.code, "rotation_partially_rolled_back")
            self.assertIn("回滚重建并验证容器健康", str(cm.exception))
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], self.OLD_PW)
            self.assertGreaterEqual(len(comp.executed), 2)

    def test_rotate_secret_rollback_health_failure_reports_partially_rolled_back(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, _comp, probe, _lk, cname = self._mysql_running_ctx(d)
            before = ctx.env_store.read_text()
            _comp.post_unhealthy = True
            with self.assertRaises(DevError) as cm:
                rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(cm.exception.code, "rotation_partially_rolled_back")
            self.assertIn("unhealthy", str(cm.exception))
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], self.OLD_PW)

    def test_rotate_secret_timeout_unknown_reports_external_state_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ctx, comp, probe, _lk, cname = self._mysql_running_ctx(d)
            before = ctx.env_store.read_text()
            comp.next_timed_out = True
            comp.fail_once = True  # 原重建超时，回滚重建成功
            with self.assertRaises(DevError) as cm:
                rotation.rotate_secret(ctx, "mysql")
            self.assertEqual(cm.exception.code, "rotation_rolled_back")
            self.assertIn("外部状态未知", str(cm.exception))
            self.assertEqual(ctx.env_store.read_text(), before)
            self.assertEqual(probe.db_passwords[cname], self.OLD_PW)


if __name__ == "__main__":
    unittest.main()
