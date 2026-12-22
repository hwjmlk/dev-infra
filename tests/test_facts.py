from __future__ import annotations

import unittest

from devinfra.errors import DevError
from devinfra.facts import (
    Facts,
    JsonObject,
    Service,
    _parse_raw_port,  # pyright: ignore[reportPrivateUsage]
    _split_top_level,  # pyright: ignore[reportPrivateUsage]
    build_facts,
    collect_variables,
    format_memory,
    parse_vars,
)


class ParseVarsTest(unittest.TestCase):
    def test_dollar_escape_is_ignored(self) -> None:
        self.assertEqual(parse_vars("$$d"), [])
        self.assertEqual(parse_vars("$${rmq_home:-}"), [])
        self.assertEqual(parse_vars("$$REDIS_PASSWORD"), [])
        self.assertEqual(parse_vars('REDISCLI_AUTH="$$REDIS_PASSWORD"'), [])

    def test_variable_kinds(self) -> None:
        refs = parse_vars(
            "${A:-x} ${B:?msg} $C ${D-y} ${E?err} ${F:+alt} ${G}")
        self.assertEqual([(r.name, r.kind, r.value) for r in refs], [
            ("A", "default", "x"),
            ("B", "required", "msg"),
            ("C", "plain", ""),
            ("D", "default", "y"),
            ("E", "required", "err"),
            ("F", "plain", ""),
            ("G", "plain", ""),
        ])

    def test_collect_variables_skips_shell_vars(self) -> None:
        raw: JsonObject = {"services": {"rocketmq-broker": {
            "command": ["bash", "-c",
                        ('for d in /x/*; do rmq_home="$$d"; break; done; '
                         'host="$${INFRA_HOST:-host.docker.internal}"')],
            "environment": {"INFRA_HOST": "${INFRA_HOST:-host.docker.internal}"},
        }}}
        variables = collect_variables(raw)
        self.assertIn("INFRA_HOST", variables)
        self.assertNotIn("d", variables)
        self.assertNotIn("rmq_home", variables)


class PortParsingTest(unittest.TestCase):
    def test_split_top_level_ignores_braces_and_brackets(self) -> None:
        self.assertEqual(
            _split_top_level("${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306"),
            ["${BIND_ADDR:-127.0.0.1}", "${MYSQL_PORT:-3306}", "3306"])
        self.assertEqual(_split_top_level("[::1]:3306:3306"),
                         ["[::1]", "3306", "3306"])

    def test_parse_raw_port(self) -> None:
        self.assertEqual(
            _parse_raw_port("${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306"),
            (3306, "MYSQL_PORT", 3306))
        self.assertEqual(_parse_raw_port("10911:10911"), (10911, "", 0))
        self.assertEqual(_parse_raw_port("${PORT}:80/tcp"), (80, "PORT", 0))

    def test_format_memory(self) -> None:
        self.assertEqual(format_memory(1024 ** 3), "1g")
        self.assertEqual(format_memory(1536 * 1024 ** 2), "1.5g")
        self.assertEqual(format_memory(512 * 1024 ** 2), "512m")
        self.assertEqual(format_memory(0), "0m")


class BuildFactsTest(unittest.TestCase):
    raw: JsonObject = {}
    interpolated: JsonObject = {}

    def setUp(self) -> None:  # pyright: ignore[reportImplicitOverride]
        self.raw = {"services": {
            "mysql": {
                "image": "mysql:8.4",
                "ports": ["${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306"],
                "environment": {
                    "MYSQL_ROOT_PASSWORD": "${MYSQL_ROOT_PASSWORD:?set me}",
                    "TZ": "Asia/Shanghai",
                },
                "command": ["bash", "-c", "echo $$d $${rmq_home:-}"],
            },
            "web": {
                "image": "nginx:1.31.11",
                "profiles": ["web"],
                "depends_on": {"mysql": {"condition": "service_healthy",
                                         "required": True}},
                "ports": ["${BIND_ADDR:-127.0.0.1}:${NGINX_PORT:-8080}:80"],
            },
        }}
        self.interpolated = {"name": "dev-infra", "services": {
            "mysql": {
                "image": "mysql:8.4",
                "mem_limit": 1024 ** 3,
                "logging": {"driver": "json-file"},
                "healthcheck": {"test": ["CMD-SHELL", "true"]},
                "ports": [{"target": 3306, "published": "3306"}],
            },
            "web": {
                "image": "nginx:1.31.11",
                "profiles": ["web"],
                "mem_limit": 256 * 1024 ** 2,
                "logging": {"driver": "json-file"},
                "healthcheck": {"test": ["CMD", "true"]},
                "depends_on": {"mysql": {"condition": "service_healthy",
                                         "required": True}},
                "ports": [{"target": 80, "published": "8080"}],
            },
        }}

    def test_build_facts(self) -> None:
        facts = build_facts(self.interpolated, self.raw)
        self.assertEqual(facts.project, "dev-infra")
        self.assertEqual(facts.default_targets(), ["mysql"])
        self.assertEqual(facts.port_vars, {"MYSQL_PORT": 3306, "NGINX_PORT": 8080})
        self.assertEqual(facts.required, {"MYSQL_ROOT_PASSWORD": "set me"})
        self.assertNotIn("d", facts.variables)
        self.assertNotIn("rmq_home", facts.variables)
        self.assertEqual(facts.groups, {"core": ["mysql"], "web": ["web"]})
        self.assertEqual(facts.closure(["web"]), ["mysql", "web"])
        self.assertEqual(facts.profiles_for(["web"]), ["web"])
        self.assertEqual(facts.reverse_dependents(["mysql"], ["mysql", "web"]),
                         ["web"])
        mysql = facts.services["mysql"]
        self.assertEqual(mysql.memory, 1024 ** 3)
        self.assertEqual(mysql.ports[0].host, 3306)
        self.assertEqual(mysql.ports[0].host_var, "MYSQL_PORT")
        self.assertTrue(mysql.has_healthcheck)
        self.assertTrue(mysql.has_logging)
        self.assertEqual(mysql.group, "core")
        self.assertEqual(facts.services["web"].group, "web")

    def test_missing_mem_limit_and_healthcheck_flags(self) -> None:
        interp: JsonObject = {"name": "x", "services": {"mysql": {
            "image": "mysql:8.4",
            "ports": [{"target": 3306, "published": "3306"}],
        }}}
        raw: JsonObject = {
            "services": {"mysql": {"image": "mysql:8.4", "ports": ["3306:3306"]}}}
        facts = build_facts(interp, raw)
        svc = facts.services["mysql"]
        self.assertEqual(svc.memory, 0)
        self.assertFalse(svc.has_healthcheck)
        self.assertFalse(svc.has_logging)
        self.assertEqual(svc.memory_label, "—")

    def test_expand_unknown_target(self) -> None:
        facts = build_facts(self.interpolated, self.raw)
        with self.assertRaises(DevError) as ctx:
            facts.expand(["nope"])
        self.assertIn("未知目标", str(ctx.exception))

    def test_reverse_dependents_ignores_unrelated(self) -> None:
        facts = Facts(
            project="p",
            services={
                "a": Service("a", "a:1", 1, "1m", (), (), ()),
                "b": Service("b", "b:1", 1, "1m", (), ("a",), ()),
                "c": Service("c", "c:1", 1, "1m", (), (), ()),
            },
            variables={}, required={}, port_vars={}, groups={},
        )
        self.assertEqual(facts.reverse_dependents(["a"], ["a", "b", "c"]), ["b"])


if __name__ == "__main__":
    unittest.main()
