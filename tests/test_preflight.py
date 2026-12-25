"""preflight 纯函数测试 + 真实 compose config JSON fixture 验证。零 Fake 对象。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from devinfra import preflight
from devinfra.docker import UsageError
from devinfra.envfile import SecretSpec, SlotSpec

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
        from devinfra.envfile import Spec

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
        self.assertTrue(preflight.compose_version_ok("5.8.0"))
        self.assertFalse(preflight.compose_version_ok("1.29.2"))
        self.assertFalse(preflight.compose_version_ok(None))
        self.assertFalse(preflight.compose_version_ok(""))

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

        # Docker 代理进程占用时优先显示具体容器归属；lsof 缺失败退连接探测
        busy = preflight.external_busy_ports(
            {3306, 6379},
            {3306: ("com.docker.backend", "100"), 6379: ("java", "200")},
            {3306: "Docker 容器 mall-mysql"},
            {},
        )
        self.assertEqual(busy[3306], "Docker 容器 mall-mysql")
        self.assertIn("java", busy[6379])

    def test_check_slots_strict_levels(self) -> None:
        slots = {"s3": SlotSpec("s3", ("minio", "rustfs"))}
        self.assertEqual(preflight.check_slots(slots, {"minio"}, strict=True), [])
        issues = preflight.check_slots(slots, {"minio", "rustfs"}, strict=True)
        self.assertEqual(issues[0].level, "FAIL")
        self.assertEqual(
            preflight.check_slots(slots, {"minio", "rustfs"}, strict=False)[0].level, "WARN"
        )


if __name__ == "__main__":
    unittest.main()
