"""preflight 纯函数测试 + 真实 compose config JSON fixture 验证。零 Fake 对象。"""

from __future__ import annotations

import contextlib
import json
import re
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

from devinfra import docker, preflight
from devinfra.docker import COMPOSE_FILE, DevError, UsageError
from devinfra.envfile import SecretSpec, SlotSpec, Spec, load_spec

FIXTURE = Path(__file__).parent / "fixtures" / "compose_services.json"


def load_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class TargetSelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.services = {
            "mysql": {},
            "redis": {},
            "kafka": {"profiles": ["mq"]},
            "kafka-ui": {
                "profiles": ["mq"],
                "depends_on": {"kafka": {"condition": "service_healthy"}},
            },
            "mongodb": {"profiles": ["db"]},
            "mongo-express": {
                "profiles": ["db"],
                "depends_on": {"mongodb": {"condition": "service_healthy"}},
            },
        }

    def test_group_map_groups_by_profile_and_defaults_unprofiled_to_core(self) -> None:
        groups = preflight.group_map(self.services)
        self.assertEqual(groups["core"], ["mysql", "redis"])
        self.assertEqual(groups["mq"], ["kafka", "kafka-ui"])

    def test_expand_targets_defaults_to_core_and_expands_groups(self) -> None:
        self.assertEqual(preflight.expand_targets([], self.services), ["mysql", "redis"])
        self.assertEqual(preflight.expand_targets(["mq"], self.services), ["kafka", "kafka-ui"])

    def test_service_name_wins_over_group(self) -> None:
        svcs = dict(self.services)
        svcs["minio"] = {"profiles": ["minio"]}
        self.assertEqual(preflight.expand_targets(["minio"], svcs), ["minio"])

    def test_unknown_target_raises_usage_error(self) -> None:
        with self.assertRaises(UsageError):
            preflight.expand_targets(["nonexistent"], self.services)

    def test_dep_closure_and_reverse_dependents(self) -> None:
        self.assertEqual(
            set(preflight.dep_closure(["kafka-ui"], self.services)), {"kafka-ui", "kafka"}
        )
        self.assertEqual(
            preflight.reverse_dependents(
                ["mongodb"], self.services, {"mongodb", "mongo-express", "mysql"}
            ),
            ["mongo-express"],
        )


class RealComposeFixtureTest(unittest.TestCase):
    def test_fixture_mongo_express_depends_on_mongodb(self) -> None:
        fx = load_fixture()
        self.assertIn("mongodb", fx["mongo-express"]["depends_on"])

    def test_fixture_kafka_uses_tmpfs_for_volumes(self) -> None:
        fx = load_fixture()
        self.assertEqual(fx["kafka"]["tmpfs"], ["/etc/kafka/secrets", "/mnt/shared/config"])

    def test_fixture_mysql_has_positive_mem_limit_and_ports(self) -> None:
        fx = load_fixture()
        # 真实 compose JSON 中 mem_limit 为字节数字符串（如 "1073741824"）
        self.assertTrue(int(fx["mysql"]["mem_limit"]) > 0)
        for port in fx["mysql"]["ports"]:
            self.assertIn("published", port)
            self.assertIn("target", port)

    def test_fixture_web_services_have_matching_profile_names(self) -> None:
        fx = load_fixture()
        # caddy 与 nginx 同属 web 互斥槽位成员，且 profile 名与服务名一致
        self.assertEqual(fx["caddy"]["profiles"], ["caddy"])
        self.assertEqual(fx["nginx"]["profiles"], ["nginx"])
        self.assertEqual(fx["caddy"]["image"], "caddy:2.11.9")

    def test_check_anonymous_volumes_flags_uncovered_image_volume(self) -> None:
        fx = load_fixture()
        mysql_img = fx["mysql"]["image"]
        vols = {mysql_img: ["/var/lib/mysql", "/unmounted"]}
        issues = preflight.check_anonymous_volumes({"mysql": fx["mysql"]}, vols)
        self.assertTrue(any("/unmounted" in i.message for i in issues))

    def test_check_anonymous_volumes_accepts_tmpfs_covered_volume(self) -> None:
        fx = load_fixture()
        kafka_img = fx["kafka"]["image"]
        ok = preflight.check_anonymous_volumes(
            {"kafka": fx["kafka"]}, {kafka_img: ["/etc/kafka/secrets", "/mnt/shared/config"]}
        )
        self.assertEqual(ok, [])


class RulesTest(unittest.TestCase):
    def test_validate_bind_addr(self) -> None:
        self.assertIsNone(preflight.validate_bind_addr("127.0.0.1"))
        self.assertIsNone(preflight.validate_bind_addr("0.0.0.0"))
        self.assertIsNotNone(preflight.validate_bind_addr("localhost"))

    def test_required_secrets_from_raw_refs(self) -> None:
        spec = Spec(secrets={"MYSQL_ROOT_PASSWORD": SecretSpec("MYSQL_ROOT_PASSWORD")}, slots={})
        raw = {
            "mysql": {"environment": {"MYSQL_ROOT_PASSWORD": "${MYSQL_ROOT_PASSWORD:-}"}},
            "nginx": {},
        }
        self.assertEqual(
            preflight.required_secrets_for(raw, ["mysql"], spec), ["MYSQL_ROOT_PASSWORD"]
        )
        self.assertEqual(preflight.required_secrets_for(raw, ["nginx"], spec), [])

    def test_port_var_hints_regex_handles_colon_dash(self) -> None:
        raw = {"mysql": {"ports": ["${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306"]}}
        self.assertEqual(preflight.port_var_hints(raw, ["mysql"]), {("mysql", 3306): "MYSQL_PORT"})

    def test_check_ports_detects_external_and_project_conflicts(self) -> None:
        bindings = [
            preflight.PortBinding("mysql", 3306, "127.0.0.1", "MYSQL_PORT"),
            preflight.PortBinding("redis", 6379, "127.0.0.1", "REDIS_PORT"),
        ]
        # 外部占用 3306，且排除其它外部占用端口避免建议值撞车
        issues = preflight.check_ports(
            bindings, [preflight.PortUsage(3306, "0.0.0.0", "进程 mysqld")], [], taken={3306, 13306}
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("mysqld", issues[0].message)
        self.assertIn("MYSQL_PORT=", issues[0].fix)
        self.assertNotIn("MYSQL_PORT=13306", issues[0].fix)

        # 自己运行中占用同一端口不报冲突；其它项目内服务占用则报
        self.assertEqual(
            preflight.check_ports(
                [bindings[0]], [], [preflight.PortUsage(3306, "127.0.0.1", "mysql")]
            ),
            [],
        )
        owned_conflict = preflight.check_ports(
            [bindings[0]], [], [preflight.PortUsage(3306, "127.0.0.1", "mysqld2")]
        )
        self.assertEqual(len(owned_conflict), 1)

    def test_sibling_target_free_port_is_never_suggested(self) -> None:
        bindings = [
            preflight.PortBinding("a", 3306, "127.0.0.1", "P_A"),
            preflight.PortBinding("b", 13306, "127.0.0.1", "P_B"),
        ]
        issues = preflight.check_ports(
            bindings, [preflight.PortUsage(3306, "127.0.0.1", "外部进程")], [], taken={3306, 13306}
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("P_A=4306", issues[0].fix)

    def test_port_conflict_respects_bind_ip_overlap(self) -> None:
        # 同端口分别绑在回环与局域网 IP 上不冲突
        disjoint = [
            preflight.PortBinding("a", 8080, "127.0.0.1", "PA"),
            preflight.PortBinding("b", 8080, "192.168.1.10", "PB"),
        ]
        self.assertEqual(preflight.check_ports(disjoint, [], []), [])
        # 外部容器只绑在局域网 IP 上，不会误报占用回环端口
        busy = preflight.external_busy_ports(
            [disjoint[0]],
            None,
            [preflight.PortUsage(8080, "192.168.1.10", "Docker 容器 lan-only")],
            [],
            set(),
        )
        self.assertEqual(busy, [])
        # 通配绑定仍与回环重叠
        busy_wild = preflight.external_busy_ports(
            [disjoint[0]],
            None,
            [preflight.PortUsage(8080, "0.0.0.0", "Docker 容器 wildcard")],
            [],
            set(),
        )
        self.assertEqual(len(busy_wild), 1)

    def test_check_memory_budget(self) -> None:
        gib = 1024**3
        self.assertEqual(preflight.check_memory({"mysql": gib}, 8 * gib), [])
        issues = preflight.check_memory({"a": 6 * gib, "b": 4 * gib}, 8 * gib)
        self.assertEqual(len(issues), 1)
        self.assertIn("超限", issues[0].message)

    def test_host_settings_precedence_and_invalid_dotenv_not_masked(self) -> None:
        defaults = {
            "BIND_ADDR": "127.0.0.1",
            "INFRA_HOST": "localhost",
            "ROCKETMQ_HOST": "host.docker.internal",
        }
        # .env 写错的 BIND_ADDR 必须原样暴露给校验，不能被默认值掩盖
        bind = preflight.host_settings({"BIND_ADDR": "localhost"}, {}, defaults)[0]
        self.assertEqual(bind, "localhost")
        self.assertIsNotNone(preflight.validate_bind_addr(bind))
        # 进程环境非空值优先于 .env
        bind2, _, _ = preflight.host_settings(
            {"BIND_ADDR": "localhost"}, {"BIND_ADDR": "0.0.0.0"}, defaults
        )
        self.assertEqual(bind2, "0.0.0.0")
        # 未设置时回落 compose 默认值
        bind3, infra3, rmq3 = preflight.host_settings({}, {}, defaults)
        self.assertEqual((bind3, infra3, rmq3), ("127.0.0.1", "localhost", "host.docker.internal"))

    def test_compose_version_ok(self) -> None:
        self.assertTrue(preflight.compose_version_ok("2.29.7"))
        self.assertTrue(preflight.compose_version_ok("2.24.0"))
        self.assertTrue(preflight.compose_version_ok("v2.24.0"))
        self.assertTrue(preflight.compose_version_ok("5.8.0"))
        self.assertTrue(preflight.compose_version_ok("3.0.0"))
        self.assertFalse(preflight.compose_version_ok("2.23.9"))
        self.assertFalse(preflight.compose_version_ok("2.1.0"))
        self.assertFalse(preflight.compose_version_ok("1.29.2"))
        self.assertFalse(preflight.compose_version_ok(None))
        self.assertFalse(preflight.compose_version_ok(""))

    def test_escaped_dollar_refs_are_not_treated_as_compose_vars(self) -> None:
        raw = {
            "app": {
                "environment": {"A": "$${LITERAL}", "B": "${REAL_VAR:-x}"},
                "ports": ["${BIND_ADDR:-127.0.0.1}:${PORT_A:-8080}:80", "$${NOT_A_PORT}:-9090"],
            }
        }
        spec = Spec(
            secrets={
                "LITERAL": SecretSpec("LITERAL"),
                "REAL_VAR": SecretSpec("REAL_VAR"),
                "NOT_A_PORT": SecretSpec("NOT_A_PORT"),
            },
            slots={},
        )
        self.assertEqual(preflight.required_secrets_for(raw, ["app"], spec), ["REAL_VAR"])
        hints = preflight.port_var_hints(raw, ["app"])
        self.assertNotIn(("app", 9090), hints)

    def test_validate_host_accepts_ipv4_and_rejects_bad_labels(self) -> None:
        self.assertIsNone(preflight.validate_host("INFRA_HOST", ""))
        self.assertIsNone(preflight.validate_host("INFRA_HOST", "192.168.1.10"))
        self.assertIsNone(preflight.validate_host("INFRA_HOST", "host.docker.internal"))
        for bad in ("-lead.example", "trail-.example", "a..b", "bad host", "host:8080"):
            self.assertIsNotNone(preflight.validate_host("INFRA_HOST", bad), bad)

    def test_fixed_port_conflict_has_specific_hint(self) -> None:
        issues = preflight.check_ports(
            [preflight.PortBinding("rocketmq-broker", 10911, "127.0.0.1")],
            [preflight.PortUsage(10911, "0.0.0.0", "进程 foo")],
            [],
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("固定映射", issues[0].fix)

    def test_slot_members_and_external_busy_ports(self) -> None:
        slots = {"s3": SlotSpec("s3", ("minio", "mimio"))}
        self.assertEqual(len(preflight.check_slot_members(slots, {"minio", "rustfs"})), 1)
        self.assertEqual(preflight.check_slot_members(slots, {"minio", "mimio"}), [])

        bindings = [
            preflight.PortBinding(svc, port, "127.0.0.1")
            for svc, port in (("mysql", 3306), ("redis", 6379), ("caddy", 8080), ("app", 9090))
        ]
        busy_list = preflight.external_busy_ports(
            bindings,
            {
                3306: [docker.PortListener("*", "com.docker.backend", "100")],
                6379: [docker.PortListener("*", "java", "200")],
                8080: [docker.PortListener("192.168.1.20", "other-lan-app", "300")],
            },
            [preflight.PortUsage(3306, "0.0.0.0", "Docker 容器 mall-mysql")],
            [],
            {(9090, "127.0.0.1")},
        )
        busy = {item.port: item.description for item in busy_list}
        self.assertEqual(busy[3306], "Docker 容器 mall-mysql")
        self.assertIn("java", busy[6379])
        self.assertNotIn(8080, busy)
        self.assertIn("连接探测可达", busy[9090])

        # lsof 完全不可用时依然靠连接探测集合判占用
        no_lsof = preflight.external_busy_ports(
            [preflight.PortBinding("app", 9090, "127.0.0.1")],
            None,
            [],
            [],
            {(9090, "127.0.0.1")},
        )
        self.assertEqual(len(no_lsof), 1)

    def test_check_slots_reports_no_issue_below_two_active_members(self) -> None:
        slots = {"s3": SlotSpec("s3", ("minio", "rustfs"))}
        self.assertEqual(preflight.check_slots(slots, {"minio"}, level="FAIL"), [])

    def test_check_slots_uses_given_conflict_level(self) -> None:
        slots = {"s3": SlotSpec("s3", ("minio", "rustfs"))}
        active = {"minio", "rustfs"}
        self.assertEqual(preflight.check_slots(slots, active, level="FAIL")[0].level, "FAIL")
        self.assertEqual(preflight.check_slots(slots, active, level="WARN")[0].level, "WARN")

    def test_project_owned_ports_requires_exact_project_name(self) -> None:
        published = [
            docker.PublishedPort(6379, "127.0.0.1", "dev-infra-redis-1", "dev-infra"),
            docker.PublishedPort(6379, "::", "dev-infra-redis-1", "dev-infra"),
            docker.PublishedPort(6380, "0.0.0.0", "dev-infra-smoke-redis-1", "dev-infra-smoke"),
            docker.PublishedPort(6381, "0.0.0.0", "mall-redis", "mall"),
        ]
        running = {"redis": docker.ContainerInfo("running", "dev-infra-redis-1")}
        # 前缀相同的 dev-infra-smoke 绝不能被当成 dev-infra 自身的端口
        self.assertEqual(
            preflight.project_owned_ports(published, running, "dev-infra"),
            [
                preflight.PortUsage(6379, "127.0.0.1", "redis"),
                preflight.PortUsage(6379, "::", "redis"),
            ],
        )
        self.assertEqual(
            preflight.project_owned_ports(published, {}, "dev-infra"),
            [
                preflight.PortUsage(6379, "127.0.0.1", "其他服务"),
                preflight.PortUsage(6379, "::", "其他服务"),
            ],
        )
        owners = preflight.external_docker_owners(published, "dev-infra")
        self.assertTrue(any("dev-infra-smoke-redis-1" in desc for _, _, desc in owners))
        self.assertFalse(any("dev-infra-redis-1" in desc for _, _, desc in owners))

    def test_service_secret_values_handles_renamed_keys_multiline_and_dollars(self) -> None:
        cfg = {
            "mongodb": {"environment": {"MONGO_INITDB_ROOT_PASSWORD": "line1\nFAKE_KEY=abc$$$end"}},
            "rustfs": {"environment": {"RUSTFS_SECRET_KEY": "r$pass"}},
        }
        raw = {
            "mongodb": {"environment": {"MONGO_INITDB_ROOT_PASSWORD": "${MONGO_ROOT_PASSWORD:-}"}},
            "rustfs": {"environment": {"RUSTFS_SECRET_KEY": "${RUSTFS_ROOT_PASSWORD}"}},
        }
        got = preflight.service_secret_values(
            cfg, raw, {"MONGO_ROOT_PASSWORD", "RUSTFS_ROOT_PASSWORD"}
        )
        self.assertEqual(
            got,
            {
                "MONGO_ROOT_PASSWORD": "line1\nFAKE_KEY=abc$$end",
                "RUSTFS_ROOT_PASSWORD": "r$pass",
            },
        )

    def test_nacos_port_offset_reads_published_ports(self) -> None:
        good = {
            "ports": [
                {"target": 8848, "published": "8848", "protocol": "tcp"},
                {"target": 9848, "published": "9848", "protocol": "tcp"},
            ]
        }
        self.assertIsNone(preflight.nacos_port_offset_issue(good))
        bad = {
            "ports": [
                {"target": 8848, "published": "18848", "protocol": "tcp"},
                {"target": 9848, "published": "9848", "protocol": "tcp"},
            ]
        }
        issue = preflight.nacos_port_offset_issue(bad)
        self.assertIsNotNone(issue)
        assert issue is not None
        self.assertIn("NACOS_GRPC_PORT=19848", issue.fix)

    def test_compose_secret_refs_all_use_colon_dash_default(self) -> None:
        secret_names = set(load_spec().secret_names)
        refs = re.findall(
            r"(?<!\$)\$\{([A-Z0-9_]+)([^}]*)\}", COMPOSE_FILE.read_text(encoding="utf-8")
        )
        secret_refs = [(name, tail) for name, tail in refs if name in secret_names]
        self.assertTrue(secret_refs)
        self.assertTrue(all(tail.startswith(":-") for _, tail in secret_refs), secret_refs)

    def test_check_hosts_loopback_infra_host_and_exposure(self) -> None:
        # INFRA_HOST 显式设为 127.0.0.1 且 BIND_ADDR 也是回环时完全自洽，不应误报 WARN
        self.assertEqual(preflight.check_hosts("127.0.0.1", "127.0.0.1", "", False), [])
        self.assertEqual(preflight.check_hosts("127.0.0.1", "localhost", "", False), [])
        # 局域网暴露场景
        msgs = [i.message for i in preflight.check_hosts("0.0.0.0", "localhost", "", False)]
        self.assertTrue(any("INFRA_HOST=localhost" in m for m in msgs))
        # 显式填了非回环 INFRA_HOST，但 BIND_ADDR 仍是回环
        msgs2 = [i.message for i in preflight.check_hosts("127.0.0.1", "192.168.1.50", "", False)]
        self.assertTrue(any("INFRA_HOST=192.168.1.50" in m for m in msgs2))
        # COMPOSE_PROJECT_NAME 已被 -p 覆盖，只给 WARN 不阻断
        override_issues = preflight.check_hosts("127.0.0.1", "localhost", "", True)
        self.assertEqual([i.level for i in override_issues], ["WARN"])


class RunChecksWiringTest(unittest.TestCase):
    """check_startup / check_doctor 编排测试：直接 patch docker 边界函数（无业务 Fake 对象）。"""

    @contextlib.contextmanager
    def _patched_env(
        self,
        spec: Spec,
        *,
        listeners: dict[int, list[docker.PortListener]] | None = None,
        running: dict[str, docker.ContainerInfo] | None = None,
        auth_status: docker.MysqlAuthStatus = docker.MysqlAuthStatus.OK,
        fail_probe: str | None = None,
        dotenv_bytes: bytes = b"BIND_ADDR=127.0.0.1\n",
    ) -> Iterator[None]:
        defaults = {"BIND_ADDR": "127.0.0.1"}
        services = {
            "mysql": {
                "image": "mysql:8.4.13",
                "ports": [{"published": "3306", "target": 3306, "host_ip": "127.0.0.1"}],
                "mem_limit": "1073741824",
                "environment": {"MYSQL_ROOT_PASSWORD": "k9F2mQ7vL4xR8pT1"},
            },
            "redis": {
                "image": "redis:8.2.13",
                "ports": [{"published": "6379", "target": 6379, "host_ip": "127.0.0.1"}],
                "mem_limit": "268435456",
                "environment": {"REDIS_PASSWORD": "z8W3nB6qP2vM9cX5"},
            },
        }
        raw_services = {
            "mysql": {"environment": {"MYSQL_ROOT_PASSWORD": "${MYSQL_ROOT_PASSWORD:-}"}},
            "redis": {"environment": {"REDIS_PASSWORD": "${REDIS_PASSWORD:-}"}},
        }

        def boom() -> object:
            raise DevError("simulated docker ps failure")

        probe_containers = boom if fail_probe == "project_containers" else (lambda: running or {})
        probe_ports = boom if fail_probe == "published_ports" else (lambda: [])
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_bytes(dotenv_bytes)
            env_path.chmod(0o600)
            ex_path = Path(td) / ".env.example"
            ex_path.write_text(preflight.render_example(spec, defaults), encoding="utf-8")
            with (
                patch.object(preflight, "DOTENV_PATH", env_path),
                patch.object(preflight, "EXAMPLE_PATH", ex_path),
                patch.object(preflight, "compose_var_defaults", return_value=defaults),
                patch.dict("os.environ", {}, clear=True),
                patch.multiple(
                    preflight.docker,
                    compose_env=lambda: (_ for _ in ()).throw(
                        AssertionError("预检与体检不应调用 compose_env()")
                    ),
                    docker_mem_total=lambda: 8 * 1024**3,
                    compose_version=lambda: "2.29.7",
                    compose_config=lambda raw=False: {
                        "services": raw_services if raw else services
                    },
                    project_containers=probe_containers,
                    image_volumes_batch=lambda refs: {},
                    published_ports=probe_ports,
                    port_listeners=lambda: listeners if listeners is not None else {},
                    port_connectable=lambda port, host="127.0.0.1": False,
                    project_name=lambda: "dev-infra",
                    mysql_auth_status=lambda cname, pwd: auth_status,
                    host_resolvable=lambda h: True,
                ),
            ):
                yield

    @staticmethod
    def _default_spec() -> Spec:
        return Spec(
            secrets={
                "MYSQL_ROOT_PASSWORD": SecretSpec("MYSQL_ROOT_PASSWORD"),
                "REDIS_PASSWORD": SecretSpec("REDIS_PASSWORD"),
            },
            slots={},
        )

    def test_startup_checks_only_target_secrets(self) -> None:
        # targets 仅含 mysql：即使 REDIS_PASSWORD 缺失也不应阻断
        with self._patched_env(self._default_spec()):
            self.assertEqual(preflight.check_startup(self._default_spec(), ["mysql"]), [])

    def test_startup_force_skips_busy_ports_but_default_blocks(self) -> None:
        spec = self._default_spec()
        busy = {3306: [docker.PortListener("*", "mysqld", "999")]}
        with self._patched_env(spec, listeners=busy):
            up_issues = preflight.check_startup(spec, ["mysql"])
            forced = preflight.check_startup(spec, ["mysql"], force=True)
        self.assertTrue(any("3306" in i.message and i.level == "FAIL" for i in up_issues))
        self.assertEqual(forced, [])

    def test_doctor_passes_when_running_mysql_password_matches(self) -> None:
        running = {"mysql": docker.ContainerInfo("running", "dev-infra-mysql-1")}
        with self._patched_env(self._default_spec(), running=running):
            self.assertEqual(preflight.check_doctor(self._default_spec()), [])

    def test_doctor_warns_but_does_not_fail_when_mysql_password_mismatches(self) -> None:
        running = {"mysql": docker.ContainerInfo("running", "dev-infra-mysql-1")}
        with self._patched_env(
            self._default_spec(),
            running=running,
            auth_status=docker.MysqlAuthStatus.WRONG_PASSWORD,
        ):
            bad = preflight.check_doctor(self._default_spec())
        self.assertTrue(any("root 密码" in i.message for i in bad))
        self.assertTrue(all(i.level != "FAIL" for i in bad))  # 仅 WARN 告警

    def test_doctor_ignores_unreachable_mysql_auth_status(self) -> None:
        running = {"mysql": docker.ContainerInfo("running", "dev-infra-mysql-1")}
        with self._patched_env(
            self._default_spec(),
            running=running,
            auth_status=docker.MysqlAuthStatus.UNREACHABLE,
        ):
            self.assertEqual(preflight.check_doctor(self._default_spec()), [])

    def test_restarting_container_still_counts_for_slot_conflict(self) -> None:
        spec = Spec(secrets={}, slots={"web": SlotSpec("web", ("mysql", "redis"), "Web")})
        restarting = {"mysql": docker.ContainerInfo("restarting", "dev-infra-mysql-1")}
        with self._patched_env(spec, running=restarting):
            issues = preflight.check_startup(spec, ["redis"])
        self.assertTrue(
            any(
                "互斥" in i.message or "槽位" in i.message or "不能同时" in i.message
                for i in issues
            )
        )

    def test_container_state_failure_blocks_with_root_fail(self) -> None:
        spec = self._default_spec()
        with self._patched_env(spec, fail_probe="project_containers"):
            issues = preflight.check_startup(spec, ["mysql"])
        fails = [i for i in issues if i.level == "FAIL"]
        self.assertTrue(any("容器状态" in i.message for i in fails))

    def test_published_ports_failure_reports_fail_without_blocking_memory(self) -> None:
        spec = self._default_spec()
        with self._patched_env(spec, fail_probe="published_ports"):
            issues = preflight.check_startup(spec, ["mysql"])
        self.assertTrue(any(i.level == "FAIL" and "端口映射" in i.message for i in issues))
        # 容器状态读取正常时不应把内存检查一起短路掉
        self.assertFalse(any("无法读取本项目容器状态" in i.message for i in issues))

    def test_non_utf8_dotenv_short_circuits_preflight_without_cascade(self) -> None:
        spec = self._default_spec()
        with self._patched_env(spec, dotenv_bytes=b"MYSQL_PORT=\xff\xfe\n"):
            issues = preflight.check_startup(spec, ["mysql"])
        self.assertEqual(len(issues), 1)
        self.assertIn(".env 内容读取失败", issues[0].message)

    def test_missing_compose_short_circuits_without_cascading(self) -> None:
        spec = Spec(secrets={"MYSQL_ROOT_PASSWORD": SecretSpec("MYSQL_ROOT_PASSWORD")}, slots={})
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("BIND_ADDR=127.0.0.1\n", encoding="utf-8")
            env_path.chmod(0o600)
            with (
                patch.object(preflight, "DOTENV_PATH", env_path),
                patch.multiple(
                    preflight.docker,
                    compose_version=lambda: None,
                    compose_missing_hint=lambda: "安装 Compose",
                    compose_config=lambda raw=False: (_ for _ in ()).throw(
                        AssertionError("缺 compose 时不应再读 compose 配置")
                    ),
                ),
            ):
                issues = preflight.check_doctor(spec)
        fails = [i for i in issues if i.level == "FAIL"]
        self.assertEqual(len(fails), 1)
        self.assertIn("docker compose", fails[0].message)

    def test_compose_config_error_is_single_fail_not_fake_secret_or_port_noise(self) -> None:
        spec = Spec(secrets={"MYSQL_ROOT_PASSWORD": SecretSpec("MYSQL_ROOT_PASSWORD")}, slots={})
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("x=1\n", encoding="utf-8")
            env_path.chmod(0o600)
            with (
                patch.object(preflight, "DOTENV_PATH", env_path),
                patch.object(preflight, "compose_var_defaults", return_value={}),
                patch.multiple(
                    preflight.docker,
                    compose_version=lambda: "2.29.7",
                    docker_mem_total=lambda: 8 * 1024**3,
                    compose_config=lambda raw=False: (_ for _ in ()).throw(
                        DevError("yaml: invalid interpolation")
                    ),
                ),
            ):
                issues = preflight.check_startup(spec, ["mysql"])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].level, "FAIL")
        self.assertIn("invalid interpolation", issues[0].message)


class DotenvReadErrorTest(unittest.TestCase):
    def test_non_utf8_dotenv_raises_deverror(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".env"
            p.write_bytes(b"MYSQL_PORT=\xff\xfe\n")
            with (
                patch.object(preflight, "DOTENV_PATH", p),
                self.assertRaises(DevError),
            ):
                preflight.dotenv_values()


if __name__ == "__main__":
    unittest.main()
