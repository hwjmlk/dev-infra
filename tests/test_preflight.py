"""preflight 纯函数测试 + 真实 compose config JSON fixture 验证。零 Fake 对象。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devinfra import preflight
from devinfra.docker import UsageError
from devinfra.envfile import SecretSpec, SlotSpec, Spec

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

    def test_groups_and_default_core(self) -> None:
        groups = preflight.group_map(self.services)
        self.assertEqual(groups["core"], ["mysql", "redis"])
        self.assertEqual(groups["mq"], ["kafka", "kafka-ui"])
        self.assertEqual(preflight.expand_targets([], self.services), ["mysql", "redis"])
        self.assertEqual(preflight.expand_targets(["mq"], self.services), ["kafka", "kafka-ui"])

    def test_service_name_wins_over_group_and_unknown_raises(self) -> None:
        svcs = dict(self.services)
        svcs["minio"] = {"profiles": ["minio"]}
        self.assertEqual(preflight.expand_targets(["minio"], svcs), ["minio"])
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
    def test_real_compose_json_fields(self) -> None:
        fx = load_fixture()
        # 真实 compose JSON 中 mongo-express 依赖 mongodb，kafka 用 tmpfs 覆盖镜像 VOLUME
        self.assertIn("mongodb", fx["mongo-express"]["depends_on"])
        self.assertEqual(fx["kafka"]["tmpfs"], ["/etc/kafka/secrets", "/mnt/shared/config"])
        # 真实 compose JSON 中 mem_limit 为字节数字符串（如 "1073741824"）
        self.assertTrue(int(fx["mysql"]["mem_limit"]) > 0)
        for p in fx["mysql"]["ports"]:
            self.assertIn("published", p)
            self.assertIn("target", p)

        # 真实 compose JSON 中 caddy 与 nginx 同属 web 互斥槽位成员，且 profile 名与服务名一致
        self.assertEqual(fx["caddy"]["profiles"], ["caddy"])
        self.assertEqual(fx["nginx"]["profiles"], ["nginx"])
        self.assertEqual(fx["caddy"]["image"], "caddy:2.11.9")

    def test_tmpfs_covers_image_volumes(self) -> None:
        fx = load_fixture()
        # mysql 的镜像 VOLUME 中未覆盖的路径要报错；kafka 由 tmpfs 覆盖后不报错
        mysql_img = fx["mysql"]["image"]
        vols = {mysql_img: ["/var/lib/mysql", "/unmounted"]}
        issues = preflight.check_anonymous_volumes({"mysql": fx["mysql"]}, vols)
        self.assertTrue(any("/unmounted" in i.message for i in issues))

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
        bindings = [("mysql", 3306, "MYSQL_PORT"), ("redis", 6379, "REDIS_PORT")]
        # 外部占用 3306，且排除其它外部占用端口避免建议值撞车
        issues = preflight.check_ports(bindings, {3306: "进程 mysqld"}, {}, taken={13306})
        self.assertEqual(len(issues), 1)
        self.assertIn("mysqld", issues[0].message)
        self.assertIn("MYSQL_PORT=", issues[0].fix)
        self.assertNotIn("MYSQL_PORT=13306", issues[0].fix)

        # 自己运行中占用同一端口不报冲突；其它项目内服务占用则报
        self.assertEqual(
            preflight.check_ports([("mysql", 3306, "MYSQL_PORT")], {}, {3306: "mysql"}), []
        )
        owned_conflict = preflight.check_ports(
            [("mysql", 3306, "MYSQL_PORT")], {}, {3306: "mysqld2"}
        )
        self.assertEqual(len(owned_conflict), 1)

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
        bind, infra, rmq = preflight.host_settings({"BIND_ADDR": "localhost"}, {}, defaults)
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

    def test_unknown_dotenv_keys_catches_typos(self) -> None:
        unknown = preflight.unknown_dotenv_keys(
            {"MYSQL_PORT", "MYSQL_ROOT_PASSWORD", "COMPOSE_PROJECT_NAME", "MYSQL_PROT"},
            {"MYSQL_PORT": "3306"},
            {"MYSQL_ROOT_PASSWORD"},
        )
        self.assertEqual(unknown, ["MYSQL_PROT"])

    def test_fixed_port_conflict_has_specific_hint(self) -> None:
        issues = preflight.check_ports([("rocketmq-broker", 10911, "")], {10911: "进程 foo"}, {})
        self.assertEqual(len(issues), 1)
        self.assertIn("固定映射", issues[0].fix)

    def test_slot_members_and_external_busy_ports(self) -> None:
        slots = {"s3": SlotSpec("s3", ("minio", "mimio"))}
        self.assertEqual(len(preflight.check_slot_members(slots, {"minio", "rustfs"})), 1)
        self.assertEqual(preflight.check_slot_members(slots, {"minio", "mimio"}), [])

        # Docker 代理进程占用时优先显示具体容器归属；lsof 漏报时回退连接探测
        busy = preflight.external_busy_ports(
            {3306, 6379, 8080, 9090},
            "127.0.0.1",
            {
                3306: [("*", "com.docker.backend", "100")],
                6379: [("*", "java", "200")],
                8080: [("192.168.1.20", "other-lan-app", "300")],  # 只绑局域网 IP，不占回环
                # 9090 在 lsof 中缺记录，但连接探测可达 -> 仍判占用
            },
            {3306: "Docker 容器 mall-mysql"},
            {},
            {9090},
        )
        self.assertEqual(busy[3306], "Docker 容器 mall-mysql")
        self.assertIn("java", busy[6379])
        self.assertNotIn(8080, busy)
        self.assertIn("连接探测可达", busy[9090])

        # lsof 完全不可用时依然靠 connectable_ports 判占用
        no_lsof = preflight.external_busy_ports({9090}, "127.0.0.1", None, {}, {}, {9090})
        self.assertEqual(len(no_lsof), 1)

    def test_check_slots_strict_levels(self) -> None:
        slots = {"s3": SlotSpec("s3", ("minio", "rustfs"))}
        self.assertEqual(preflight.check_slots(slots, {"minio"}, strict=True), [])
        issues = preflight.check_slots(slots, {"minio", "rustfs"}, strict=True)
        self.assertEqual(issues[0].level, "FAIL")
        self.assertEqual(
            preflight.check_slots(slots, {"minio", "rustfs"}, strict=False)[0].level, "WARN"
        )

    def test_project_owned_ports_requires_exact_project_name(self) -> None:
        published = [
            (6379, "dev-infra-redis-1", "dev-infra"),
            (6379, "dev-infra-redis-1", "dev-infra"),  # 同一端口 IPv4/IPv6 双条映射
            (6380, "dev-infra-smoke-redis-1", "dev-infra-smoke"),
            (6381, "mall-redis", "mall"),
        ]
        running = {"redis": {"state": "running", "name": "dev-infra-redis-1"}}
        # 前缀相同的 dev-infra-smoke 绝不能被当成 dev-infra 自身的端口
        self.assertEqual(
            preflight.project_owned_ports(published, running, "dev-infra"), {6379: "redis"}
        )
        self.assertEqual(
            preflight.project_owned_ports(published, {}, "dev-infra"), {6379: "其他服务"}
        )
        owners = preflight.docker_owner_map(published)
        self.assertIn("dev-infra-smoke-redis-1", owners[6380])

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
    """run_checks 编排测试：直接 patch docker 模块边界函数（纯函数/mock，无业务 Fake 对象）。"""

    def _run(
        self,
        *,
        targets: list[str] | None,
        strict: bool,
        force: bool = False,
        listeners: dict[int, list[tuple[str, str, str]]] | None = None,
        running: dict[str, dict[str, str]] | None = None,
        auth_ok: bool | None = True,
        spec: Spec | None = None,
    ) -> list[preflight.Issue]:
        if spec is None:
            spec = Spec(
                secrets={
                    "MYSQL_ROOT_PASSWORD": SecretSpec("MYSQL_ROOT_PASSWORD"),
                    "REDIS_PASSWORD": SecretSpec("REDIS_PASSWORD"),
                },
                slots={},
            )
        services = {
            "mysql": {
                "image": "mysql:8.4.13",
                "ports": [{"published": "3306", "target": 3306}],
                "mem_limit": "1073741824",
            },
            "redis": {
                "image": "redis:8.2.13",
                "ports": [{"published": "6379", "target": 6379}],
                "mem_limit": "268435456",
            },
        }
        raw_services = {
            "mysql": {"environment": {"MYSQL_ROOT_PASSWORD": "${MYSQL_ROOT_PASSWORD:-}"}},
            "redis": {"environment": {"REDIS_PASSWORD": "${REDIS_PASSWORD:-}"}},
        }
        env_values = {
            "MYSQL_ROOT_PASSWORD": "k9F2mQ7vL4xR8pT1",
            "REDIS_PASSWORD": "z8W3nB6qP2vM9cX5",
        }
        defaults = {"BIND_ADDR": "127.0.0.1"}
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("BIND_ADDR=127.0.0.1\n", encoding="utf-8")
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
                    compose_env=lambda: dict(env_values),
                    docker_mem_total=lambda: 8 * 1024**3,
                    compose_version=lambda: "2.29.7",
                    compose_config=lambda raw=False: {
                        "services": raw_services if raw else services
                    },
                    project_containers=lambda: running or {},
                    image_volumes_batch=lambda refs: {},
                    published_ports=lambda: [],
                    port_listeners=lambda: listeners if listeners is not None else {},
                    port_connectable=lambda port: False,
                    project_name=lambda: "dev-infra",
                    mysql_auth_ok=lambda cname, pwd: auth_ok,
                    host_resolvable=lambda h: True,
                ),
            ):
                return preflight.run_checks(spec, targets=targets, strict=strict, force=force)

    def test_up_checks_only_target_secrets_and_force_skips_ports(self) -> None:
        # targets 仅含 mysql：即使 REDIS_PASSWORD 缺失也不应阻断
        spec_issues = self._run(targets=["mysql"], strict=True)
        self.assertEqual(spec_issues, [])

        # 外部进程占用 3306：up 阻断，--force 放行端口检查
        busy = {3306: [("*", "mysqld", "999")]}
        up_issues = self._run(targets=["mysql"], strict=True, listeners=busy)
        self.assertTrue(any("3306" in i.message and i.level == "FAIL" for i in up_issues))
        forced = self._run(targets=["mysql"], strict=True, force=True, listeners=busy)
        self.assertEqual(forced, [])

    def test_doctor_checks_all_secrets_and_mysql_auth_consistency(self) -> None:
        running = {"mysql": {"state": "running", "name": "dev-infra-mysql-1"}}
        ok = self._run(targets=None, strict=False, running=running, auth_ok=True)
        self.assertEqual(ok, [])

        bad = self._run(targets=None, strict=False, running=running, auth_ok=False)
        self.assertTrue(any("root 密码" in i.message for i in bad))
        self.assertTrue(all(i.level != "FAIL" for i in bad))  # 仅 WARN 告警

    def test_restarting_container_still_counts_for_slot_conflict(self) -> None:

        spec = Spec(secrets={}, slots={"web": SlotSpec("web", ("mysql", "redis"), "Web")})
        restarting = {"mysql": {"state": "restarting", "name": "dev-infra-mysql-1"}}
        issues = self._run(targets=["redis"], strict=True, running=restarting, spec=spec)
        self.assertTrue(
            any(
                "互斥" in i.message or "槽位" in i.message or "不能同时" in i.message
                for i in issues
            )
        )

    def test_container_state_failure_blocks_with_single_root_fail(self) -> None:
        issues = self._run_with_probe_failure("project_containers")
        fails = [i for i in issues if i.level == "FAIL"]
        self.assertTrue(any("容器状态" in i.message for i in fails))

    def test_published_ports_failure_reports_fail_without_blocking_memory(self) -> None:
        issues = self._run_with_probe_failure("published_ports")
        self.assertTrue(any(i.level == "FAIL" and "端口映射" in i.message for i in issues))
        # 容器状态读取正常时不应把内存检查一起短路掉
        self.assertFalse(any("无法读取本项目容器状态" in i.message for i in issues))

    def _run_with_probe_failure(self, probe_name: str) -> list[preflight.Issue]:
        from devinfra.docker import DevError

        def boom() -> object:
            raise DevError("simulated docker ps failure")

        spec = Spec(secrets={"MYSQL_ROOT_PASSWORD": SecretSpec("MYSQL_ROOT_PASSWORD")}, slots={})
        services = {
            "mysql": {
                "image": "mysql:8.4.13",
                "ports": [{"published": "3306", "target": 3306}],
                "mem_limit": "1073741824",
            }
        }
        raw_services = {
            "mysql": {"environment": {"MYSQL_ROOT_PASSWORD": "${MYSQL_ROOT_PASSWORD:-}"}}
        }
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("", encoding="utf-8")
            env_path.chmod(0o600)
            ex_path = Path(td) / ".env.example"
            ex_path.write_text(preflight.render_example(spec, {}), encoding="utf-8")
            with (
                patch.object(preflight, "DOTENV_PATH", env_path),
                patch.object(preflight, "EXAMPLE_PATH", ex_path),
                patch.object(preflight, "compose_var_defaults", return_value={}),
                patch.dict("os.environ", {}, clear=True),
                patch.multiple(
                    preflight.docker,
                    compose_version=lambda: "2.29.7",
                    docker_mem_total=lambda: 8 * 1024**3,
                    compose_config=lambda raw=False: {
                        "services": raw_services if raw else services
                    },
                    compose_env=lambda: {"MYSQL_ROOT_PASSWORD": "k9F2mQ7vL4xR8pT1"},
                    project_containers=boom if probe_name == "project_containers" else lambda: {},
                    published_ports=boom if probe_name == "published_ports" else lambda: [],
                    image_volumes_batch=lambda refs: {},
                    port_listeners=lambda: {},
                    port_connectable=lambda port: False,
                    project_name=lambda: "dev-infra",
                ),
            ):
                return preflight.run_checks(spec, targets=["mysql"], strict=True)

    def test_missing_compose_short_circuits_without_cascading(self) -> None:
        spec = Spec(secrets={"MYSQL_ROOT_PASSWORD": SecretSpec("MYSQL_ROOT_PASSWORD")}, slots={})
        with (
            patch.object(preflight, "dotenv_values", return_value={}),
            patch.multiple(
                preflight.docker,
                compose_version=lambda: None,
                compose_missing_hint=lambda: "安装 Compose",
                compose_config=lambda raw=False: (_ for _ in ()).throw(
                    AssertionError("缺 compose 时不应再读 compose 配置")
                ),
            ),
        ):
            issues = preflight.run_checks(spec, strict=False)
        fails = [i for i in issues if i.level == "FAIL"]
        self.assertEqual(len(fails), 1)
        self.assertIn("docker compose", fails[0].message)

    def test_compose_config_error_is_single_fail_not_fake_secret_or_port_noise(self) -> None:
        from devinfra.docker import DevError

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
                issues = preflight.run_checks(spec, targets=["mysql"], strict=True)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].level, "FAIL")
        self.assertIn("invalid interpolation", issues[0].message)


if __name__ == "__main__":
    unittest.main()
