from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from devinfra.catalog import Catalog, ServiceMeta, UISpec
from devinfra.checks import (
    _weak_reason,  # pyright: ignore[reportPrivateUsage]
    catalog_issues,
    check_env_file,
    check_images,
    check_invariants,
    check_memory,
    check_ports,
    check_rocketmq_host,
    conflict_errors,
    host_env_errors,
    is_loopback_bind,
    validate_bind_addr,
    validate_infra_host,
    validate_rocketmq_host,
)
from devinfra.commands import do_down, do_init, do_restart, do_stop, endpoints
from devinfra.envfile import Env
from devinfra.errors import DevError
from devinfra.facts import Facts, Port, Service, VarRef


def make_facts() -> Facts:
    services = {
        "mysql": Service(
            name="mysql", image="mysql:8.4", memory=1024 ** 3,
            memory_label="1g",
            ports=(Port(3306, 3306, "MYSQL_PORT", 3306),),
            depends=(), profiles=()),
        "kafka": Service(
            name="kafka", image="apache/kafka:4.3.2", memory=1536 * 1024 ** 2,
            memory_label="1.5g",
            ports=(Port(9092, 9092, "KAFKA_PORT", 9092),),
            depends=(), profiles=("mq",)),
        "kafka-ui": Service(
            name="kafka-ui", image="kafbat/kafka-ui:v1.5.1",
            memory=512 * 1024 ** 2, memory_label="512m",
            ports=(Port(8899, 8080, "KAFKA_UI_PORT", 8899),),
            depends=("kafka",), profiles=("mq",)),
        "nacos": Service(
            name="nacos", image="nacos/nacos-server:v3.3.1",
            memory=1024 ** 3, memory_label="1g",
            ports=(Port(9848, 9848, "NACOS_GRPC_PORT", 9848),
                   Port(8848, 8848, "NACOS_PORT", 8848)),
            depends=(), profiles=("nacos",)),
    }
    variables = {
        "MYSQL_ROOT_PASSWORD": VarRef("MYSQL_ROOT_PASSWORD", "required", "msg"),
        "MYSQL_PORT": VarRef("MYSQL_PORT", "default", "3306"),
        "BIND_ADDR": VarRef("BIND_ADDR", "default", "127.0.0.1"),
        "INFRA_HOST": VarRef("INFRA_HOST", "default", "localhost"),
        "TZ": VarRef("TZ", "plain"),
    }
    return Facts(
        project="dev-infra", services=services, variables=variables,
        required={"MYSQL_ROOT_PASSWORD": "msg"},
        port_vars={"MYSQL_PORT": 3306, "KAFKA_PORT": 9092,
                   "KAFKA_UI_PORT": 8899, "NACOS_GRPC_PORT": 9848,
                   "NACOS_PORT": 8848},
        groups={"core": ["mysql"], "mq": ["kafka", "kafka-ui"],
                "nacos": ["nacos"]},
    )


def make_catalog(allow_latest: frozenset[str] | None = None) -> Catalog:
    return Catalog(
        services={
            "mysql": ServiceMeta(uri="jdbc:mysql://",
                                 uri_port_var="MYSQL_PORT"),
            "kafka": ServiceMeta(uri="kafka://", uri_port_var="KAFKA_PORT"),
            "kafka-ui": ServiceMeta(ui=UISpec("KAFKA_UI_PORT", "/")),
            "nacos": ServiceMeta(uri="nacos://", uri_port_var="NACOS_PORT",
                                 ui=UISpec("NACOS_PORT", "/nacos")),
        },
        conflicts={"s3": ["minio", "rustfs"]},
        allow_latest=allow_latest if allow_latest is not None else frozenset(),
    )


class SecretPolicyTest(unittest.TestCase):
    def test_weak_reason(self) -> None:
        self.assertIn("长度", _weak_reason("abc12345", "X") or "")
        self.assertIn("长度", _weak_reason("Abcdefgh", "X") or "")
        self.assertIsNotNone(_weak_reason("change-me-mysql-root-password"))
        self.assertIsNotNone(_weak_reason("123456789012"))
        self.assertIsNotNone(_weak_reason("aaaaaaaaaaaa"))
        self.assertIsNotNone(_weak_reason("password1234"))
        self.assertIsNone(_weak_reason("Kq9vT2mX7pL4sN8wR3yB6c", "MYSQL_ROOT_PASSWORD"))

    def test_nacos_token_and_mongo_password_rules(self) -> None:
        import base64
        token = base64.b64encode(bytes(range(48))).decode()
        self.assertIsNone(_weak_reason(token, "NACOS_AUTH_TOKEN"))
        self.assertIn("Base64", _weak_reason("not-base64!!", "NACOS_AUTH_TOKEN") or "")
        short = base64.b64encode(bytes(range(16))).decode()
        self.assertIn("32 字节", _weak_reason(short, "NACOS_AUTH_TOKEN") or "")
        self.assertIn("URL", _weak_reason("Abcd1234@efgh", "MONGO_ROOT_PASSWORD") or "")
        self.assertIsNone(_weak_reason("Abcd1234_efgh", "MONGO_ROOT_PASSWORD"))

    def test_host_validation(self) -> None:
        self.assertIsNone(validate_infra_host("192.168.1.100"))
        self.assertIsNone(validate_infra_host("host.docker.internal"))
        self.assertIsNotNone(validate_infra_host("192.168.1.100/"))
        self.assertIsNotNone(validate_infra_host("a b"))
        self.assertIsNotNone(validate_infra_host("a|b"))
        self.assertIsNone(validate_rocketmq_host("192.168.1.100"))
        self.assertIsNone(validate_rocketmq_host("host.docker.internal"))
        self.assertIsNotNone(validate_rocketmq_host("a|b"))
        self.assertIsNone(validate_bind_addr("127.0.0.1"))
        self.assertIsNone(validate_bind_addr("0.0.0.0"))
        self.assertIsNotNone(validate_bind_addr("0.0.0.0:3306"))
        self.assertIsNotNone(validate_bind_addr("localhost"))
        self.assertIsNotNone(validate_bind_addr("example.com"))
        self.assertIsNotNone(validate_bind_addr("127.1"))
        self.assertTrue(is_loopback_bind("127.0.0.1"))
        self.assertTrue(is_loopback_bind("127.0.0.2"))
        self.assertFalse(is_loopback_bind("localhost"))
        self.assertFalse(is_loopback_bind("0.0.0.0"))
        errors = host_env_errors(Env(
            {"BIND_ADDR": "localhost", "INFRA_HOST": "bad host",
             "ROCKETMQ_HOST": "a|b"}, {}))
        self.assertEqual(len(errors), 3)

    def test_rocketmq_host_check(self) -> None:
        with mock.patch("devinfra.checks.socket.getaddrinfo",
                        side_effect=OSError("not found")):
            results = check_rocketmq_host(Env({"ROCKETMQ_HOST": "no-such-host"}, {}))
        self.assertEqual(results[0].status, "WARN")
        with mock.patch("devinfra.checks.socket.getaddrinfo", return_value=[]):
            results = check_rocketmq_host(Env({}, {}), running=["rocketmq-broker"])
        self.assertEqual(results[0].status, "PASS")
        self.assertEqual(check_rocketmq_host(Env({}, {}), running=[]), [])


class EnvCheckTest(unittest.TestCase):
    def _root(self) -> Path:
        tmp = Path(tempfile.mkdtemp())
        (tmp / ".env.example").write_text(
            "# password\nMYSQL_ROOT_PASSWORD=change-me\n", encoding="utf-8")
        return tmp

    def _env(self, root: Path, values: dict[str, str]) -> Env:
        path = root / ".env"
        path.write_text("\n".join(f"{k}={v}" for k, v in values.items()) + "\n",
                        encoding="utf-8")
        path.chmod(0o600)
        return Env(file_values=values, process_values={})

    def test_missing_env_is_single_failure(self) -> None:
        root = self._root()
        results = check_env_file(root, Env({}, {}), make_facts())
        names = [r.name for r in results]
        self.assertIn(".env", names)
        self.assertNotIn("必填密钥", names)
        self.assertTrue(any(r.status == "FAIL" and r.name == ".env"
                            for r in results))

    def test_overridden_only_when_value_differs(self) -> None:
        root = self._root()
        env = self._env(root, {"MYSQL_ROOT_PASSWORD": "Kq9vT2mX7pL4sN8wR3yB6c",
                               "MYSQL_PORT": "3306"})
        results = check_env_file(root, env, make_facts())
        self.assertFalse(any(r.name == "环境覆盖" for r in results))
        env = self._env(root, {"MYSQL_ROOT_PASSWORD": "Kq9vT2mX7pL4sN8wR3yB6c",
                               "MYSQL_PORT": "13306"})
        results = check_env_file(root, env, make_facts())
        override = [r for r in results if r.name == "环境覆盖"]
        self.assertEqual(len(override), 1)
        self.assertIn("MYSQL_PORT", override[0].message)

    def test_sensitive_plain_and_bind_warnings(self) -> None:
        root = self._root()
        facts = make_facts()
        facts.variables["MY_SECRET"] = VarRef("MY_SECRET", "plain")
        env = self._env(root, {
            "MYSQL_ROOT_PASSWORD": "Kq9vT2mX7pL4sN8wR3yB6c",
            "BIND_ADDR": "0.0.0.0",
            "INFRA_HOST": "bad host",
        })
        results = check_env_file(root, env, facts)
        by_name = {r.name: r for r in results}
        self.assertEqual(by_name["敏感变量强制"].status, "WARN")
        self.assertEqual(by_name["端口绑定"].status, "WARN")
        self.assertEqual(by_name["INFRA_HOST"].status, "FAIL")

    def test_infra_host_with_loopback_bind_warns(self) -> None:
        root = self._root()
        env = self._env(root, {
            "MYSQL_ROOT_PASSWORD": "Kq9vT2mX7pL4sN8wR3yB6c",
            "INFRA_HOST": "192.168.1.10",
        })
        results = check_env_file(root, env, make_facts())
        self.assertEqual({r.name: r.status for r in results}["局域网地址"], "WARN")

    def test_template_missing_required_warns(self) -> None:
        root = Path(tempfile.mkdtemp())
        (root / ".env.example").write_text("OTHER=x\n", encoding="utf-8")
        env = self._env(root, {"MYSQL_ROOT_PASSWORD": "Kq9vT2mX7pL4sN8wR3yB6c"})
        results = check_env_file(root, env, make_facts())
        self.assertEqual({r.name: r.status for r in results}[".env.example"], "WARN")


class CatalogAndChecksTest(unittest.TestCase):
    def test_endpoints_use_explicit_metadata(self) -> None:
        facts = make_facts()
        catalog = make_catalog()
        # nacos 端口故意逆序声明：URI/UI 仍须正确解析。
        eps = endpoints(facts, catalog, "nacos")
        self.assertEqual(eps, [
            ("uri", "nacos://localhost:8848"),
            ("ui", "http://localhost:8848/nacos"),
            ("tcp", "localhost:9848"),
        ])
        eps = endpoints(facts, catalog, "kafka-ui")
        self.assertEqual(eps, [("ui", "http://localhost:8899")])
        eps = endpoints(facts, catalog, "mysql")
        self.assertEqual(eps, [("uri", "jdbc:mysql://localhost:3306")])

    def test_catalog_issues_detects_mismatch(self) -> None:
        facts = make_facts()
        catalog = make_catalog()
        issues = catalog_issues(catalog, facts)
        # conflicts 引用了合成 facts 中不存在的 minio/rustfs。
        self.assertTrue(any("互斥组" in r.name for r in issues))
        clean = Catalog(services=catalog.services)
        self.assertEqual([r.status for r in catalog_issues(clean, facts)], ["PASS"])
        bad = Catalog(services={
            "mysql": ServiceMeta(uri="jdbc:mysql://",
                                 uri_port_var="NO_SUCH_PORT"),
            "kafka-ui": ServiceMeta(ui=UISpec("NO_SUCH_UI", "/")),
        })
        bad_issues = catalog_issues(bad, facts)
        self.assertTrue(any("URI 端口" in r.message for r in bad_issues))
        self.assertTrue(any("UI 端口" in r.message for r in bad_issues))

    def test_conflict_errors(self) -> None:
        catalog = Catalog(conflicts={"s3": ["minio", "rustfs"]})
        self.assertEqual(len(conflict_errors(catalog, ["minio", "rustfs"])), 1)
        self.assertEqual(conflict_errors(catalog, ["minio"]), [])

    def test_check_images_scope(self) -> None:
        facts = make_facts()
        facts.services["kafka-ui"] = Service(
            name="kafka-ui", image="kafbat/kafka-ui:latest",
            memory=512 * 1024 ** 2, memory_label="512m",
            ports=(Port(8899, 8080, "KAFKA_UI_PORT", 8899),),
            depends=("kafka",), profiles=("mq",))
        catalog = make_catalog(allow_latest=frozenset())
        all_result = check_images(facts, catalog)
        self.assertEqual(all_result[0].status, "FAIL")
        selected_result = check_images(facts, catalog, selected=["mysql"])
        self.assertEqual(selected_result[0].status, "PASS")
        exempt = Catalog(services=catalog.services,
                         allow_latest=frozenset({"kafka-ui"}))
        self.assertEqual(check_images(facts, exempt)[0].status, "PASS")

    def test_check_invariants(self) -> None:
        facts = make_facts()
        self.assertEqual(check_invariants(facts)[0].status, "PASS")
        facts.services["bad"] = Service(
            name="bad", image="", memory=0, memory_label="—", ports=(),
            depends=(), profiles=("a", "b"), has_healthcheck=False,
            has_logging=False)
        messages = [r.message for r in check_invariants(facts)]
        self.assertEqual(len(messages), 5)

    def test_check_ports_with_listeners_and_duplicates(self) -> None:
        facts = make_facts()
        with mock.patch("devinfra.checks.project_owned_ports", return_value={}):
            free = check_ports(facts, ["mysql"], listeners={})
            self.assertEqual(free[0].status, "PASS")
            occupied = check_ports(
                facts, ["mysql"], listeners={3306: ("python3", "42")})
            self.assertEqual(occupied[0].status, "FAIL")
            self.assertIn("python3", occupied[0].message)
            facts.services["mysql2"] = Service(
                name="mysql2", image="mysql:8.4", memory=1024 ** 3,
                memory_label="1g", ports=(Port(3306, 3306, "MYSQL2_PORT", 3306),),
                depends=(), profiles=())
            dup = check_ports(facts, ["mysql", "mysql2"], listeners={})
            self.assertTrue(any("多个服务映射" in r.message for r in dup))

    def test_check_memory(self) -> None:
        facts = make_facts()
        with mock.patch("devinfra.checks.docker_mem_total",
                        return_value=8 * 1024 ** 3), \
                mock.patch("devinfra.checks.running_services", return_value=[]):
            self.assertEqual(check_memory(facts, ["mysql"])[0].status, "PASS")
            facts.services["big"] = Service(
                name="big", image="x:1", memory=8 * 1024 ** 3,
                memory_label="8g", ports=(), depends=(), profiles=())
            self.assertEqual(check_memory(facts, ["big"])[0].status, "FAIL")


class TeardownMessageTest(unittest.TestCase):
    """特征测试：down/stop 的成功文案是对外行为，重构不得改动。"""

    def test_down_targeted_message_says_containers(self) -> None:
        facts = make_facts()
        catalog = make_catalog()
        out = io.StringIO()
        with mock.patch("devinfra.commands.running_services", return_value=[]), \
                mock.patch("devinfra.commands.compose") as comp, \
                contextlib.redirect_stdout(out):
            do_down(Path("/tmp"), facts, catalog, ["mysql"])
        self.assertEqual(comp.call_args[0][1][:3], ["rm", "-sf", "mysql"])
        self.assertIn("已移除 1 个服务容器", out.getvalue())

    def test_stop_targeted_message(self) -> None:
        facts = make_facts()
        catalog = make_catalog()
        out = io.StringIO()
        with mock.patch("devinfra.commands.running_services", return_value=[]), \
                mock.patch("devinfra.commands.compose"), \
                contextlib.redirect_stdout(out):
            do_stop(Path("/tmp"), facts, catalog, ["mysql"])
        self.assertIn("已停止 1 个服务：mysql", out.getvalue())

    def test_down_whole_stack_message(self) -> None:
        facts = make_facts()
        catalog = make_catalog()
        out = io.StringIO()
        with mock.patch("devinfra.commands.compose") as comp, \
                contextlib.redirect_stdout(out):
            do_down(Path("/tmp"), facts, catalog, [])
        self.assertEqual(comp.call_args[0][1], ["down", "--remove-orphans"])
        self.assertIn("数据卷保留", out.getvalue())


class InitTest(unittest.TestCase):
    def test_init_preserves_and_rotates(self) -> None:
        root = Path(tempfile.mkdtemp())
        required = {"MYSQL_ROOT_PASSWORD": "desc", "NACOS_AUTH_TOKEN": "desc"}
        with mock.patch("devinfra.commands.load_required", return_value=required), \
                mock.patch("devinfra.commands.secret_descriptions", return_value={}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                do_init(root)
            env_path = root / ".env"
            self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
            first = Env.load(root, process_values={}).file_values
            self.assertEqual(set(first), set(required))
            self.assertTrue(first["NACOS_AUTH_TOKEN"])
            with self.assertRaises(DevError) as ctx:
                do_init(root)
            self.assertIn("拒绝覆盖", str(ctx.exception))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                do_init(root, force=True)
            second = Env.load(root, process_values={}).file_values
            self.assertEqual(first, second)
            self.assertIn("保留 2 项已有密钥", out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                do_init(root, force=True, rotate_secrets=True)
            third = Env.load(root, process_values={}).file_values
            self.assertNotEqual(first, third)
            self.assertIn("已轮换密钥", out.getvalue())
            self.assertIn("数据卷", out.getvalue())

    def test_rotate_requires_force(self) -> None:
        root = Path(tempfile.mkdtemp())
        (root / ".env").write_text("A=1\n", encoding="utf-8")
        with mock.patch("devinfra.commands.load_required",
                        return_value={"A_PASSWORD": "desc"}):
            with self.assertRaises(DevError) as ctx:
                do_init(root, rotate_secrets=True)
            self.assertIn("--force", str(ctx.exception))

    def test_init_force_roundtrips_special_chars(self) -> None:
        root = Path(tempfile.mkdtemp())
        required = {"MYSQL_ROOT_PASSWORD": "desc", "NACOS_AUTH_TOKEN": "desc"}
        values = {
            "MYSQL_ROOT_PASSWORD": "pa$word\\slash\"quote\ttab",
            "NACOS_AUTH_TOKEN": "line1\nline2$HOME",
        }

        def quote(value: str) -> str:
            escaped = (value.replace("\\", "\\\\").replace('"', '\\"')
                       .replace("$", "\\$").replace("\n", "\\n")
                       .replace("\t", "\\t"))
            return f'"{escaped}"'

        content = "".join(f"{name}={quote(value)}\n"
                          for name, value in values.items())
        (root / ".env").write_text(content, encoding="utf-8")
        with mock.patch("devinfra.commands.load_required", return_value=required), \
                mock.patch("devinfra.commands.secret_descriptions", return_value={}):
            with contextlib.redirect_stdout(io.StringIO()):
                do_init(root, force=True)
        after = Env.load(root, process_values={}).file_values
        self.assertEqual(after, values)


class RestartTest(unittest.TestCase):
    def test_recreate_refuses_placeholder_env(self) -> None:
        facts = make_facts()
        with mock.patch("devinfra.commands.compose") as comp:
            with self.assertRaises(DevError) as ctx:
                do_restart(Path("/tmp"), facts, ["mysql"], recreate=True,
                           compose_env={"MYSQL_ROOT_PASSWORD": "teardown-placeholder"})
        comp.assert_not_called()
        self.assertIn("缺少 .env", str(ctx.exception))

    def test_recreate_preflights_when_env_and_catalog_given(self) -> None:
        facts = make_facts()
        catalog = make_catalog()
        env = Env({"MYSQL_ROOT_PASSWORD": "Kq9vT2mX7pL4sN8wR3yB6c"}, {})
        with mock.patch("devinfra.commands.preflight_up",
                        return_value=["内存预算: 超限"]) as pre, \
                mock.patch("devinfra.commands.compose") as comp:
            with self.assertRaises(DevError) as ctx:
                do_restart(Path("/tmp"), facts, ["mysql"], recreate=True,
                           compose_env=None, env=env, catalog=catalog)
        comp.assert_not_called()
        pre.assert_called_once()
        self.assertIn("重建前检查未通过", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
