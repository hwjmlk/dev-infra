"""Domain 纯核心测试：values / specs / models 停机时间 / selection / planner / 三维 diff。"""

from __future__ import annotations

import dataclasses
import unittest
from pathlib import Path

from devinfra.domain.diff import compute_diff
from devinfra.domain.models import (
    ComposeModel,
    ContainerInfo,
    PortBinding,
    ServiceModel,
    build_compose_model,
    derive_port_vars,
)
from devinfra.domain.planner import (
    ExecutionPlan,
    build_clean_plan,
    build_restart_plan,
    build_teardown_plan,
    build_up_plan,
    grace_for,
)
from devinfra.domain.selection import (
    dependency_closure,
    expand_targets,
    profiles_for,
    reverse_dependents,
)
from devinfra.domain.specs import PortOffsetSpec, parse_spec
from devinfra.domain.values import Secret
from devinfra.errors import SpecSchemaError
from tests.helpers import make_model


class SecretAndPortValueTests(unittest.TestCase):
    def test_secret_repr_str_never_leak_plaintext(self) -> None:
        raw = "SuperPrivatePassw0rd-XYZ"
        s = Secret(raw)
        self.assertEqual(s.expose(), raw)
        self.assertNotIn(raw, repr(s))
        self.assertNotIn(raw, str(s))
        self.assertEqual(str(s), "********")
        self.assertTrue(s)
        self.assertEqual(s, Secret(raw))
        self.assertFalse(Secret(""))


class StrictSpecTests(unittest.TestCase):
    def test_min_length_wrong_type_raises_with_path(self) -> None:
        with self.assertRaises(SpecSchemaError) as cm:
            parse_spec({"vars": {"FOO": {"kind": "secret", "min_length": "16"}}})
        self.assertIn("vars.FOO.min_length", str(cm.exception))
        self.assertEqual(cm.exception.exit_code, 3)

    def test_port_duplicate_fields_rejected_as_unknown_keys(self) -> None:
        with self.assertRaises(SpecSchemaError) as cm:
            parse_spec({"vars": {"MYSQL_PORT": {"kind": "port", "service": "mysql"}}})
        self.assertIn("vars.MYSQL_PORT", str(cm.exception))
        self.assertIn("service", str(cm.exception))

    def test_unknown_top_key_and_bad_kind(self) -> None:
        bad_specs: list[dict[str, object]] = [
            {"bogus_table": {}},
            {"vars": {"A": {"kind": "weird"}}},
            {"vars": {"A": {"kind": "secret", "generator": "md5"}}},
            {"vars": {"A": {"kind": "secret", "min_length": 0}}},
        ]
        for data in bad_specs:
            with self.subTest(data=data):
                with self.assertRaises(SpecSchemaError):
                    parse_spec(data)

    def test_port_offset_is_target_minus_base(self) -> None:
        self.assertEqual(PortOffsetSpec(base=8848, target=9848).offset, 1000)
        sp = parse_spec(
            {
                "services": {
                    "nacos": {
                        "port_offsets": [{"base": 8848, "target": 9848}],
                    }
                }
            }
        )
        self.assertEqual(sp.services["nacos"].port_offsets[0].offset, 1000)

    def test_port_offset_rejects_non_positive_or_out_of_range(self) -> None:
        bad_offsets: list[dict[str, object]] = [
            {"base": 9848, "target": 8848},
            {"base": 8848, "target": 8848},
            {"base": 0, "target": 1000},
            {"base": 60000, "target": 70000},
        ]
        for off in bad_offsets:
            with self.subTest(off=off):
                with self.assertRaises(SpecSchemaError) as cm:
                    parse_spec({"services": {"nacos": {"port_offsets": [off]}}})
                self.assertIn("port_offsets[0]", str(cm.exception))


class PortVarDerivationTests(unittest.TestCase):
    def test_port_var_regex_survives_colon_in_default_host(self) -> None:
        raw_services = {
            "mysql": {"ports": ["${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306"]},
            "ipv6": {"ports": ["${BIND_ADDR:-127.0.0.1}:${PORT:-8080}:80/tcp"]},
        }
        pvs = derive_port_vars(raw_services)
        by_var = {p.var: p for p in pvs}
        self.assertIn("MYSQL_PORT", by_var)
        self.assertEqual(by_var["MYSQL_PORT"].container_port, 3306)
        self.assertEqual(by_var["MYSQL_PORT"].default_port, 3306)
        self.assertEqual(by_var["MYSQL_PORT"].service, "mysql")
        self.assertEqual(by_var["PORT"].default_port, 8080)

    def test_build_compose_model_collects_refs_ports_and_stop_grace(self) -> None:
        interp = {
            "name": "demo",
            "services": {
                "web": {
                    "image": "nginx:1.30.9",
                    "mem_limit": 268435456,
                    "stop_grace_period": 45000000000,  # Compose JSON 纳秒整数
                    "ports": [{"target": 80, "published": 8088, "host_ip": "127.0.0.1"}],
                    "depends_on": {"db": {"condition": "service_healthy", "required": False}},
                    "healthcheck": {"test": ["CMD"]},
                    "logging": {"driver": "json-file"},
                },
                "api": {"image": "busybox:1", "stop_grace_period": "1m"},
                "defaulted": {"image": "busybox:1"},
            },
        }
        raw = {"services": {"web": {"ports": ["${BIND_ADDR:-127.0.0.1}:${WEB_PORT:-8088}:80"]}}}
        m = build_compose_model(interp, raw)
        self.assertEqual(m.project, "demo")
        self.assertEqual(m.services["web"].ports[0].host_port, 8088)
        self.assertEqual(m.services["web"].depends, ())
        self.assertEqual(m.services["web"].stop_grace_period, 45)
        self.assertEqual(m.services["api"].stop_grace_period, 60)
        self.assertEqual(m.services["defaulted"].stop_grace_period, 20)

        m2 = build_compose_model(
            {
                "services": {
                    "ms": {"image": "busybox:1", "stop_grace_period": "500ms"},
                    "hours": {"image": "busybox:1", "stop_grace_period": "2h"},
                }
            }
        )
        self.assertEqual(m2.services["ms"].stop_grace_period, 1)
        self.assertEqual(m2.services["hours"].stop_grace_period, 7200)
        self.assertEqual(m.port_vars[0].var, "WEB_PORT")


class SelectionTests(unittest.TestCase):
    def test_expand_closure_profiles_and_cycle(self) -> None:
        m = make_model(["mysql", "redis", "mongodb", "mongo-express"])
        self.assertEqual(set(expand_targets(m, ["db"])), {"mongodb", "mongo-express"})
        self.assertEqual(dependency_closure(m, ["mongo-express"]), ["mongodb", "mongo-express"])
        self.assertEqual(profiles_for(m, ["mongo-express"]), ["db"])
        with self.assertRaises(ValueError):
            expand_targets(m, ["no-such-target"])
        svc_a = ServiceModel(name="mysql", image="m", memory=1, depends=("redis",))
        svc_b = ServiceModel(name="redis", image="r", memory=1, depends=("mysql",))
        cyclic2 = ComposeModel(project="t", services={"mysql": svc_a, "redis": svc_b})
        with self.assertRaises(ValueError):
            dependency_closure(cyclic2, ["mysql"])
        self.assertEqual(reverse_dependents(m, ["mongodb"], ["mongo-express"]), ["mongo-express"])


class PlannerAlgebraTests(unittest.TestCase):
    def test_up_plan_closure_profiles_no_deps_and_argv(self) -> None:
        m = make_model(["mysql", "redis", "mongodb", "mongo-express"])
        root = Path("/tmp/x")
        plan = build_up_plan(root, m, ["mongo-express"], 120)
        step = plan.steps[0]
        self.assertEqual(plan.services, ("mongodb", "mongo-express"))
        self.assertEqual(plan.profiles, ("db",))
        self.assertTrue(plan.postcheck)
        self.assertEqual(step.services, ("mongodb", "mongo-express"))
        self.assertEqual(step.timeout, 300.0)
        self.assertIn("--profile", step.argv)
        self.assertIn("--wait", step.argv)
        self.assertIn("--no-deps", step.argv)
        self.assertIn(str(root / "compose.yaml"), step.argv)

    def test_target_down_stops_gracefully_then_removes_never_rm_s(self) -> None:
        m = make_model(["mongodb", "mongo-express", "mysql"])
        m = dataclasses.replace(
            m,
            services={
                **m.services,
                "mysql": dataclasses.replace(m.services["mysql"], stop_grace_period=45),
            },
        )
        self.assertEqual(grace_for(m, ["mysql"]), 45)
        ok_plan = build_teardown_plan(Path("/x"), m, ["mysql"], [], True, "down")
        self.assertEqual(len(ok_plan.steps), 2)
        self.assertEqual(ok_plan.services, ("mysql",))
        self.assertEqual(ok_plan.steps[0].action, "stop -t 45")
        self.assertEqual(ok_plan.steps[0].timeout, 105.0)
        self.assertIn("stop", ok_plan.steps[0].argv)
        self.assertIn("-t", ok_plan.steps[0].argv)
        self.assertIn("45", ok_plan.steps[0].argv)
        self.assertIn("rm", ok_plan.steps[1].argv)
        self.assertIn("-f", ok_plan.steps[1].argv)
        for step in ok_plan.steps:
            self.assertNotIn("-s", step.argv)
            self.assertNotIn("-sf", step.argv)
        # 依赖保护在 stop 之前拦截
        with self.assertRaises(ValueError):
            build_teardown_plan(
                Path("/x"),
                make_model(["mongodb", "mongo-express"]),
                ["mongodb"],
                ["mongo-express"],
                False,
                "down",
            )
        whole = build_teardown_plan(Path("/x"), m, [], ["mysql"], False, "down")
        self.assertEqual(whole.steps[0].action, "down")
        self.assertIn("--remove-orphans", whole.steps[0].argv)

    def test_restart_recreate_matches_up_closure_and_clean_argv(self) -> None:
        m = make_model(["mysql", "kafka-ui", "kafka"])
        root = Path("/p")
        r1 = build_restart_plan(root, m, ["kafka-ui"], False, 300)
        self.assertEqual(r1.steps[0].action, "restart")
        r2 = build_restart_plan(root, m, ["kafka-ui"], True, 300)
        u2 = build_up_plan(root, m, ["kafka-ui"], 300, recreate=True)
        self.assertEqual(r2.steps, u2.steps)
        self.assertIn("--force-recreate", r2.steps[0].argv)
        self.assertIn("--no-deps", r2.steps[0].argv)
        with self.assertRaises(ValueError):
            build_restart_plan(root, m, ["mysql"], False, 0)
        c = build_clean_plan(root)
        self.assertIn("-v", c.steps[0].argv)
        self.assertEqual(
            r1.steps[0].argv, build_restart_plan(root, m, ["kafka-ui"], False, 300).steps[0].argv
        )
        _ = ExecutionPlan


class ThreeDimDiffTests(unittest.TestCase):
    def _model(self) -> ComposeModel:
        return ComposeModel(
            project="p",
            services={
                "mysql": ServiceModel(
                    name="mysql",
                    image="mysql:8.4.13",
                    memory=1,
                    ports=(PortBinding(container_port=3306, host_port=3306),),
                )
            },
        )

    def _cs(
        self,
        *,
        state: str = "running",
        status: str = "Up (healthy)",
        ports: dict[int, int] | None = None,
        config_hash: str = "h1",
        image_id: str = "sha-old",
    ) -> ContainerInfo:
        return ContainerInfo(
            service="mysql",
            state=state,
            status=status,
            ports=ports if ports is not None else {3306: 3306},
            config_hash=config_hash,
            image_id=image_id,
        )

    def test_config_image_health_dimensions_are_independent(self) -> None:
        m = self._model()
        cs = self._cs()
        ok = compute_diff(m, {"mysql": "h1"}, [cs], expected_image_ids={"mysql:8.4.13": "sha-old"})[
            0
        ]
        self.assertEqual(
            (ok.state, ok.config_state, ok.image_state, ok.health_state),
            ("in_sync", "in_sync", "in_sync", "healthy"),
        )

        # 仅镜像 tag 更新：config_state 不被污染
        img_drift = compute_diff(
            m, {"mysql": "h1"}, [cs], expected_image_ids={"mysql:8.4.13": "sha-new"}
        )[0]
        self.assertEqual(img_drift.state, "out_of_sync")
        self.assertEqual(img_drift.config_state, "in_sync")
        self.assertEqual(img_drift.image_state, "out_of_sync")
        self.assertIn("image_id_changed", img_drift.reasons)

        # 仅 unhealthy：image/config 不受影响
        unh = compute_diff(
            m,
            {"mysql": "h1"},
            [self._cs(status="Up 3m (unhealthy)")],
            expected_image_ids={"mysql:8.4.13": "sha-old"},
        )[0]
        self.assertEqual(unh.state, "out_of_sync")
        self.assertEqual(unh.config_state, "in_sync")
        self.assertEqual(unh.image_state, "in_sync")
        self.assertEqual(unh.health_state, "unhealthy")

        # 镜像信息不可用但配置一致 -> unknown
        unk = compute_diff(m, {"mysql": "h1"}, [cs], expected_image_ids={})[0]
        self.assertEqual(unk.state, "unknown")
        self.assertEqual(unk.image_state, "unknown")

        # 不传镜像维度 -> not_checked 且不影响总状态
        nc = compute_diff(m, {"mysql": "h1"}, [cs])[0]
        self.assertEqual(nc.state, "in_sync")
        self.assertEqual(nc.image_state, "not_checked")

    def test_hash_unknown_with_port_change_is_still_out_of_sync_and_absent(self) -> None:
        m = self._model()
        r = compute_diff(m, {}, [self._cs(ports={3306: 13306})], hashes_error="hash cmd failed")[0]
        self.assertEqual(r.config_state, "out_of_sync")
        self.assertEqual(r.state, "out_of_sync")
        self.assertIn("ports_changed", r.reasons)

        h_only = compute_diff(m, {"mysql": "h2"}, [self._cs()])[0]
        self.assertEqual(h_only.state, "out_of_sync")
        self.assertIn("config_hash_changed", h_only.reasons)

        absent = compute_diff(m, {"mysql": "h1"}, [])[0]
        self.assertEqual(absent.state, "absent")
        self.assertEqual(absent.health_state, "absent")


if __name__ == "__main__":
    unittest.main()
