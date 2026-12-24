"""Domain policy 纯函数测试：Observation Result、声明式规则元数据、scope/waiver 引擎与文案注册表。"""

from __future__ import annotations

import base64
import json
import unittest
from functools import lru_cache
from pathlib import Path

from devinfra.adapters.compose_cli import SubprocessCompose
from devinfra.domain.findings import FORMATTERS, make_finding
from devinfra.domain.models import (
    ComposeModel,
    ContainerInfo,
    Finding,
    PortBinding,
    PortVarSpec,
    ServiceModel,
)
from devinfra.domain.observation import NetworkSnapshot, Observation, Slice
from devinfra.domain.policy import (
    RULES,
    PolicyMode,
    PolicyRequest,
    Rule,
    blocking_findings,
    evaluate_policy,
    required_slices,
)
from devinfra.domain.specs import SlotSpec, Spec
from devinfra.domain.values import Severity
from tests.helpers import make_model, make_observation, make_settings, ok_runtime, repo_spec


@lru_cache(maxsize=1)
def _real_model() -> ComposeModel:
    sp = repo_spec()
    return SubprocessCompose(Path(__file__).resolve().parent.parent, sp).model()


def _base_obs(spec: Spec | None = None) -> Observation:
    sp = spec or repo_spec()
    vals: dict[str, str] = {}
    for sec in sp.secret_names:
        if sp.vars[sec].base64_min_bytes:
            vals[sec] = base64.b64encode(b"k9" * 32).decode("ascii")
        else:
            vals[sec] = f"Zx7{len(sec)}qQ99-aBcDeFgHiJk{sum(ord(c) for c in sec) % 89}Wz"
    vals["BIND_ADDR"] = "127.0.0.1"
    vals["INFRA_HOST"] = "localhost"
    vals["ROCKETMQ_HOST"] = "host.docker.internal"
    settings = make_settings(vals, frozenset(sp.secret_names) | {"BIND_ADDR"})
    return make_observation(
        spec=sp,
        model=_real_model(),
        settings=settings,
        runtime=ok_runtime(),
        network=NetworkSnapshot(listeners={}, resolvable_hosts={}),
    )


def _codes(fs: list[Finding]) -> set[str]:
    return {str(f.code) for f in fs}


class PolicyTests(unittest.TestCase):
    def test_doctor_clean_baseline_has_no_blocking(self) -> None:
        fs = evaluate_policy(_base_obs(), PolicyRequest(mode=PolicyMode.DOCTOR))
        self.assertEqual(blocking_findings(fs), [])

    def test_preflight_checks_only_target_service_closure_secrets(self) -> None:
        obs = _base_obs()
        partial = make_settings(
            {"MYSQL_ROOT_PASSWORD": "Zx7MySqlPass99qQ-aBcDeFg"}, frozenset({"MYSQL_ROOT_PASSWORD"})
        )
        obs2 = make_observation(
            model=obs.model.value,
            settings=partial,
            runtime=obs.runtime.value,
        )
        fs = evaluate_policy(obs2, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)))
        self.assertNotIn("secret.missing", _codes(fs))
        self.assertIn("secret.ok", _codes(fs))

        fs_nacos = evaluate_policy(
            obs2, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("nacos",))
        )
        miss = [f for f in fs_nacos if f.code == "secret.missing"]
        self.assertEqual(len(miss), 1)
        self.assertIn("NACOS_AUTH_TOKEN", miss[0].message)

    def test_secret_read_from_secrets_map_not_plain_values(self) -> None:
        obs = _base_obs()
        sec = obs.spec.secret_names[0]
        snap = make_settings({sec: "change-me"})
        self.assertNotIn(sec, snap.values)
        obs2 = make_observation(model=obs.model.value, settings=snap)
        mysql_sec = obs.spec.services["mysql"].required_secrets[0]
        snap2 = make_settings({mysql_sec: "change-me-mysql"})
        obs3 = make_observation(model=obs.model.value, settings=snap2)
        fs2 = evaluate_policy(obs3, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)))
        self.assertIn("secret.strength", _codes(fs2))
        self.assertNotIn("secret.missing", _codes(fs2))
        _ = evaluate_policy(obs2, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)))

    def test_force_waives_only_port_and_memory(self) -> None:
        obs = _base_obs()
        obs2 = make_observation(
            model=obs.model.value,
            settings=obs.settings.value,
            runtime=obs.runtime.value,
            network=NetworkSnapshot(listeners={3306: ("mysqld", "123")}),
        )
        req_force = PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",), force=True)
        codes = _codes(evaluate_policy(obs2, req_force))
        self.assertIn("port.waived", codes)
        self.assertIn("memory.waived", codes)
        self.assertNotIn("port.external_busy", codes)

        req_force_no_sec = PolicyRequest(
            mode=PolicyMode.PREFLIGHT, services=("minio", "rustfs"), force=True
        )
        codes2 = _codes(evaluate_policy(_base_obs(), req_force_no_sec))
        self.assertIn("slot.conflict", codes2)

    def test_service_scope_engine_filters_ports_and_slots(self) -> None:
        m = make_model(["mysql", "redis", "minio", "rustfs"])
        # 非目标服务 redis 的端口被外部占用：preflight 目标只有 mysql 时不应误报
        net = NetworkSnapshot(listeners={6379: ("other-app", "9")})
        obs = make_observation(
            model=m,
            settings=make_settings(
                {
                    "MYSQL_ROOT_PASSWORD": "Zx7MySqlPass99qQ-aBcDeFg",
                }
            ),
            network=net,
        )
        pre_codes = _codes(
            evaluate_policy(obs, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)))
        )
        self.assertNotIn("port.external_busy", pre_codes)

        # slots（PREFLIGHT_ONLY）：doctor 下 targets 为空，不拿全量服务互报互斥
        doc_slots = [
            f
            for f in evaluate_policy(obs, PolicyRequest(mode=PolicyMode.DOCTOR))
            if f.code == "slot.conflict"
        ]
        self.assertEqual(doc_slots, [])

        # 运行中 minio 与预选 rustfs 互斥仍能被 running|targets 捕获
        obs_run = make_observation(
            model=m,
            settings=make_settings(),
            containers=(ContainerInfo(service="minio", state="running", status="Up"),),
            network=NetworkSnapshot(listeners={}),
        )
        fs_run = evaluate_policy(
            obs_run, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("rustfs",))
        )
        slot_fs = [f for f in fs_run if f.code == "slot.conflict"]
        self.assertEqual(len(slot_fs), 1)
        self.assertEqual(slot_fs[0].severity, Severity.FAIL)

    def test_port_variable_hint_from_model_not_spec(self) -> None:
        m = make_model(["mysql"])
        svc = m.services["mysql"]
        m2 = ComposeModel(
            project=m.project,
            services={
                "mysql": ServiceModel(
                    name="mysql",
                    image=svc.image,
                    memory=svc.memory,
                    ports=(PortBinding(container_port=3306, host_port=13306),),
                )
            },
            port_vars=(
                PortVarSpec(
                    var="MYSQL_PORT", service="mysql", container_port=3306, default_port=3306
                ),
            ),
        )
        obs = make_observation(
            model=m2,
            settings=make_settings(),
            network=NetworkSnapshot(listeners={13306: ("other-app", "999")}),
        )
        fs = evaluate_policy(obs, PolicyRequest(mode=PolicyMode.DOCTOR))
        busy = [f for f in fs if f.code == "port.external_busy"]
        self.assertEqual(len(busy), 1)
        self.assertIn("MYSQL_PORT", busy[0].fix)
        self.assertIn("other-app", busy[0].message)

    def test_compose_project_name_override_blocks_preflight_only(self) -> None:
        obs = _base_obs()
        from dataclasses import replace

        files2 = replace(obs.files, process_env_keys=frozenset({"COMPOSE_PROJECT_NAME"}))
        obs2 = replace(obs, files=files2)
        doctor_fs = [
            f
            for f in evaluate_policy(obs2, PolicyRequest(mode=PolicyMode.DOCTOR))
            if f.code == "project_name.override"
        ]
        self.assertEqual(len(doctor_fs), 1)
        self.assertFalse(doctor_fs[0].blocking)
        pre_fs = [
            f
            for f in evaluate_policy(
                obs2, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",))
            )
            if f.code == "project_name.override"
        ]
        self.assertTrue(pre_fs[0].blocking)

    def test_spec_integrity_undeclared_slot_latest_and_memory_budget(self) -> None:
        m = make_model(["mysql"])
        m2 = ComposeModel(
            project=m.project,
            services=m.services,
            port_vars=m.port_vars,
            referenced_vars=frozenset({"MYSQL_PORT", "GHOST_VAR"}),
        )
        obs = make_observation(model=m2, settings=make_settings())
        codes = _codes(evaluate_policy(obs, PolicyRequest(mode=PolicyMode.DOCTOR)))
        self.assertIn("spec.undeclared_vars", codes)
        self.assertIn("spec.unused_vars", codes)

        sp = repo_spec()
        slots = dict(sp.slots)
        slots["badslot"] = SlotSpec(name="badslot", members=("ghost-svc",))
        sp2 = Spec(
            vars=dict(sp.vars),
            slots=slots,
            allow_latest=frozenset({"ghost"}),
            services=dict(sp.services),
        )
        codes2 = _codes(
            evaluate_policy(
                make_observation(
                    spec=sp2, model=_real_model(), settings=_base_obs().settings.value
                ),
                PolicyRequest(mode=PolicyMode.DOCTOR),
            )
        )
        self.assertIn("spec.slot", codes2)
        self.assertIn("spec.allow_latest", codes2)

        tiny = ok_runtime(mem_total=512 * 1024 * 1024)
        over_fs = evaluate_policy(
            make_observation(
                model=_real_model(), settings=_base_obs().settings.value, runtime=tiny
            ),
            PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)),
        )
        over = [f for f in over_fs if f.code == "memory.over_budget"]
        self.assertEqual(len(over), 1)
        self.assertTrue(over[0].blocking)
        self.assertIn("内存预算超限", over[0].message)

    def test_credentials_rule_and_result_errors_not_swallowed(self) -> None:
        obs = _base_obs()
        from dataclasses import replace

        warn = evaluate_policy(
            replace(obs, credential_checks={"mysql": False}), PolicyRequest(mode=PolicyMode.DOCTOR)
        )
        cm = [f for f in warn if f.code == "credential.mismatch"]
        self.assertEqual(len(cm), 1)
        self.assertEqual(cm[0].severity, Severity.WARN)
        self.assertFalse(cm[0].blocking)

        ok = evaluate_policy(
            replace(obs, credential_checks={"mysql": True}), PolicyRequest(mode=PolicyMode.DOCTOR)
        )
        self.assertIn("credential.ok", _codes(ok))

        # 观测分片失败时：model_required/settings_required/containers_required 规则被跳过，
        # 由 compose_model 规则输出 MODEL_INVALID，绝不拿空 services 误报一堆规则
        broken = make_observation(
            model_error="compose config boom",
            settings_error="settings boom",
            containers_error="docker ps boom",
        )
        fs = evaluate_policy(broken, PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)))
        codes = _codes(fs)
        self.assertIn("model.invalid", codes)
        self.assertNotIn("slot.ok", codes)
        self.assertNotIn("port.ok", codes)
        self.assertNotIn("secret.missing", codes)

    def test_failed_result_slice_skips_rules_requiring_it(self) -> None:
        from dataclasses import replace

        from devinfra.domain.observation import Result

        obs = replace(_base_obs(), runtime=Result(error="runtime boom"))
        codes = _codes(evaluate_policy(obs, PolicyRequest(mode=PolicyMode.DOCTOR)))
        self.assertNotIn("python.ok", codes)
        self.assertNotIn("docker.down", codes)
        self.assertNotIn("compose.version_ok", codes)
        self.assertIn("model.ok", codes)

    def test_required_slices_derived_from_rule_metadata(self) -> None:
        pre = required_slices(PolicyRequest(mode=PolicyMode.PREFLIGHT, services=("mysql",)))
        doc = required_slices(PolicyRequest(mode=PolicyMode.DOCTOR))
        self.assertIn(Slice.MODEL, pre)
        self.assertIn(Slice.NETWORK, pre)
        self.assertNotIn(Slice.CREDENTIALS, pre)  # 凭据探测只在 doctor 规则声明
        self.assertIn(Slice.CREDENTIALS, doc)

    def test_custom_rule_string_code_and_formatter_registry(self) -> None:
        import devinfra.domain.policy as pol

        original_rules = pol.RULES
        custom_rule = Rule(
            check=lambda _v: [make_finding("custom.demo_rule", Severity.WARN, subject="demo-subj")],
            modes=frozenset({PolicyMode.DOCTOR}),
        )
        try:
            pol.RULES = (*original_rules, custom_rule)
            FORMATTERS["custom.demo_rule"] = lambda f, _ctx: (
                "自定义标题",
                f"自定义消息 {f.subject}",
                "自定义修复",
            )
            fs = evaluate_policy(_base_obs(), PolicyRequest(mode=PolicyMode.DOCTOR))
            hit = [f for f in fs if f.code == "custom.demo_rule"]
            self.assertEqual(len(hit), 1)
            self.assertEqual(hit[0].title, "自定义标题")
            self.assertIn("demo-subj", hit[0].message)
            self.assertEqual(hit[0].fix, "自定义修复")
        finally:
            pol.RULES = original_rules
            FORMATTERS.pop("custom.demo_rule", None)
        # 未注册的未知 code 优雅回退，不抛异常
        fallback = make_finding("unknown.custom", Severity.INFO, subject="sub")
        self.assertEqual(fallback.title, "unknown.custom")
        self.assertEqual(fallback.message, "sub")
        self.assertEqual(len(RULES), len(original_rules))


class MessageCatalogTests(unittest.TestCase):
    def test_every_formatter_renders_non_empty_text_with_empty_context(self) -> None:
        self.assertTrue(FORMATTERS)
        for code in FORMATTERS:
            with self.subTest(code=code):
                f = make_finding(code, Severity.FAIL, subject="demo", context={})
                self.assertEqual(f.code, code)
                self.assertTrue(f.title.strip(), f"{code} 缺少 title")
                self.assertTrue(f.message.strip(), f"{code} 缺少 message")
                d = f.to_dict()
                self.assertEqual(set(d), {"code", "severity", "subject", "title", "message", "fix"})
                json.dumps(d, ensure_ascii=False)

    def test_formatters_tolerate_wrong_typed_context(self) -> None:
        bad: dict[str, object] = {
            "min": 3,
            "version": None,
            "missing": "not-a-list",
            "count": "x",
            "error": 42,
            "weak": {"a": 1},
            "items": [1, "x"],
            "names": None,
        }
        for code in FORMATTERS:
            with self.subTest(code=code):
                f = make_finding(code, Severity.FAIL, subject="demo", context=bad)
                self.assertTrue(f.title.strip(), f"{code} 缺少 title")
                self.assertTrue(f.message.strip(), f"{code} 缺少 message")

    def test_findings_embed_rendered_text_without_side_lookup(self) -> None:
        obs = _base_obs()
        fs = evaluate_policy(obs, PolicyRequest(mode=PolicyMode.DOCTOR))
        for f in fs:
            self.assertTrue(f.title.strip(), f"{f.code} 缺少 title")
            self.assertTrue(f.message.strip(), f"{f.code} 缺少 message")


if __name__ == "__main__":
    unittest.main()
